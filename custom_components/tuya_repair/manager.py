"""Watches for the reset device over Bluetooth and runs the re-add."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from bleak import BleakClient
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth, persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from . import const as c
from .ble import SetupError, async_send_wifi
from .cloud import EXPIRED, CloudError, PairingToken, TuyaCloud
from .protocol import SERVICE_A201, SERVICE_FD50, parse_advertisement
from .scenes import async_repair_scenes, async_test_scenes, scenes_using, with_id
from .sharing import SharingCloud

_LOGGER = logging.getLogger(__name__)

CHECK_EVERY = timedelta(seconds=30)
SAVE_EVERY = timedelta(hours=6)
# Long enough that a phone can finish pairing first if someone is doing that.
SETTLE = 120
STALE = 90
RETRY_AFTER = (300, 900, 3600)
REPAIR_TRIES = 8
MISSING_EVERY = 600
JOIN_TIMEOUT = 240  # the token lasts 300


def make_cloud(hass: HomeAssistant, data: dict[str, Any]) -> TuyaCloud:
    """The client for whichever sign-in the owner chose."""
    if entry_id := data.get(c.CONF_TUYA_ENTRY):
        return SharingCloud(hass, entry_id, data.get(c.CONF_STYLE, ""))
    return TuyaCloud(
        async_get_clientsession(hass),
        c.REGIONS[data[c.CONF_REGION]],
        data[c.CONF_ACCESS_ID],
        data[c.CONF_ACCESS_SECRET],
    )


class ReaddManager:
    """Everything for one device."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Set up without starting."""
        self.hass, self.entry = hass, entry
        self.cloud = make_cloud(hass, dict(entry.data))
        self.status = "watching"
        self.detail: str | None = None
        self._store = self.store(hass, entry)
        self._saved: dict[str, Any] = {}
        self._listeners: set[Callable[[], None]] = set()
        self._lock = asyncio.Lock()
        self._ready: bluetooth.BluetoothServiceInfoBleak | None = None
        self._ready_since = 0.0
        self._ignore_before = 0.0
        self._failures = 0
        self._not_before = 0.0
        self._repair_at = 0.0
        self._look_up_at = 0.0

    @staticmethod
    def store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, Any]]:
        """Where the saved routines live."""
        return Store(hass, 1, f"{c.DOMAIN}.{entry.entry_id}")

    @property
    def saved(self) -> dict[str, Any]:
        """The saved routines, and any repair in progress."""
        return self._saved

    @property
    def last_seen(self) -> str | None:
        """Address of the device, if it is currently asking to be paired."""
        return self._ready.address if self._ready else None

    @callback
    def listen(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call back whenever the status changes."""
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _set(self, status: str, detail: str | None = None) -> None:
        self.status, self.detail = status, detail
        for listener in list(self._listeners):
            listener()

    async def async_start(self) -> None:
        """Load what was saved and begin watching."""
        self._saved = await self._store.async_load() or {}
        for uuid in (SERVICE_FD50, SERVICE_A201):
            self.entry.async_on_unload(
                bluetooth.async_register_callback(
                    self.hass,
                    self._on_advert,
                    bluetooth.BluetoothCallbackMatcher(service_data_uuid=uuid, connectable=True),
                    bluetooth.BluetoothScanningMode.ACTIVE,
                )
            )
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._check, CHECK_EVERY))
        self.entry.async_on_unload(async_track_time_interval(self.hass, self._save, SAVE_EVERY))
        self.entry.async_create_background_task(self.hass, self._save(), "tuya_repair first save")

    @callback
    def _on_advert(self, info: bluetooth.BluetoothServiceInfoBleak, _change: Any) -> None:
        if self._ready is None and self._is_ours(info):
            self._look()

    def _is_ours(self, info: bluetooth.BluetoothServiceInfoBleak) -> bool:
        """Whether this is our device, and it is asking to be paired."""
        advert = parse_advertisement(info.service_data, info.manufacturer_data)
        data = self.entry.data
        return bool(
            advert and not advert.bound and advert.matches(data[c.CONF_PRODUCT_ID], data.get(c.CONF_UUID))
        )

    @callback
    def _look(self) -> None:
        """Refresh what Bluetooth can see.

        Home Assistant only announces adverts that change, and a waiting device
        repeats the same one, so the current list is what shows it is still there.
        """
        now = time.monotonic()
        found = next(
            (
                info
                for info in bluetooth.async_discovered_service_info(self.hass, connectable=True)
                if info.time > max(now - STALE, self._ignore_before) and self._is_ours(info)
            ),
            None,
        )
        if found:
            self._saved["missing"] = True
            if self._ready is None:
                self._ready_since = now
        self._ready = found
        if found and self.status == "watching":
            self._set("ready_to_pair")
        elif not found and self.status == "ready_to_pair":
            self._set("watching")

    async def _check(self, _now: datetime) -> None:
        if self._lock.locked():
            return
        self._look()
        now = time.monotonic()
        if (
            self._ready
            and self.entry.data[c.CONF_AUTO]
            and now - self._ready_since >= SETTLE
            and now >= self._not_before
        ):
            self.async_readd()
        elif self._saved.get("repair") and now >= self._repair_at:
            async with self._lock:
                problems = await self._repair()
            self._report(problems)
        elif self._saved.get("missing") and not self._ready and now >= self._look_up_at:
            self._look_up_at = now + MISSING_EVERY
            await self._save()

    @callback
    def async_readd(self) -> asyncio.Task[None]:
        """Start re-adding, tied to the life of this entry."""
        return self.entry.async_create_background_task(self.hass, self._readd(), "tuya_repair")

    async def _save(self, _now: datetime | None = None) -> None:
        """Remember what depends on the device while it is healthy."""
        data = self.entry.data
        tuya_id = data[c.CONF_TUYA_ID]
        if self._lock.locked() or self.last_seen:
            return
        home = data.get(c.CONF_HOME_ID)
        try:
            # Raises if Tuya has dropped the device, which leaves the saved
            # routines as they were when they still included it.
            await self.cloud.device(tuya_id)
            if self._saved.get("missing"):
                await self._returned(tuya_id)  # under the same ID
                return
            if home and data[c.CONF_REPAIR_SCENES] and not self._saved.get("repair"):
                self._saved["scenes"] = scenes_using(await self.cloud.scenes(home), tuya_id)
        except CloudError as err:
            _LOGGER.debug("Routines not saved: %s", err)
            if await self._came_back_another_way(tuya_id):
                return
        try:
            await self._token()
        except CloudError as err:
            self._report_cloud(err)
        else:
            ir.async_delete_issue(self.hass, c.DOMAIN, f"cloud_{self.entry.entry_id}")
        await self._store.async_save(self._saved)

    async def _came_back_another_way(self, old_id: str) -> bool:
        """Notice a re-add done with the phone, or one that finished late."""
        data = self.entry.data
        if not data.get(c.CONF_UUID):
            return False
        try:
            new_id = await self.cloud.find_device(data[c.CONF_UID], data[c.CONF_UUID])
        except CloudError:
            return False
        if new_id is None:
            self._saved["missing"] = True
        if new_id is None or new_id == old_id:
            return False
        await self._returned(new_id)
        return True

    async def _returned(self, new_id: str) -> None:
        """The device is back without this integration having finished a re-add."""
        if self._lock.locked():
            return
        async with self._lock:
            self._failures, self._not_before = 0, 0.0
            problems = await self._adopt(new_id)
        self._report(problems)

    async def async_test(self) -> None:
        """Check on the owner's request that routines can be repaired."""
        data = self.entry.data
        if not data.get(c.CONF_HOME_ID):
            text = "Tuya did not say which home this device is in, so routines can't be repaired."
        else:
            try:
                await self.cloud.device(data[c.CONF_TUYA_ID])
                rules = scenes_using(await self.cloud.scenes(data[c.CONF_HOME_ID]), data[c.CONF_TUYA_ID])
                text = await async_test_scenes(self.cloud, data[c.CONF_HOME_ID], rules, data[c.CONF_TUYA_ID])
            except CloudError as err:
                text = (
                    f"Tuya refused the scene test: {err}. "
                    "If a scene called “Tuya Repair test” is in Smart Life, delete it."
                )
        persistent_notification.async_create(
            self.hass, text, "Scene repair test", f"{c.DOMAIN}_{self.entry.entry_id}_test"
        )

    async def _token(self) -> PairingToken:
        data = self.entry.data
        return await self.cloud.pairing_token(
            data[c.CONF_UID], data.get(c.CONF_HOME_ID), self.hass.config.time_zone, data.get(c.CONF_UUID)
        )

    @callback
    def _report_cloud(self, err: CloudError) -> None:
        """Warn before the access is needed, not after a failed re-add."""
        _LOGGER.warning("Tuya cloud check failed: %s", err)
        if err.code in EXPIRED or err.code in (1004, 1106, 2009, 28841105):
            ir.async_create_issue(
                self.hass,
                c.DOMAIN,
                f"cloud_{self.entry.entry_id}",
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                learn_more_url="https://iot.tuya.com",
                translation_key="cloud_access",
                translation_placeholders={"reason": str(err), "device": self.entry.title},
            )

    async def _connect(self, on_disconnect: Callable[[BleakClient], None]) -> BleakClient:
        assert self._ready
        device = bluetooth.async_ble_device_from_address(self.hass, self._ready.address, connectable=True)
        if device is None:
            raise SetupError("it went out of Bluetooth range")
        return await establish_connection(
            BleakClient, device, self.entry.title, disconnected_callback=on_disconnect, max_attempts=3
        )

    async def _readd(self) -> None:
        if self._lock.locked():
            return
        async with self._lock:
            try:
                problems = await self._run()
            except (CloudError, SetupError) as err:
                self._failed(str(err))
            except Exception:
                _LOGGER.exception("Unexpected error while re-adding")
                self._failed("an unexpected error, see the log")
            else:
                self._failures, self._not_before = 0, 0.0
                self._ready, self._ignore_before = None, time.monotonic()
                self._report(problems)

    @callback
    def _report(self, problems: list[str]) -> None:
        self._set("watching", "; ".join(problems) or None)
        text = f"{self.entry.title} was removed from Tuya and is back."
        if problems:
            text += "\n\n" + "\n".join(f"- {p}" for p in problems)
        if self._saved.get("repair"):
            text += "\n\nHome Assistant will try the unfinished routines again."
        elif not problems and self._saved.get("scenes"):
            text += " Its Smart Life routines are repaired."
        persistent_notification.async_create(
            self.hass, text, "Tuya device re-added", f"{c.DOMAIN}_{self.entry.entry_id}"
        )

    @callback
    def _failed(self, reason: str) -> None:
        self._saved["missing"] = True  # it may still have joined, just late
        wait = RETRY_AFTER[min(self._failures, len(RETRY_AFTER) - 1)]
        self._failures += 1
        self._not_before = time.monotonic() + wait
        _LOGGER.warning("Could not re-add %s: %s", self.entry.title, reason)
        self._set("failed", reason)
        persistent_notification.async_create(
            self.hass,
            f"{self.entry.title} could not be added back: {reason}.\n\n"
            "Make sure it has been fed. Home Assistant keeps trying while it can see the device.",
            "Tuya device needs attention",
            f"{c.DOMAIN}_{self.entry.entry_id}",
        )

    async def _run(self) -> list[str]:
        data = self.entry.data
        self._look()
        if self._ready is None:
            raise SetupError("it is not asking to be paired over Bluetooth right now")
        self._set("pairing")
        token = await self._token()
        method = await async_send_wifi(
            self._connect,
            token,
            data[c.CONF_SSID],
            data[c.CONF_WIFI_PASSWORD],
            data.get(c.CONF_UUID),
            data[c.CONF_ALLOW_PLAINTEXT],
        )
        self._set("joining", f"WiFi details sent ({method})")
        new_id = await self.cloud.wait_for_device(token, JOIN_TIMEOUT, uuid=data.get(c.CONF_UUID))
        return await self._adopt(new_id)

    async def _adopt(self, new_id: str) -> list[str]:
        """Watch the returned device from now on, and repair its routines."""
        data = self.entry.data
        old_id = data[c.CONF_TUYA_ID]
        self._saved.pop("missing", None)
        self._set("repairing")
        # Written down first, so a restart from here on finishes the job.
        rules = self._saved.get("scenes")
        if data[c.CONF_REPAIR_SCENES] and data.get(c.CONF_HOME_ID) and rules:
            self._saved["repair"] = {"old_id": old_id, "new_id": new_id, "rules": rules, "tries": 0}
            await self._store.async_save(self._saved)
        self.hass.config_entries.async_update_entry(self.entry, data={**data, c.CONF_TUYA_ID: new_id})
        return await self._repair()

    async def _repair(self) -> list[str]:
        """Repair what is left to repair. Returns problems."""
        if not (job := self._saved.get("repair")):
            return []
        try:
            problems, again = await async_repair_scenes(
                self.cloud, self.entry.data[c.CONF_HOME_ID], job["rules"], job["old_id"], job["new_id"]
            )
        except CloudError as err:
            problems, again = [f"Smart Life routines could not be read yet: {err}."], job["rules"]
        self._saved["scenes"] = [
            with_id(rule, job["old_id"], job["new_id"]) for rule in self._saved["scenes"]
        ]
        job["rules"], job["tries"] = again, job["tries"] + 1
        self._repair_at = time.monotonic() + RETRY_AFTER[min(job["tries"], len(RETRY_AFTER)) - 1]
        if not again or job["tries"] >= REPAIR_TRIES:
            del self._saved["repair"]
        await self._store.async_save(self._saved)
        return problems
