"""Setup and settings screens."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector as s

from . import const as c
from .cloud import CloudError, TuyaCloud

_PASSWORD = s.TextSelector(s.TextSelectorConfig(type=s.TextSelectorType.PASSWORD))
WIFI = {
    vol.Required(c.CONF_SSID): str,
    vol.Optional(c.CONF_WIFI_PASSWORD, default=""): _PASSWORD,
}
DEFAULTS = {c.CONF_REPAIR_SCENES: True, c.CONF_ALLOW_PLAINTEXT: True}


async def async_check(hass: HomeAssistant, cloud: TuyaCloud) -> dict[str, str]:
    """What Tuya refuses to do with this sign-in. Changes nothing."""
    refused = {}
    try:
        devices = await cloud.devices()
        homes = await cloud.homes()
    except CloudError as err:
        return {"devices": f"Listing devices: {err}"}
    try:
        # Unused, and it expires by itself. This proves Tuya will issue one.
        uuid = devices[0].uuid if devices else None
        await cloud.pairing_token(homes[0] if homes else None, hass.config.time_zone, uuid)
    except CloudError as err:
        refused["token"] = f"Adding devices: {err}"
    try:
        await cloud.scene_list()
    except CloudError as err:
        refused["scenes"] = f"Reading routines: {err}"
    return refused


class RepairConfigFlow(ConfigFlow, domain=c.DOMAIN):
    """Checks what Tuya allows, then asks for the WiFi."""

    VERSION = 2

    def __init__(self) -> None:
        """Start with nothing known."""
        self._data: dict[str, Any] = dict(DEFAULTS)
        self._refused: dict[str, str] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """The settings screen."""
        return RepairOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Use the sign-in that the Tuya integration already has."""
        used = {e.data.get(c.CONF_TUYA_ENTRY) for e in self._async_current_entries()}
        entries = self.hass.config_entries.async_loaded_entries(c.TUYA_DOMAIN)
        if not entries:
            return self.async_abort(reason="no_tuya")
        tuya = next((e for e in entries if e.entry_id not in used), entries[0])
        await self.async_set_unique_id(tuya.runtime_data.manager.customer_api.token_info.uid)
        self._abort_if_unique_id_configured()
        self._data[c.CONF_TUYA_ENTRY] = tuya.entry_id
        self._refused = await async_check(self.hass, TuyaCloud(self.hass, tuya.entry_id))
        return await (self.async_step_refused() if self._refused else self.async_step_wifi())

    async def async_step_refused(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Say what won't work, before anything is typed in."""
        if user_input is None:
            return self.async_show_form(
                step_id="refused",
                data_schema=vol.Schema({}),
                description_placeholders={"reason": "\n".join(f"- {r}" for r in self._refused.values())},
            )
        if "token" not in self._refused:
            return await self.async_step_wifi()
        return self.async_create_entry(title="Tuya Repair", data={**self._data, c.CONF_SSID: ""})

    async def async_step_wifi(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The one thing Tuya can't tell us."""
        if user_input is None:
            return self.async_show_form(step_id="wifi", data_schema=vol.Schema(WIFI))
        return self.async_create_entry(title="Tuya Repair", data={**self._data, **user_input})


class RepairOptionsFlow(OptionsFlow):
    """Every device is included unless it is unchecked here."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show and save the settings."""
        settings = {**self.config_entry.data, **self.config_entry.options}
        excluded = settings.get(c.CONF_EXCLUDED, [])
        manager = getattr(self.config_entry, "runtime_data", None)
        known = {} if manager is None else {u: d for u, d in manager.devices.items() if not d["sub"]}
        if user_input is not None:
            checked = user_input.pop(c.CONF_DEVICES, [])
            hidden = [uuid for uuid in excluded if uuid not in known]
            user_input[c.CONF_EXCLUDED] = [*hidden, *(uuid for uuid in known if uuid not in checked)]
            return self.async_create_entry(data=user_input)
        options = [
            s.SelectOptionDict(value=uuid, label=d["name"] + (" (removed)" if d["removed"] else ""))
            for uuid, d in sorted(known.items(), key=lambda i: i[1]["name"].casefold())
        ]
        schema: dict[Any, Any] = {}
        if options:
            schema[vol.Optional(c.CONF_DEVICES, default=[u for u in known if u not in excluded])] = (
                s.SelectSelector(
                    s.SelectSelectorConfig(options=options, multiple=True, mode=s.SelectSelectorMode.LIST)
                )
            )
        schema |= WIFI | {vol.Required(key, default=True): bool for key in DEFAULTS}
        return self.async_show_form(
            step_id="init", data_schema=self.add_suggested_values_to_schema(vol.Schema(schema), settings)
        )
