"""A report the owner can download and share, without passwords or keys."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import RepairConfigEntry
from . import const as c
from .cloud import CloudError

SECRET = {c.CONF_ACCOUNT, c.CONF_SSID, c.CONF_WIFI_PASSWORD, c.CONF_EXCLUDED}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: RepairConfigEntry) -> dict[str, Any]:
    """What is saved, and how Tuya shows every routine right now, broken ones included."""
    manager = entry.runtime_data
    try:
        scenes: Any = await manager.cloud.scenes()
    except CloudError as err:
        scenes = str(err)
    return {
        "settings": async_redact_data(manager.settings, SECRET),
        "status": manager.status,
        "detail": manager.detail,
        "devices": list(manager.devices.values()),
        "waiting": [
            {
                "known": w.known,
                "id_readable": bool(w.uuid),
                "product_id": w.product_id,
                "replaces": w.replaces,
            }
            for w in manager.waiting.values()
        ],
        "saved_scenes": manager.saved["scenes"],
        "refused": manager.refused,
        "log": manager.saved["log"],
        "unfinished_repairs": manager.saved["jobs"],
        "scenes_now": scenes,
    }
