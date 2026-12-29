"""Setup screens."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import selector as s

from . import const as c
from .cloud import CloudError
from .manager import make_cloud
from .sharing import STYLES

_PASSWORD = s.TextSelector(s.TextSelectorConfig(type=s.TextSelectorType.PASSWORD))
PROJECT = {
    vol.Required(c.CONF_ACCESS_ID): str,
    vol.Required(c.CONF_ACCESS_SECRET): _PASSWORD,
    vol.Required(c.CONF_REGION, default="us"): s.SelectSelector(
        s.SelectSelectorConfig(options=list(c.REGIONS), translation_key="region")
    ),
}
OPTIONS = {
    vol.Required(c.CONF_SSID): str,
    vol.Optional(c.CONF_WIFI_PASSWORD, default=""): _PASSWORD,
    vol.Required(c.CONF_AUTO, default=True): bool,
    vol.Required(c.CONF_REPAIR_SCENES, default=True): bool,
    vol.Required(c.CONF_ALLOW_PLAINTEXT, default=True): bool,
}
DEVICE = {
    vol.Required(c.CONF_DEVICE): s.DeviceSelector(s.DeviceSelectorConfig(integration=c.TUYA_DOMAIN)),
}


class ReaddConfigFlow(ConfigFlow, domain=c.DOMAIN):
    """Collects the sign-in, WiFi and device."""

    VERSION = 1

    async def _learn(self, data: dict[str, Any], tuya_id: str) -> dict[str, Any]:
        """Check everything a re-add needs from Tuya, while the device still works."""
        device = await make_cloud(self.hass, data).device(tuya_id)
        home = device.get("owner_id")
        learned = {
            c.CONF_TUYA_ID: tuya_id,
            c.CONF_UUID: device.get("uuid"),
            c.CONF_UID: device["uid"],
            c.CONF_HOME_ID: str(home) if home else None,
            c.CONF_PRODUCT_ID: device["product_id"],
        }
        refusals = []
        for style in STYLES if c.CONF_TUYA_ENTRY in data else ("",):
            learned[c.CONF_STYLE] = style
            refused = await self._check({**data, **learned})
            if not refused:
                return learned
            refusals.append(", ".join(refused))
        raise CloudError("refused", " / ".join(refusals))

    async def _check(self, data: dict[str, Any]) -> list[str]:
        """What Tuya refuses to do with this sign-in."""
        cloud = make_cloud(self.hass, data)
        refused = []
        try:
            # Unused, and it expires by itself. This proves Tuya will issue one.
            await cloud.pairing_token(
                data[c.CONF_UID], data[c.CONF_HOME_ID], self.hass.config.time_zone, data[c.CONF_UUID]
            )
        except CloudError as err:
            refused.append(f"adding devices: {err}")
        if data[c.CONF_REPAIR_SCENES] and data[c.CONF_HOME_ID]:
            try:
                await cloud.scenes(data[c.CONF_HOME_ID])
            except CloudError as err:
                refused.append(f"reading scenes: {err}")
        return refused

    async def _form(
        self, step: str, fields: dict[Any, Any], values: dict[str, Any] | None, error: str | None = None
    ) -> ConfigFlowResult:
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), values or {}),
            errors={"base": "tuya"} if error else {},
            description_placeholders={"reason": error or ""},
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose how to sign in."""
        return self.async_show_menu(step_id="user", menu_options=["existing", "project"])

    async def async_step_existing(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Use the Tuya integration's sign-in."""
        return await self._set_up("existing", {**DEVICE, **OPTIONS}, user_input)

    async def async_step_project(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Use a Tuya cloud project."""
        return await self._set_up("project", {**DEVICE, **PROJECT, **OPTIONS}, user_input)

    async def _set_up(
        self, step: str, fields: dict[Any, Any], user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        if user_input is None:
            return await self._form(step, fields, None)
        device = dr.async_get(self.hass).async_get(user_input[c.CONF_DEVICE])
        ids = [i[1] for i in device.identifiers if i[0] == c.TUYA_DOMAIN] if device else []
        if not device or not ids:
            return await self._form(step, fields, user_input, "that device is not from the Tuya integration")
        data = {k: v for k, v in user_input.items() if k != c.CONF_DEVICE}
        if step == "existing":
            data[c.CONF_TUYA_ENTRY] = next(
                e.entry_id
                for e in self.hass.config_entries.async_entries(c.TUYA_DOMAIN)
                if e.entry_id in device.config_entries
            )
        try:
            data |= await self._learn(data, ids[0])
        except CloudError as err:
            return await self._form(step, fields, user_input, str(err))
        await self.async_set_unique_id(data[c.CONF_UUID] or ids[0])
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=device.name_by_user or device.name or "Tuya device", data=data)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change WiFi, account or options later."""
        entry = self._get_reconfigure_entry()
        fields = OPTIONS if c.CONF_TUYA_ENTRY in entry.data else {**PROJECT, **OPTIONS}
        if user_input is None:
            return await self._form("reconfigure", fields, dict(entry.data))
        data = {**entry.data, **user_input}
        if refused := await self._check(data):
            return await self._form("reconfigure", fields, user_input, ", ".join(refused))
        return self.async_update_reload_and_abort(entry, data=data)
