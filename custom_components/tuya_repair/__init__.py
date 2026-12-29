"""Adds removed Tuya devices back to their account, and repairs their scenes."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from . import const as c
from .config_flow import DEFAULTS
from .manager import RepairManager
from .panel import async_add_panel, async_remove_panel

PLATFORMS = [Platform.BUTTON, Platform.SENSOR]

type RepairConfigEntry = ConfigEntry[RepairManager]


async def async_setup_entry(hass: HomeAssistant, entry: RepairConfigEntry) -> bool:
    """Start watching the account."""
    entry.runtime_data = manager = RepairManager(hass, entry)
    await manager.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_reload))
    await async_add_panel(hass)
    return True


async def _reload(hass: HomeAssistant, entry: RepairConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: RepairConfigEntry) -> bool:
    """Stop watching."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: RepairConfigEntry) -> None:
    """Forget the saved devices, scenes and log, and take the page away."""
    await RepairManager.store(hass, entry).async_remove()
    if not hass.config_entries.async_entries(c.DOMAIN):
        async_remove_panel(hass)


async def async_migrate_entry(hass: HomeAssistant, entry: RepairConfigEntry) -> bool:
    """Version 1 watched a single device. Its sign-in and WiFi carry over."""
    if entry.version == 1:
        tuya = entry.data.get(c.CONF_TUYA_ENTRY)
        if tuya is None:  # its sign-in is not one this version uses
            return False
        keep = (c.CONF_TUYA_ENTRY, c.CONF_SSID, c.CONF_WIFI_PASSWORD, *DEFAULTS)
        data = DEFAULTS | {k: v for k, v in entry.data.items() if k in keep}
        hass.config_entries.async_update_entry(
            entry, data=data, title="Tuya Repair", unique_id=entry.data["uid"], version=2
        )
        await RepairManager.store(hass, entry).async_remove()
    return True
