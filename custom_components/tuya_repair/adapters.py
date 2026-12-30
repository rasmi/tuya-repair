"""Connects to a device, using this computer's own Bluetooth before any Bluetooth proxy."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection
from habluetooth import HaBleakClientWrapper
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

from .ble import SetupError

_LOGGER = logging.getLogger(__name__)


async def async_connect(
    hass: HomeAssistant, address: str, name: str, on_disconnect: Callable[[BleakClient], None]
) -> BleakClient:
    """Try each Bluetooth adapter that can see the device, one at a time."""
    seen = bluetooth.async_scanner_devices_by_address(hass, address, connectable=True)
    seen.sort(key=lambda path: (_is_proxy(path.scanner), -path.advertisement.rssi))
    in_range = ", ".join(f"{path.scanner.name} ({path.advertisement.rssi} dBm)" for path in seen) or "none"
    everything = ", ".join(scanner.name for scanner in bluetooth.async_current_scanners(hass)) or "none"
    if not seen:
        _LOGGER.warning("%s is out of range. All adapters: %s", name, everything)
        raise SetupError("it went out of Bluetooth range")
    for path in seen:
        try:
            client = await establish_connection(
                _client_through(path),
                path.ble_device,
                name,
                disconnected_callback=on_disconnect,
                max_attempts=2,
            )
        except (BleakError, TimeoutError) as err:
            _LOGGER.warning("Could not connect through %s: %s", path.scanner.name, err)
        else:
            _LOGGER.info("Connected to %s through %s", name, path.scanner.name)
            return client
    _LOGGER.warning("%s is in range of: %s. All adapters: %s", name, in_range, everything)
    raise SetupError(f"could not connect over Bluetooth using {' or '.join(p.scanner.name for p in seen)}")


def _is_proxy(scanner: Any) -> bool:
    return isinstance(scanner, bluetooth.BaseHaRemoteScanner)


def _client_through(path: Any) -> type[HaBleakClientWrapper]:
    """Home Assistant's Bluetooth client, limited to one adapter."""

    class Client(HaBleakClientWrapper):
        def _async_get_best_available_backend_and_device(self, manager: Any) -> Any:
            backend = self._async_get_backend_for_ble_device(manager, path.scanner, path.ble_device)
            if backend is None:
                raise BleakError("it has no free connection")
            return backend

    return Client
