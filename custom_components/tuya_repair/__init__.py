"""Puts a Tuya device back on its account when it resets itself."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .manager import ReaddManager

PLATFORMS = [Platform.BUTTON, Platform.SENSOR]

type ReaddConfigEntry = ConfigEntry[ReaddManager]


async def async_setup_entry(hass: HomeAssistant, entry: ReaddConfigEntry) -> bool:
    """Start watching for the device."""
    entry.runtime_data = manager = ReaddManager(hass, entry)
    await manager.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ReaddConfigEntry) -> bool:
    """Stop watching."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ReaddConfigEntry) -> None:
    """Forget the saved routines."""
    await ReaddManager.store(hass, entry).async_remove()
