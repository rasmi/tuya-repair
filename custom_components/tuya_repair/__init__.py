"""Adds removed Tuya devices back to their account, and repairs their scenes."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from . import const as c
from .manager import RepairManager
from .panel import async_add_panel, async_remove_panel

PLATFORMS = [Platform.BUTTON, Platform.SENSOR]

type RepairConfigEntry = ConfigEntry[RepairManager]


async def async_setup_entry(hass: HomeAssistant, entry: RepairConfigEntry) -> bool:
    """Start watching the account."""
    entry.runtime_data = manager = RepairManager(hass, entry)
    await manager.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await async_add_panel(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RepairConfigEntry) -> bool:
    """Stop watching."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: RepairConfigEntry) -> None:
    """Forget the saved devices, scenes and log, and take the page away."""
    await RepairManager.store(hass, entry).async_remove()
    if not hass.config_entries.async_entries(c.DOMAIN):
        async_remove_panel(hass)


async def async_migrate_entry(hass: HomeAssistant, entry: RepairConfigEntry) -> bool:
    """Keep the WiFi details and choices of earlier versions. They had no sign-in of their own."""
    if entry.version < 3:
        old = {**entry.data, **entry.options}
        data = c.DEFAULTS | {k: old[k] for k in c.DEFAULTS if k in old and k != c.CONF_ACCOUNT}
        hass.config_entries.async_update_entry(
            entry, data=data, options={}, title="Tuya Repair", unique_id=None, version=3
        )
        if "uuid" in old:  # version 1 saved a single device in another form
            await RepairManager.store(hass, entry).async_remove()
    if entry.version < 4:
        # Devices need the account's region, which Tuya only gives when signing in.
        hass.config_entries.async_update_entry(entry, data=entry.data | {c.CONF_ACCOUNT: None}, version=4)
    return True
