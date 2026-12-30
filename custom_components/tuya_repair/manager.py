"""Watches every device on the account, adds removed ones back, and repairs scenes."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.components import bluetooth, persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store

from . import const as c
from .adapters import async_connect
from .ble import SetupError, async_send_wifi
from .cloud import CARD_STYLE, SCENE, CloudError, Device, Room, SignedOutError, TuyaCloud
from .protocol import (
    MANUFACTURER_ID,
    SERVICE_A201,
    SERVICE_FD50,
    Advertisement,
    parse_advertisement,
)
from .scenes import (
    async_repair_scenes,
    details,
    device_codes,
    ids_in,
    marked_removed,
    with_id,
)

_LOGGER = logging.getLogger(__name__)

CHECK_EVERY = timedelta(seconds=5)
REFRESH_EVERY = timedelta(minutes=30)
SETTLE = 30  # lets someone who is using their phone go first
STALE = 90
CLOSE_BY = -65  # dBm, about the same room
TOO_FAR = -90  # dBm, too weak to set a device up
REPAIR_AFTER = (300, 900, 3600)
UNKNOWN = "Unknown device"
RETRY_AFTER = (10, 30, 300, 900, 3600)
# Pairing mode lasts 3 minutes on most devices, so a later one was started by hand.
NEW_START = 240
REPAIR_TRIES = 8
MARK_TRIES = 3
# Home Assistant mostly listens without asking devices for the rest of their advert.
SCAN_TIME = 10
SCAN_EVERY = 30  # while a device is missing
SCAN_AGAIN = 300  # for a nearby device that sent only part of its advert
JOIN_TIMEOUT = 240  # the token lasts 300
LOG_LENGTH = 200
# To fill in the sign-in form where Home Assistant knows the country.
COUNTRY_CODES = {"US": "1", "CA": "1", "GB": "44", "DE": "49", "FR": "33", "IT": "39", "ES": "34", "NL": "31"}
COUNTRY_CODES |= {
    "AU": "61",
    "NZ": "64",
    "BR": "55",
    "MX": "52",
    "IN": "91",
    "CN": "86",
    "PL": "48",
    "SE": "46",
}


@dataclass
class Waiting:
    """A device that is asking to be paired."""

    key: str  # its hardware ID, or its Bluetooth address if that can't be read
    uuid: str | None
    name: str
    home_id: str | None
    known: bool
    replaces: str | None  # the removed device it is, if only routines remember that one
    product_id: str | None
    version: int  # of Tuya's Bluetooth protocol
    secure: bool  # which security generation it uses
    by_mac: bool  # its hardware ID is an address
    info: bluetooth.BluetoothServiceInfoBleak
    since: float


class RepairManager:
    """Everything for one Tuya account."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Set up without starting."""
        self.hass, self.entry = hass, entry
        self.cloud = TuyaCloud(hass, entry.data.get(c.CONF_ACCOUNT), self._sign_in_ended)
        self.status = "watching" if self.cloud.signed_in else "signed_out"
        self.detail: str | None = None
        self.waiting: dict[str, Waiting] = {}
        self.saved: dict[str, Any] = {}
        self.current: dict[str, Device] = {}  # by Tuya ID
        self.rooms: list[Room] = []
        self.rules: list[dict[str, Any]] = []  # scenes as Tuya has them now
        self.refused: dict[str, str] = {}
        self.checked: float | None = None
        self._store = self.store(hass, entry)
        self._listeners: set[Callable[[], None]] = set()
        self._lock = asyncio.Lock()
        self._ignore_before: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._not_before: dict[str, float] = {}
        self._failed_at: dict[str, float] = {}
        self._asked: set[str] = set()
        self._unmatched: set[str] = set()
        self._adverts: dict[str, tuple[dict[str, bytes], bytes]] = {}  # the last whole one of each address
        self._scanned: dict[str, float] = {}
        self._scan_at = 0.0
        self._mark_tries: dict[str, int] = {}
        self._sighted: dict[str, str] = {}  # what each Tuya device nearby last said it was doing
        self._repair_at = 0.0
        self._timer: Callable[[], None] | None = None
        self._tuya_ids: frozenset[str] | None = None

    @staticmethod
    def store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, Any]]:
        """Where known devices, saved scenes and the log live."""
        return Store(hass, 2, f"{c.DOMAIN}.{entry.entry_id}")

    @property
    def settings(self) -> dict[str, Any]:
        """The sign-in, the WiFi details and the owner's choices."""
        return {**c.DEFAULTS, **self.entry.data}

    @callback
    def _save_settings(self, **changes: Any) -> None:
        self.hass.config_entries.async_update_entry(self.entry, data={**self.settings, **changes})
        self._changed()

    @property
    def devices(self) -> dict[str, dict[str, Any]]:
        """Every device seen on the account so far, by hardware ID."""
        return self.saved["devices"]

    @callback
    def listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call back whenever something changes."""
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _changed(self) -> None:
        for listener in list(self._listeners):
            listener()

    @callback
    def _set(self, status: str, detail: str | None = None) -> None:
        self.status, self.detail = status, detail
        self._changed()

    @callback
    def _log(self, text: str, ok: bool = True) -> None:
        _LOGGER.log(logging.INFO if ok else logging.WARNING, "%s", text)
        self.saved["log"] = [{"time": time.time(), "text": text, "ok": ok}, *self.saved["log"]][:LOG_LENGTH]
        self._changed()

    @callback
    def _notify(self, key: str, text: str) -> None:
        persistent_notification.async_create(
            self.hass,
            f"{text}\n\n[Open Tuya Repair](/{c.PANEL_URL})",
            "Tuya Repair",
            f"{c.DOMAIN}_{self.entry.entry_id}_{key}",
        )

    @callback
    def _dismiss(self, key: str) -> None:
        persistent_notification.async_dismiss(self.hass, f"{c.DOMAIN}_{self.entry.entry_id}_{key}")

    async def async_start(self) -> None:
        """Load what was saved and begin watching."""
        self.saved = self._nothing_saved() | (await self._store.async_load() or {})
        for uuid in (SERVICE_FD50, SERVICE_A201):
            self.entry.async_on_unload(
                bluetooth.async_register_callback(
                    self.hass,
                    lambda _info, _change: None,  # the list is polled, this keeps scanning active
                    bluetooth.BluetoothCallbackMatcher(service_data_uuid=uuid, connectable=True),
                    bluetooth.BluetoothScanningMode.ACTIVE,
                )
            )
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._check, CHECK_EVERY))
        self.entry.async_on_unload(self._stop_timer)
        self.entry.async_on_unload(async_track_time_interval(self.hass, self.async_refresh, REFRESH_EVERY))
        self.entry.async_create_background_task(self.hass, self.async_refresh(), "tuya_repair first look")

    @staticmethod
    def _nothing_saved() -> dict[str, Any]:
        return {
            "devices": {},  # hardware ID: what is known about it
            "scenes": {},  # scene ID: how it was when all its devices worked
            "jobs": [],  # scene repairs that aren't finished
            "allowed": [],  # unknown devices the owner said are theirs
            "log": [],  # newest first
        }

    # Signing in and settings

    async def async_sign_in(self, country_code: str, username: str, password: str) -> None:
        """Sign in to Smart Life. The password is not kept."""
        if self._lock.locked():
            raise HomeAssistantError("Another task is running. Try again in a minute.")
        before = (self.cloud.account or {}).get("username")
        async with self._lock:
            try:
                await self.cloud.sign_in(country_code, username, password, self._server())
            except CloudError as err:
                raise HomeAssistantError(f"Sign-in failed: {err}") from err
            assert self.cloud.account
            if before not in (None, self.cloud.account["username"]):
                self._forget()
            self._save_settings(**{c.CONF_ACCOUNT: self.cloud.account})
            self._dismiss("signed_out")
            self._set("watching")
        await self.async_refresh()
        if "devices" not in self.refused:
            await self._check_pairing()

    async def _check_pairing(self) -> None:
        """Ask for a token that is never used, so a refusal shows before one is needed."""
        try:
            home_id = next(iter(await self.cloud.homes()), None)
            await self.cloud.pairing_token(home_id, None)
        except CloudError as err:
            self.refused["token"] = f"Adding devices: {err}"
            self._log(f"Not allowed by Tuya. {self.refused['token']}", ok=False)

    async def async_sign_out(self) -> None:
        """Forget the sign-in and what was saved for the account."""
        if self._lock.locked():
            raise HomeAssistantError("Another task is running. Try again in a minute.")
        self.cloud.sign_out()
        self._forget()
        self._save_settings(**{c.CONF_ACCOUNT: None})
        self._set("signed_out")
        await self._store.async_save(self.saved)

    @callback
    def _forget(self) -> None:
        self.saved = self._nothing_saved()
        self.current, self.rules, self.refused, self.checked = {}, [], {}, None
        self.rooms = []

    @callback
    def _sign_in_ended(self) -> None:
        """Tuya ended the sign-in."""
        self._save_settings(**{c.CONF_ACCOUNT: self.cloud.account})
        self._log("The Smart Life sign-in has ended.", ok=False)
        self._notify(
            "signed_out", "The Smart Life sign-in has ended. Sign in again to keep devices repaired."
        )
        self._set("signed_out")

    async def async_clear_log(self) -> None:
        """Empty the log."""
        self.saved["log"] = []
        await self._store.async_save(self.saved)
        self._changed()

    async def async_change_settings(self, changes: dict[str, Any]) -> None:
        """Save what the owner changed on the page."""
        self._save_settings(**changes)

    def _tuya_managers(self) -> list[Any]:
        """The Tuya integration's device managers, if it is in use."""
        entries = self.hass.config_entries.async_loaded_entries(c.TUYA_DOMAIN)
        return [m for e in entries if (m := getattr(e.runtime_data, "manager", None))]

    def _tuya_devices(self) -> dict[str, Any]:
        """Its devices by ID. Tuya tells it about changes at once."""
        return {i: d for m in self._tuya_managers() for i, d in dict(m.device_map).items()}

    def _server(self) -> str | None:
        """Which of Tuya's servers holds the account, if the Tuya integration knows."""
        hosts = {"tuyaus": "us", "ueaz": "us", "tuyaeu": "eu", "weaz": "eu", "tuyacn": "cn", "tuyain": "in"}
        for manager in self._tuya_managers():
            url = str(getattr(manager.customer_api, "endpoint", ""))
            for host, server in hosts.items():
                if host in url:
                    return server
        return None

    # What Bluetooth can see

    def _identify(self, advert: Advertisement) -> str | None:
        """The hardware ID of a waiting device."""
        if advert.uuid:
            return advert.uuid
        # Without a readable ID, only a lone removed device of the same product will do.
        same = [
            uuid
            for uuid, d in self.devices.items()
            if d["removed"] and d["product_id"] and d["product_id"] == advert.product_id
        ]
        return same[0] if len(same) == 1 else None

    def _read(self, info: bluetooth.BluetoothServiceInfoBleak) -> Advertisement | None:
        """Decode an advert, adding the part that only comes with an active scan."""
        maker = info.manufacturer_data
        if MANUFACTURER_ID in maker:
            self._adverts[info.address] = (dict(info.service_data), maker[MANUFACTURER_ID])
        elif (last := self._adverts.get(info.address)) and last[0] == info.service_data:
            maker = {MANUFACTURER_ID: last[1]}
        return parse_advertisement(info.service_data, maker)

    def _doing(self, info: bluetooth.BluetoothServiceInfoBleak) -> str | None:
        """What a Tuya device nearby is doing, or None if it is not a Tuya device."""
        if advert := self._read(info):
            if not advert.bound and not advert.uuid_bytes and not advert.mac:
                return "in pairing mode, hardware ID missing"
            return "already set up" if advert.bound else "in pairing mode"
        services = info.service_data.keys() | set(getattr(info, "service_uuids", ()))
        ours = MANUFACTURER_ID in info.manufacturer_data or {SERVICE_FD50, SERVICE_A201} & services
        return "sending part of its advert" if ours else None

    def _sighting(self, info: bluetooth.BluetoothServiceInfoBleak) -> str:
        """A Tuya device nearby, for Home Assistant's log."""
        advert = self._read(info)
        data = info.service_data.get(SERVICE_FD50) or info.service_data.get(SERVICE_A201) or b""
        age = max(0, round(time.monotonic() - info.time))
        return (
            f"model {advert.product_id if advert else None}, {self._doing(info)}, "
            f"header {data[:4].hex()}, signal {info.rssi} dBm, {age} s ago"
        )

    def _should_scan(self, now: float) -> bool:
        """Whether a device is missing, or one nearby has not sent all of its advert."""
        partial_ones = {
            info.address
            for info in bluetooth.async_discovered_service_info(self.hass, connectable=True)
            if info.time > now - STALE
            and info.rssi >= TOO_FAR
            and self._doing(info) in ("in pairing mode, hardware ID missing", "sending part of its advert")
            and now >= self._scanned.get(info.address, 0) + SCAN_AGAIN
        }
        self._scanned |= dict.fromkeys(partial_ones, now)
        if partial_ones:
            return True
        excluded = self.settings[c.CONF_EXCLUDED]
        gone = any(d["removed"] and not d["sub"] and k not in excluded for k, d in self.devices.items())
        return now >= self._scan_at and (gone or bool(self._only_in_routines()))

    async def _scan(self) -> None:
        """Ask nearby devices for their whole advert. Older Home Assistant versions always do."""
        self._scan_at = time.monotonic() + SCAN_TIME + SCAN_EVERY
        if scan := getattr(bluetooth, "async_request_active_scan", None):
            try:
                await scan(self.hass, SCAN_TIME)
            except Exception as err:
                _LOGGER.warning("Could not scan for Bluetooth devices: %s", err)

    @callback
    def _look(self) -> None:
        """Refresh the list of devices asking to be paired.

        Home Assistant only announces adverts that change, and a waiting device
        repeats the same one, so the current list is what shows it is still there.
        """
        now = time.monotonic()
        found: dict[str, Waiting] = {}
        before = self.waiting
        since = {w.info.address: w.since for w in before.values()}
        adverts: list[tuple[str, str | None, Advertisement, bluetooth.BluetoothServiceInfoBleak]] = []
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            advert = self._read(info)
            if info.time > now - STALE and info.rssi >= TOO_FAR and (doing := self._doing(info)):
                if self._sighted.get(info.address) != doing:
                    self._sighted[info.address] = doing
                    _LOGGER.info("Tuya device nearby: %s", self._sighting(info))
            if advert is None or advert.bound:
                continue
            uuid = self._identify(advert)
            key = uuid or info.address
            if info.time <= max(now - STALE, self._ignore_before.get(key, 0)):
                continue
            if key not in self.devices and info.rssi < TOO_FAR:
                continue
            adverts.append((key, uuid, advert, info))
        new = [advert.product_id for key, _, advert, _ in adverts if key not in self.devices]
        for key, uuid, advert, info in adverts:
            record = self.devices.get(key)
            product_id = advert.product_id
            lone = record is None and new.count(product_id) == 1
            replaces = self._removed_of(product_id) if lone else None
            if lone and not replaces and len(new) == 1 and info.rssi >= CLOSE_BY:
                replaces = self._only_candidate(product_id)
            if record is None and not replaces and key not in self._unmatched:
                self._unmatched.add(key)
                _LOGGER.warning(
                    "Nearby device not recognized: %s", self._why_unmatched(product_id, info.rssi)
                )
            found[key] = Waiting(
                key=key,
                uuid=uuid,
                name=record["name"] if record else self._name(replaces) if replaces else "New Tuya device",
                home_id=record["home_id"] if record else None,
                known=record is not None,
                replaces=replaces,
                product_id=product_id,
                version=advert.version,
                secure=advert.secure,
                by_mac=advert.mac is not None,
                info=info,
                since=since.get(info.address, now),
            )
        changed = found.keys() != self.waiting.keys()
        for key in self.waiting.keys() - found.keys():
            _LOGGER.info("%s is no longer seen in pairing mode", self.waiting[key].name)
        self.waiting = found
        for key in found.keys() - before.keys():
            if now - self._failed_at.get(key, now) > NEW_START:
                self._forget_failures(key)
        for device in found.values():
            # A device that was never on this account could be a neighbour's, and
            # adding it means giving it the WiFi password. So the owner decides.
            if (
                not self._may_add(device)
                and not (device.known or device.replaces)
                and now - device.since >= SETTLE
            ):
                if device.key not in self._asked:
                    self._asked.add(device.key)
                    self._notify(
                        f"nearby_{device.key}", "A Tuya device nearby is in pairing mode. Is it yours?"
                    )
        self._plan()
        ours = any(self._may_add(w) for w in found.values())
        if ours and self.status == "watching":
            self._set("ready_to_pair")
        elif not ours and self.status == "ready_to_pair":
            self._set("watching")
        elif changed:
            self._changed()

    def _forget_failures(self, key: str) -> None:
        for kept in (self._failures, self._not_before, self._failed_at):
            kept.pop(key, None)

    def _may_add(self, device: Waiting) -> bool:
        """Whether to add it without being asked."""
        if device.key in self.settings.get(c.CONF_EXCLUDED, []):
            return False
        return device.known or bool(device.replaces) or device.key in self.saved["allowed"]

    def _only_in_routines(self) -> dict[str, set[str]]:
        """Removed devices that were never seen on the account, with the functions used."""
        ours = {i for r in self.devices.values() for i in (r["id"], *r["old_ids"])}
        return {i: codes for i, codes in self._missing().items() if i not in ours}

    def _removed_of(self, product_id: str | None) -> str | None:
        """The removed device of this product, if there is exactly one."""
        if not product_id:
            return None
        named = {i: p for rule in self.rules for i, (_, p) in details(rule).items() if p}
        siblings = [set(d.codes) for d in self.current.values() if d.product_id == product_id]
        found = [
            device_id
            for device_id, codes in self._only_in_routines().items()
            if (
                named[device_id] == product_id
                if device_id in named
                else codes and any(codes <= sibling for sibling in siblings)
            )
        ]
        return found[0] if len(found) == 1 else None

    def _only_candidate(self, product_id: str | None) -> str | None:
        """The only removed device, unless it is known to be another model."""
        missing = list(self._only_in_routines())
        if len(missing) != 1:
            return None
        known = self._model_of(missing[0])
        return None if known and product_id and known != product_id else missing[0]

    def _model_of(self, device_id: str) -> str | None:
        """The model of a device, where a routine names it."""
        models = (details(rule).get(device_id, ("", ""))[1] for rule in self.rules)
        return next(filter(None, models), None)

    def _why_unmatched(self, product_id: str | None, signal: int) -> str:
        removed = [f"{self._name(i)} (model {self._model_of(i)})" for i in self._only_in_routines()]
        return f"model {product_id}, signal {signal} dBm. Removed: {', '.join(removed) or 'none'}"

    def _ids(self, key: str) -> list[str]:
        """Every ID a known device has had."""
        return [self.devices[key]["id"], *self.devices[key]["old_ids"]]

    def _name(self, device_id: str) -> str:
        """What a removed device was called."""
        names = (details(rule).get(device_id, ("", ""))[0] for rule in self.rules)
        return next(filter(None, names), None) or self._old_name(device_id) or UNKNOWN

    # The regular checks

    def _tuya_changed(self) -> bool:
        """Whether the Tuya integration gained or lost a device."""
        ids = frozenset(self._tuya_devices()) if self._tuya_managers() else None
        before, self._tuya_ids = self._tuya_ids, ids
        return before is not None and ids is not None and before != ids

    async def _check(self, _now: datetime) -> None:
        if self._lock.locked():
            return
        known = {key for key, w in self.waiting.items() if w.known}
        self._look()
        if not self.cloud.signed_in:
            return
        # A device asks to be paired once it has been removed or reset.
        if self._tuya_changed() or {key for key, w in self.waiting.items() if w.known} - known:
            await self.async_refresh()
        now = time.monotonic()
        if self._should_scan(now):
            self.entry.async_create_background_task(self.hass, self._scan(), "tuya_repair scan")
        if self.saved["jobs"] and now >= self._repair_at:
            async with self._lock:
                await self._run_jobs()
        if any(self._due(w, now) for w in self.waiting.values()):
            self.entry.async_create_background_task(self.hass, self._readd_due(), "tuya_repair re-add")

    def _starts_in(self, device: Waiting, now: float) -> float | None:
        """Seconds until a device is added without being asked, if it will be."""
        if not (self.cloud.signed_in and self.settings[c.CONF_SSID] and self._may_add(device)):
            return None
        return max(0.0, device.since + SETTLE - now, self._not_before.get(device.key, 0) - now)

    def _due(self, device: Waiting, now: float) -> bool:
        return self._starts_in(device, now) == 0

    @callback
    def _stop_timer(self) -> None:
        if self._timer:
            self._timer()
        self._timer = None

    @callback
    def _plan(self) -> None:
        """Check again at the moment the next device is due."""
        self._stop_timer()
        now = time.monotonic()
        if waits := [wait for w in self.waiting.values() if (wait := self._starts_in(w, now))]:
            self._timer = async_call_later(self.hass, min(waits) + 0.05, self._check)

    async def async_refresh(self, _now: datetime | None = None) -> None:
        """Compare the account with what was there before."""
        if self._lock.locked() or not self.cloud.signed_in:
            return
        async with self._lock:
            self._tuya_changed()  # from here on, any difference is new
            refused = {k: v for k, v in self.refused.items() if k == "token"}
            try:
                await self._compare(refused)
            except SignedOutError:
                await self._store.async_save(self.saved)
                return
            except CloudError as err:
                refused["devices"] = f"Listing devices: {err}"
            else:
                self.checked = time.time()
            for what, reason in refused.items():
                if self.refused.get(what) != reason:
                    self._log(f"Could not check Tuya. {reason}", ok=False)
            self.refused = refused
            await self._store.async_save(self.saved)
        self._changed()

    async def async_check_now(self) -> str:
        """Check because the owner asked. Returns what was found."""
        if self._lock.locked():
            raise HomeAssistantError("Tuya Repair is busy. Try again in a minute.")
        await asyncio.gather(self.async_refresh(), self._scan())
        self._look()
        scanners = [s for s in bluetooth.async_current_scanners(self.hass) if s.connectable]
        seen = list(bluetooth.async_discovered_service_info(self.hass, connectable=False))
        _LOGGER.info(
            "Bluetooth adapters: %s. Devices in range: %d. Tuya devices: %s",
            ", ".join(
                f"{s.name} ({'scanning' if s.scanning else 'not scanning'}, {s.current_mode})"
                for s in scanners
            )
            or "none",
            len(seen),
            "; ".join(self._sighting(info) for info in seen if self._doing(info)) or "none",
        )
        if self.refused:
            raise HomeAssistantError(f"Could not check everything. {' '.join(self.refused.values())}")
        state = self.state()
        removed = [d for d in state["devices"] if d["state"] == "removed" and not d["sub"]]
        found = []
        for device in removed:
            if device["waiting"]:
                found.append(f"{device['name']} is removed and was found over Bluetooth.")
            elif state["nearby"]:
                found.append(f"{device['name']} is removed.")
            else:
                found.append(f"{device['name']} is removed and was not found over Bluetooth.")
        if not any(s.scanning for s in scanners):
            found.append("Home Assistant's Bluetooth is not scanning.")
        if state["nearby"]:
            found.append("A new Tuya device was found over Bluetooth.")
        if not removed:
            found.insert(0, "No devices are removed.")
        for routine in state["routines"]:
            if any(d["back"] for d in routine["devices"]):
                found.append(f"Routine “{routine['name']}” needs repair.")
        return " ".join(found)

    async def _compare(self, refused: dict[str, str]) -> None:
        devices = await self.cloud.devices()
        self.current = {d.id: d for d in devices}
        present = {d.uuid for d in devices}
        returned = []
        for device in devices:
            record = self.devices.get(device.uuid)
            if record and (record["removed"] or record["id"] != device.id):
                returned.append(device)
            else:
                self._remember(device)
        try:
            self.rooms = await self.cloud.rooms()
        except SignedOutError:
            raise
        except CloudError:
            pass  # the rooms from last time still count
        else:
            for record in self.devices.values():
                room = self._room_with({record["id"]})
                if room or record["id"] in self.current:
                    record["room_id"] = room and room.id
        try:
            favorites = await self.cloud.favorites()
        except SignedOutError:
            raise
        except CloudError:
            pass
        else:
            for record in self.devices.values():
                if record["id"] in self.current:
                    record["favorite"] = favorites.get(record["id"])
        for uuid, record in self.devices.items():
            if uuid not in present and not record["removed"]:
                record["removed"] = True
                self._log(f"{record['name']} was removed from Tuya.", ok=False)
        try:
            self.rules = await self.cloud.scenes()
        except SignedOutError:
            raise
        except CloudError as err:
            refused["scenes"] = f"Reading routines: {err}"
        else:
            # A device that just came back counts too: its scenes are not repaired yet.
            working = self.current.keys() - {d.id for d in returned}
            gone = {r["id"] for r in self.devices.values()} - working
            before = self.saved["scenes"]
            self.saved["scenes"] = {i: r for i, r in before.items() if ids_in(r) & gone}
            for rule in self.rules:
                self.saved["scenes"].setdefault(rule["id"], rule)
        for device in returned:
            await self._returned(device, ours=False)
        if self.settings[c.CONF_REPAIR_SCENES] and "scenes" not in refused:
            await self._fix_old_ids()

    @callback
    def _remember(self, device: Device) -> None:
        old = self.devices.get(device.uuid, {})
        old_ids = set(old.get("old_ids", [])) | ({old["id"]} if old else set())
        self.devices[device.uuid] = {
            "id": device.id,
            "old_ids": sorted(old_ids - {device.id}),
            "name": device.name,
            "product_id": device.product_id,
            "home_id": device.home_id,
            "sub": device.sub,
            "removed": False,
        }
        if old.get("home_id") == device.home_id:
            # Missing means not known. None means none.
            self.devices[device.uuid] |= {k: old[k] for k in ("room_id", "favorite") if k in old}

    async def _fix_old_ids(self) -> None:
        """Repair scenes that still name an ID a device had earlier, or show a device that is back as removed."""
        in_use = {i for rule in self.rules for i in device_codes(rule)} - self.current.keys()
        busy = {job["old_id"] for job in self.saved["jobs"]}
        marked = self._still_marked()
        self._mark_tries = {i: self._mark_tries.get(i, 0) for i in marked}
        for device_id in marked.keys() - busy:
            if self._mark_tries[device_id] < MARK_TRIES:
                self._mark_tries[device_id] += 1
                self._add_job(self.current[device_id].name, device_id, device_id, marked[device_id])
        for record in self.devices.values():
            for old_id in in_use.intersection(record["old_ids"]) - busy:
                if not record["removed"]:
                    self._add_job(record["name"], old_id, record["id"], self._rules_with(old_id))
        if self.saved["jobs"]:
            await self._run_jobs()

    def _still_marked(self) -> dict[str, list[dict[str, Any]]]:
        """Devices on the account that scenes show as removed, with those scenes."""
        found: dict[str, list[dict[str, Any]]] = {}
        for rule in self.rules:
            for device_id, removed in marked_removed(rule).items():
                if removed and device_id in self.current:
                    found.setdefault(device_id, []).append(rule)
        return found

    def _rules_with(self, device_id: str) -> list[dict[str, Any]]:
        return [rule for rule in self.rules if device_id in ids_in(rule)]

    # Putting a device back

    async def async_readd(self, key: str, replaces: str | None = None) -> None:
        """Add one device now, because the owner asked. They may say which removed device it is."""
        if self._lock.locked():
            raise HomeAssistantError("Another repair is running. Try again in a minute.")
        self._look()
        if key not in self.waiting:
            await self._scan()
        async with self._lock:
            self._look()
            # Until its whole advert is in, a device goes by its address.
            named = (w for w in self.waiting.values() if key in (w.key, w.info.address))
            if (device := next(named, None)) is None:
                raise HomeAssistantError("The device was not found over Bluetooth.")
            key = device.key
            if not self.cloud.signed_in or not self.settings[c.CONF_SSID]:
                raise HomeAssistantError("Sign in and enter your WiFi details first.")
            if replaces in self._only_in_routines() and not device.known:
                device.replaces = replaces
            if not device.known and key not in self.saved["allowed"]:
                self.saved["allowed"].append(key)
            if reason := await self._try(device):
                raise HomeAssistantError(f"{device.name} could not be added: {reason}")

    async def async_readd_all(self) -> None:
        """Add every waiting device that isn't excluded, without the usual delay."""
        self._look()
        for device in [w for w in self.waiting.values() if self._may_add(w)]:
            await self.async_readd(device.key)

    async def _readd_due(self) -> None:
        if self._lock.locked():
            return
        async with self._lock:
            self._look()
            for device in list(self.waiting.values()):
                if self._due(device, time.monotonic()):
                    await self._try(device)

    async def _try(self, device: Waiting) -> str | None:
        """Add a device. Returns why it failed, if it did."""
        if device.uuid is None:
            await self._scan()  # its ID comes with the rest of its advert
            self._look()
            same = (w for w in self.waiting.values() if w.info.address == device.info.address)
            if (whole := next(same, None)) is None:
                return "it turned out to be set up already"
            device = replace(whole, replaces=whole.replaces or device.replaces)
        try:
            await self._pair(device)
        except (CloudError, SetupError) as err:
            reason = str(err)
        except Exception:
            _LOGGER.exception("Unexpected error while adding a device")
            reason = "an unexpected error, see Home Assistant's log"
        else:
            self._forget_failures(device.key)
            self._ignore_before[device.key] = time.monotonic()
            self.waiting.pop(device.key, None)
            return None
        failures = self._failures.get(device.key, 0)
        self._failures[device.key] = failures + 1
        self._failed_at[device.key] = time.monotonic()
        self._not_before[device.key] = time.monotonic() + RETRY_AFTER[min(failures, len(RETRY_AFTER) - 1)]
        text = f"{device.name} could not be added back: {reason}."
        self._log(text, ok=False)
        self._set("failed" if self.cloud.signed_in else "signed_out", text)
        self._notify(
            device.key,
            f"{text}\n\nHome Assistant will try again.",
        )
        await self._store.async_save(self.saved)
        return reason

    async def _pair(self, device: Waiting) -> None:
        self._set("pairing", device.name)
        before = {d.id for d in await self.cloud.devices()}
        home_id = device.home_id or self._likely_home() or next(iter(await self.cloud.homes()), None)
        token = await self.cloud.pairing_token(home_id, device.uuid, device.secure, device.by_mac)
        self.refused.pop("token", None)
        key = "available" if token.auth_key and token.auth_random else "not available"
        steps = [
            f"model {device.product_id}, Bluetooth version {device.version}, "
            f"security {2 if device.secure else 1}, region {self.cloud.region}, encryption key {key}"
        ]

        async def online(method: str) -> Device:
            self._set("joining", f"{device.name}: WiFi details sent ({method})")
            return await self.cloud.wait_for_device(JOIN_TIMEOUT, token, device.uuid, before)

        try:
            joined = await async_send_wifi(
                partial(async_connect, self.hass, device.info.address, device.name),
                token,
                self.settings[c.CONF_SSID],
                self.settings[c.CONF_WIFI_PASSWORD],
                device.uuid,
                self.settings[c.CONF_ALLOW_PLAINTEXT],
                device.secure,
                self.cloud.security_settings,
                online,
                steps,
            )
        except (CloudError, SetupError):
            _LOGGER.warning("Steps taken to add %s: %s", device.name, "; ".join(steps))
            raise
        _LOGGER.info("Steps taken to add %s: %s", device.name, "; ".join(steps))
        if device.key in self.saved["allowed"]:
            self.saved["allowed"].remove(device.key)
        joined = await self._restore(joined, device)
        self.current[joined.id] = joined
        await self._returned(joined, ours=True, replaces=device.replaces)

    async def _restore(self, joined: Device, device: Waiting) -> Device:
        """Give a device back its name, room and place among the favorites. Tuya forgets them."""
        record = self.devices.get(joined.uuid, {})
        if (device.known or device.replaces) and device.name not in (joined.name, UNKNOWN):
            try:
                await self.cloud.rename(joined.id, device.name)
                joined = replace(joined, name=device.name)
            except CloudError as err:
                self._log(f"{device.name} could not be renamed: {err}.", ok=False)
        room = self._old_room(joined, device.replaces)
        if room and joined.id not in room.devices:
            try:
                await self.cloud.put_in_room(joined.id, room.id)
            except CloudError as err:
                self._log(f"{device.name} could not be put in {room.name}: {err}.", ok=False)
        elif (
            not room
            and "room_id" not in record
            and device.name != UNKNOWN
            and (device.replaces or device.known)
        ):
            self._log(f"{device.name} has no room, because its earlier one is not known.")
        if (style := record.get("favorite", CARD_STYLE)) and joined.home_id:
            try:
                if joined.id not in await self.cloud.favorites():
                    await self.cloud.add_favorite(joined.id, joined.home_id, style)
            except CloudError as err:
                self._log(f"{device.name} could not be added to the favorites: {err}.", ok=False)
        return joined

    def _room_with(self, device_ids: set[str]) -> Room | None:
        return next((room for room in self.rooms if room.devices & device_ids), None)

    def _old_room(self, joined: Device, replaces: str | None) -> Room | None:
        """The room a device was in: the last one seen, where Tuya still lists it, or its area here."""
        record = self.devices.get(joined.uuid)
        if record and "room_id" in record:
            return next((r for r in self.rooms if r.id == record["room_id"]), None)
        old_ids = {record["id"], *record["old_ids"]} if record else {replaces} if replaces else set()
        room = self._room_with(old_ids)
        if room is None and (area := self._old_area(old_ids)):
            named = [r for r in self.rooms if r.name.strip().casefold() == area.strip().casefold()]
            room = next((r for r in named if r.home_id == joined.home_id), None)
        return room if room and room.home_id == joined.home_id else None

    def _old_area(self, device_ids: set[str]) -> str | None:
        """The Home Assistant area of a device."""
        registry, names = dr.async_get(self.hass), {(c.TUYA_DOMAIN, i) for i in device_ids}
        for entry in self.hass.config_entries.async_entries(c.TUYA_DOMAIN):
            for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
                if device.identifiers & names and device.area_id:
                    area = ar.async_get(self.hass).async_get_area(device.area_id)
                    return area.name if area else None
        return None

    def _likely_home(self) -> str | None:
        """The home whose scenes are missing a device."""
        missing = self._missing().keys()
        return next((r["gid"] for r in self.rules if device_codes(r).keys() & missing), None)

    async def _returned(self, device: Device, ours: bool, replaces: str | None = None) -> None:
        """Use a device under its new ID from now on, and repair its scenes."""
        record = self.devices.get(device.uuid)
        self._remember(device)
        self._log(f"{device.name} was added back to Tuya{'' if ours else ' outside Tuya Repair'}.")
        if ours:
            self._notify(device.uuid, f"{device.name} was removed from Tuya and is back.")
        if not self.settings[c.CONF_REPAIR_SCENES]:
            self._set("watching")
            return
        if record:
            rules = [r for r in self.saved["scenes"].values() if record["id"] in ids_in(r)]
            self._add_job(device.name, record["id"], device.id, rules)
        else:
            # First seen while already removed, so only its functions can link it to a scene.
            missing = self._only_in_routines()
            fits = [old_id for old_id, codes in missing.items() if codes <= set(device.codes)]
            if replaces in missing:
                fits = [replaces]
            if self._rules_with(device.id):  # Tuya gave it the ID it had
                fits = [device.id]
            if len(fits) == 1:
                self._add_job(device.name, fits[0], device.id, self._rules_with(fits[0]))
        await self._run_jobs()

    def _missing(self) -> dict[str, set[str]]:
        """Devices that scenes use but that aren't on the account, with the functions used."""
        ours = {i for r in self.devices.values() for i in (r["id"], *r["old_ids"])}
        found: dict[str, set[str]] = {}
        for rule in self.rules:
            marks = marked_removed(rule)
            for device_id, codes in device_codes(rule).items():
                # A device shared by someone else is not on the account, but works.
                gone = device_id in ours or marks.get(device_id, True)
                if device_id not in self.current and gone:
                    found.setdefault(device_id, set()).update(codes)
        return found

    # Repairing scenes

    async def async_replace(self, old_id: str, new_id: str) -> None:
        """Use another device in every scene that names a removed one, because the owner asked."""
        if self._lock.locked():
            raise HomeAssistantError("Another repair is running. Try again in a minute.")
        async with self._lock:
            if new_id not in self.current:
                raise HomeAssistantError("That device is not on your Tuya account right now.")
            self._add_job(self.current[new_id].name, old_id, new_id, self._rules_with(old_id))
            if problems := await self._run_jobs():
                raise HomeAssistantError(" ".join(problems))

    @callback
    def _add_job(self, name: str, old_id: str, new_id: str, rules: list[Any]) -> None:
        # A repair still open from last time carries on under the newest ID.
        self.saved["jobs"] = [j for j in self.saved["jobs"] if old_id not in (j["new_id"], j["old_id"])]
        self.saved["jobs"].append(
            {"name": name, "old_id": old_id, "new_id": new_id, "rules": rules, "tries": 0}
        )

    async def _run_jobs(self) -> list[str]:
        """Repair scenes until nothing is left to repair. Returns problems."""
        # Written down first, so a restart from here on finishes the job.
        await self._store.async_save(self.saved)
        all_problems: list[str] = []
        for job in list(self.saved["jobs"]):
            self._set("repairing", job["name"])
            old_id, new_id = job["old_id"], job["new_id"]
            try:
                done, problems, again = await async_repair_scenes(self.cloud, job["rules"], old_id, new_id)
            except SignedOutError:
                return ["Not signed in to Smart Life."]  # carries on after the next sign-in
            except CloudError as err:
                done, problems, again = [], [f"Routines could not be read yet: {err}."], job["rules"]
            for rule in job["rules"]:
                self.saved["scenes"][rule["id"]] = rule
            self.saved["scenes"] = {i: with_id(r, old_id, new_id) for i, r in self.saved["scenes"].items()}
            job["rules"], job["tries"] = again, job["tries"] + 1
            if not again or job["tries"] >= REPAIR_TRIES:
                self.saved["jobs"].remove(job)
            for name in done:
                self._log(f"Routine {name} was repaired with {job['name']}.")
            for problem in problems:
                self._log(problem, ok=False)
            if problems:
                later = "\n\nHome Assistant will try again." if job in self.saved["jobs"] else ""
                self._notify(f"scenes_{new_id}", "\n".join(f"- {p}" for p in problems) + later)
            elif job["tries"] > 1:
                self._dismiss(f"scenes_{new_id}")
            all_problems += problems
        tries = max((job["tries"] for job in self.saved["jobs"]), default=1)
        self._repair_at = time.monotonic() + REPAIR_AFTER[min(tries, len(REPAIR_AFTER)) - 1]
        try:
            self.rules = await self.cloud.scenes()
        except CloudError as err:
            _LOGGER.debug("Routines not read again: %s", err)
        await self._store.async_save(self.saved)
        self._set("watching")
        return all_problems

    # What the page shows

    def _old_name(self, device_id: str) -> str | None:
        """What Home Assistant called a device it has since deleted. It remembers for 30 days."""
        slugs = [
            entity.entity_id.split(".", 1)[1]
            for entity in er.async_get(self.hass).deleted_entities.values()
            if entity.platform == c.TUYA_DOMAIN and entity.unique_id.startswith(f"tuya.{device_id}")
        ]
        name = os.path.commonprefix(slugs).strip("_") if len(slugs) > 1 else ""
        return name.replace("_", " ").capitalize() or None

    def _online(self, device: Device) -> bool:
        """The Tuya integration hears about this at once, so its word is fresher."""
        live = self._tuya_devices().get(device.id)
        return device.online if live is None else bool(live.online)

    @callback
    def state(self) -> dict[str, Any]:
        """Everything the page shows."""
        settings = self.settings
        excluded = settings[c.CONF_EXCLUDED]
        account = settings[c.CONF_ACCOUNT] or {}
        devices = []
        states: dict[str, tuple[str, str]] = {}  # Tuya ID: name, state
        for key, record in self.devices.items():
            device = self.current.get(record["id"])
            state = "removed" if record["removed"] or not device else "offline"
            if device and state != "removed" and self._online(device):
                state = "online"
            states[record["id"]] = (record["name"], state)
            for old_id in record["old_ids"]:
                states.setdefault(old_id, (record["name"], "removed"))
            devices.append(
                {
                    "key": key,
                    "name": record["name"],
                    "state": state,
                    "waiting": key in self.waiting,
                    "automatic": key not in excluded and not record["sub"],
                    "sub": record["sub"],
                }
            )
        missing, marked = self._missing(), self._still_marked()
        waiting = {i: k for k in self.waiting.keys() & self.devices.keys() for i in self._ids(k)}
        now = time.monotonic()
        starts = {w.key: self._starts_in(w, now) for w in self.waiting.values()}
        nearby = {w.replaces: w.key for w in self.waiting.values() if w.replaces}
        waiting |= nearby
        unmatched = []
        for device_id in missing.keys() - states.keys():
            states[device_id] = (self._name(device_id), "removed")
            key = nearby.get(device_id)
            if key is None:
                unmatched.append(states[device_id][0])
            devices.append(
                {
                    "key": key,
                    "name": states[device_id][0],
                    "state": "removed",
                    "waiting": key is not None,
                    "automatic": key is not None and key not in excluded,
                    "sub": False,
                }
            )
        for shown in devices:
            shown["starts_in"] = starts.get(shown["key"])
        order = ("removed", "offline", "online")
        by_name = sorted(self.current.values(), key=lambda d: d.name.casefold())
        return {
            "status": self.status,
            "detail": self.detail,
            "checked": self.checked,
            "refused": list(self.refused.values()),
            "signed_in": self.cloud.signed_in,
            "username": account.get("username", ""),
            "country_code": account.get("country_code")
            or COUNTRY_CODES.get(self.hass.config.country or "", ""),
            "settings": {
                key: settings[key] for key in (c.CONF_SSID, c.CONF_REPAIR_SCENES, c.CONF_ALLOW_PLAINTEXT)
            },
            "devices": sorted(devices, key=lambda d: (order.index(d["state"]), d["name"].casefold())),
            "nearby": [
                {
                    "key": w.key,
                    "signal": w.info.rssi,
                    "starts_in": starts[w.key],
                    "maybe": unmatched[0] if len(unmatched) == 1 else None,
                }
                for w in self.waiting.values()
                if not w.known and not w.replaces
            ],
            "routines": [
                {
                    "id": rule["id"],
                    "name": rule.get("name") or "Unnamed",
                    "type": "scene" if rule["ruleGenre"] == SCENE else "automation",
                    "status": "enable" if rule.get("enabled") else "disable",
                    "devices": [
                        {
                            "id": device_id,
                            "name": states.get(device_id, ("Shared device", ""))[0],
                            "state": "removed"
                            if rule in marked.get(device_id, [])
                            else states.get(device_id, ("", "shared"))[1],
                            "back": rule in marked.get(device_id, []),
                            "waiting": waiting.get(device_id),
                            "starts_in": starts.get(waiting.get(device_id, "")),
                            "fits": [
                                {"id": d.id, "name": d.name}
                                for d in by_name
                                if device_id in missing and missing[device_id] <= set(d.codes)
                            ],
                        }
                        for device_id in device_codes(rule)
                    ],
                }
                for rule in sorted(self.rules, key=lambda r: str(r.get("name")).casefold())
            ],
            "log": self.saved["log"][:100],
        }
