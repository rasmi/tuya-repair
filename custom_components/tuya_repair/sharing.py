"""The same calls, made with the sign-in that the Tuya integration already has.

That sign-in comes from entering a user code and scanning a QR code. Tuya's
library only uses it to read and control devices and to run scenes. Whether
Tuya also accepts pairing and scene editing from it isn't documented, so setup
asks Tuya before anything depends on it.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import parse_qsl

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .cloud import CloudError, PairingToken, TuyaCloud

try:
    from tuya_sharing.exceptions import ApiRequestException
except ImportError:  # older versions return the refusal instead

    class ApiRequestException(Exception):  # type: ignore[no-redef]
        """Never raised by those versions."""


# Tuya's library puts "m/" after the version in its paths, the documented API does not.
STYLES = ("", "m/")


class SharingCloud(TuyaCloud):
    """Uses the Tuya integration's own signed-in client."""

    def __init__(self, hass: HomeAssistant, entry_id: str, style: str = "") -> None:
        """Create the client."""
        self._hass, self._entry_id, self.style = hass, entry_id, style

    async def _request(self, method: str, path: str, params: Any = None, body: Any = None) -> Any:
        # Looked up each time, because the Tuya integration can reload.
        entry = self._hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            raise CloudError("not_ready", "the Tuya integration is not signed in")
        api = entry.runtime_data.manager.customer_api
        send = getattr(api, method.lower())
        args = (
            (path, body) if method == "PUT" else (path, params, body) if method == "POST" else (path, params)
        )
        try:
            answer = await self._hass.async_add_executor_job(send, *args)
        except ApiRequestException as err:
            raise CloudError(str(err.error_code), str(err.error_message)) from err
        except (OSError, ValueError) as err:
            raise CloudError("network", f"could not reach Tuya: {type(err).__name__}") from err
        if answer is None:
            raise CloudError("http", "Tuya rejected the request outright")
        if not answer.get("success"):
            raise CloudError(str(answer.get("code", "unknown")), str(answer.get("msg", "no reason given")))
        return answer.get("result")

    async def call(self, method: str, path: str, body: Any = None) -> Any:
        """Make one of the documented calls with this sign-in."""
        path, _, query = path.partition("?")
        version, _, rest = path.lstrip("/").partition("/")
        return await self._request(method, f"/{version}/{self.style}{rest}", dict(parse_qsl(query)), body)

    async def _devices(self) -> list[dict[str, Any]]:
        """Every device, from the calls the Tuya integration itself uses."""
        found = []
        for home in await self._request("GET", "/v1.0/m/life/users/homes") or []:
            home_id = str(home["ownerId"])
            listed = await self._request("GET", "/v1.0/m/life/ha/home/devices", {"homeId": home_id})
            found += [{**device, "owner_id": home_id} for device in listed or []]
        return found

    async def device(self, device_id: str) -> dict[str, Any]:
        """Details of a device that is on the account."""
        for device in await self._devices():
            if device["id"] == device_id:
                entry = self._hass.config_entries.async_get_entry(self._entry_id)
                assert entry
                return {**device, "uid": entry.runtime_data.manager.customer_api.token_info.uid}
        raise CloudError("gone", "the device is not on the account")

    async def find_device(self, uid: str, uuid: str) -> str | None:
        """The current ID of a device, from the hardware ID that never changes."""
        return next((d["id"] for d in await self._devices() if d.get("uuid") == uuid), None)

    async def wait_for_device(
        self, token: PairingToken, timeout: float, interval: float = 5, uuid: str | None = None
    ) -> str:
        """Wait until the device is on the account again."""
        started = time.time() - 120  # allows for a clock that is a little off
        deadline = time.monotonic() + timeout
        while True:
            try:
                for device in await self._devices():
                    if device.get("uuid") == uuid and (device.get("active_time") or 0) >= started:
                        return device["id"]
            except CloudError:
                pass  # it may well have joined, so one bad reply is no reason to give up
            if time.monotonic() >= deadline:
                raise CloudError(
                    "timeout", "the device did not come online; check the WiFi name and password"
                )
            await asyncio.sleep(interval)
