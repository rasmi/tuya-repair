"""Installs Tuya Repair. Everything is set up on its page."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult

from . import const as c


class RepairConfigFlow(ConfigFlow, domain=c.DOMAIN):
    """Adds the page without asking anything."""

    VERSION = 4

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Finish at once."""
        return self.async_create_entry(title="Tuya Repair", data=dict(c.DEFAULTS))
