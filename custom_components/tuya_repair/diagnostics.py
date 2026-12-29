"""A report the owner can download and share, without passwords or keys."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import ReaddConfigEntry
from . import const as c
from .cloud import CloudError

SECRET = {c.CONF_ACCESS_ID, c.CONF_ACCESS_SECRET, c.CONF_SSID, c.CONF_WIFI_PASSWORD, c.CONF_UID, c.CONF_UUID}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ReaddConfigEntry) -> dict[str, Any]:
    """What is saved, and how Tuya shows every routine right now, broken ones included."""
    manager = entry.runtime_data
    scenes: Any = None
    if home := entry.data.get(c.CONF_HOME_ID):
        try:
            scenes = await manager.cloud.scenes(home)
        except CloudError as err:
            scenes = str(err)
    return {
        "settings": async_redact_data(dict(entry.data), SECRET),
        "status": manager.status,
        "detail": manager.detail,
        "saved": manager.saved,
        "scenes_now": scenes,
    }
