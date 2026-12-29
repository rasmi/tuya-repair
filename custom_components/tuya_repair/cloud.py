"""The Tuya cloud calls a repair needs, made with the Tuya integration's sign-in.

The Tuya integration signs in with a user code and a QR code scan.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .const import TUYA_DOMAIN

try:
    from tuya_sharing.exceptions import ApiRequestException
except ImportError:  # older versions return the refusal instead

    class ApiRequestException(Exception):  # type: ignore[no-redef]
        """Never raised by those versions."""


SCENES = "/v2.0/cloud/scene/rule"
PAIRING = "/v1.0/device/paring/token"
# Tuya's library puts "m/" after the version in its paths, the documented calls do not.
STYLES = ("", "m/")
# Not a refusal, so trying the other style would tell nothing.
NO_ANSWER = ("network", "not_ready")


class CloudError(Exception):
    """Tuya refused a request."""

    def __init__(self, code: str, message: str) -> None:
        """Keep the code so callers can react to it."""
        super().__init__(f"{message} (code {code})")
        self.code = code


@dataclass(frozen=True)
class PairingToken:
    """A one-time permission for a device to join an account."""

    value: str = field(repr=False)
    auth_key: bytes | None = field(default=None, repr=False)
    auth_random: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Device:
    """A device on the account."""

    id: str
    uuid: str
    name: str
    product_id: str
    home_id: str | None
    codes: list[str]
    sub: bool  # joins through a hub
    online: bool
    active_time: int


class TuyaCloud:
    """Uses the Tuya integration's own signed-in client."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Create the client for one entry of the Tuya integration."""
        self._hass, self._entry_id = hass, entry_id
        self._styles: dict[str, str] = {}

    @property
    def manager(self) -> Any:
        """The Tuya integration's device manager, looked up each time because it can reload."""
        entry = self._hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.domain != TUYA_DOMAIN or entry.state is not ConfigEntryState.LOADED:
            raise CloudError("not_ready", "the Tuya integration is not running")
        return entry.runtime_data.manager

    async def _request(self, method: str, path: str, params: Any = None, body: Any = None) -> Any:
        api = self.manager.customer_api
        args = {"PUT": (path, body), "POST": (path, params, body)}.get(method, (path, params))
        try:
            answer = await self._hass.async_add_executor_job(getattr(api, method.lower()), *args)
        except ApiRequestException as err:
            raise CloudError(str(err.error_code), str(err.error_message)) from err
        except (OSError, ValueError) as err:
            raise CloudError("network", f"could not reach Tuya: {type(err).__name__}") from err
        if answer is None:
            raise CloudError("http", "Tuya rejected the request outright")
        if not answer.get("success"):
            raise CloudError(str(answer.get("code", "unknown")), str(answer.get("msg", "no reason given")))
        return answer.get("result")

    async def call(self, method: str, path: str, params: Any = None, body: Any = None) -> Any:
        """Make one of the documented calls, in whichever path style Tuya accepts."""
        version, _, rest = path.lstrip("/").partition("/")
        kind = rest.split("/")[1]
        refusal: CloudError | None = None
        for style in (self._styles[kind],) if kind in self._styles else STYLES:
            try:
                result = await self._request(method, f"/{version}/{style}{rest}", params, body)
            except CloudError as err:
                if err.code in NO_ANSWER:
                    raise
                refusal = refusal or err
            else:
                self._styles[kind] = style
                return result
        assert refusal
        raise refusal

    async def homes(self) -> list[str]:
        """IDs of the account's homes."""
        return [str(h["ownerId"]) for h in await self._request("GET", "/v1.0/m/life/users/homes") or []]

    async def devices(self) -> list[Device]:
        """Every device, from the calls the Tuya integration itself uses."""
        found = []
        for home_id in await self.homes():
            listed = await self._request("GET", "/v1.0/m/life/ha/home/devices", {"homeId": home_id})
            found += [_device(raw, home_id) for raw in listed or []]
        return found

    async def pairing_token(self, home_id: str | None, time_zone: str, uuid: str | None) -> PairingToken:
        """Ask for a token, with the Bluetooth key when Tuya will give one."""
        body: dict[str, Any] = {"uid": self.manager.customer_api.token_info.uid, "time_zone_id": time_zone}
        if home_id:
            body["home_id"] = home_id
        result = None
        if uuid:
            try:
                result = await self.call(
                    "POST", PAIRING, None, {**body, "paring_type": "BLE", "extension": {"uuid": uuid}}
                )
            except CloudError as err:
                if err.code in NO_ANSWER:
                    raise
        if result is None:
            result = await self.call("POST", PAIRING, None, {**body, "paring_type": "EZ"})
        extra = result.get("extension") or {}
        return PairingToken(
            value=result["region"] + result["token"] + result["secret"],
            auth_key=_hex16(extra.get("encrypt_key")),
            auth_random=_hex16(extra.get("random")),
        )

    async def wait_for_device(
        self, timeout: float, uuid: str | None, before: set[str], interval: float = 5
    ) -> Device:
        """Wait until the device is on the account again."""
        started = time.time() - 120  # allows for a clock that is a little off
        deadline = time.monotonic() + timeout
        while True:
            try:
                for device in await self.devices():
                    ours = device.uuid == uuid if uuid else device.id not in before
                    if ours and device.active_time >= started:
                        return device
            except CloudError:
                pass  # it may well have joined, so one bad reply is no reason to give up
            if time.monotonic() >= deadline:
                raise CloudError("timeout", "it did not come online; check the WiFi name and password")
            await asyncio.sleep(interval)

    async def scene_list(self) -> list[dict[str, Any]]:
        """Every automation and tap-to-run scene, without details."""
        found: dict[str, dict[str, Any]] = {}
        for home_id in await self.homes():
            for kind in ("automation", "scene"):
                for page in range(1, 11):
                    result = await self.call(
                        "GET", SCENES, {"space_id": home_id, "type": kind, "page_no": page, "page_size": 50}
                    )
                    found |= {item["id"]: item for item in (result or {}).get("list") or []}
                    if not (result or {}).get("has_more"):
                        break
        return list(found.values())

    async def scenes(self) -> list[dict[str, Any]]:
        """Every routine, in full."""
        return [await self.scene(item["id"]) for item in await self.scene_list()]

    async def scene(self, rule_id: str) -> dict[str, Any]:
        """One routine."""
        rule = await self.call("GET", f"{SCENES}/{rule_id}")
        if not isinstance(rule, dict):
            raise CloudError("unknown", "Tuya returned no details for it")
        return rule

    async def create_scene(self, rule: dict[str, Any]) -> str:
        """Create a routine. Returns its ID."""
        return (await self.call("POST", SCENES, None, _scene_body(rule)))["id"]

    async def update_scene(self, rule: dict[str, Any]) -> None:
        """Replace a routine."""
        await self.call("PUT", f"{SCENES}/{rule['id']}", None, _scene_body(rule))

    async def set_scene_enabled(self, rule: dict[str, Any], enabled: bool) -> None:
        """Switch an automation on or off."""
        await self.call("PUT", f"{SCENES}/state", None, {"ids": rule["id"], "is_enable": enabled})

    async def delete_scene(self, home_id: str, rule_id: str) -> None:
        """Delete a routine."""
        await self.call("DELETE", SCENES, {"ids": rule_id, "space_id": home_id})


def _device(raw: dict[str, Any], home_id: str) -> Device:
    return Device(
        id=raw["id"],
        uuid=raw.get("uuid") or raw["id"],
        name=raw.get("name") or "Tuya device",
        product_id=raw.get("product_id") or "",
        home_id=home_id,
        codes=sorted({s["code"] for s in raw.get("status") or [] if "code" in s}),
        sub=bool(raw.get("sub")),
        online=bool(raw.get("online")),
        active_time=raw.get("active_time") or 0,
    )


def _scene_body(rule: dict[str, Any]) -> dict[str, Any]:
    fields = ("space_id", "name", "type", "decision_expr", "conditions", "actions", "effective_time")
    return {key: rule[key] for key in fields if rule.get(key)}


def _hex16(value: Any) -> bytes | None:
    try:
        raw = bytes.fromhex(value)
    except (TypeError, ValueError):
        return None
    return raw if len(raw) == 16 else None
