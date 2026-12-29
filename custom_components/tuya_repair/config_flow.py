"""Setup screens."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers import selector as s

from . import const as c
from .cloud import CloudError
from .manager import make_cloud
from .sharing import STYLES

FEEDER = "cwwsq"  # Tuya's category for pet feeders
_PASSWORD = s.TextSelector(s.TextSelectorConfig(type=s.TextSelectorType.PASSWORD))
PROJECT = {
    vol.Required(c.CONF_ACCESS_ID): str,
    vol.Required(c.CONF_ACCESS_SECRET): _PASSWORD,
    vol.Required(c.CONF_REGION, default="us"): s.SelectSelector(
        s.SelectSelectorConfig(options=list(c.REGIONS), translation_key="region")
    ),
}
WIFI = {
    vol.Required(c.CONF_SSID): str,
    vol.Optional(c.CONF_WIFI_PASSWORD, default=""): _PASSWORD,
}
# Asked only when changing settings later. Setup uses these defaults.
DEFAULTS = {c.CONF_AUTO: True, c.CONF_REPAIR_SCENES: True, c.CONF_ALLOW_PLAINTEXT: True}
OPTIONS = {**WIFI, **{vol.Required(key, default=value): bool for key, value in DEFAULTS.items()}}


class ReaddConfigFlow(ConfigFlow, domain=c.DOMAIN):
    """Collects the sign-in, WiFi and device."""

    VERSION = 1

    def __init__(self) -> None:
        """Start with nothing known."""
        self._devices: dict[str, tuple[str, str]] = {}  # Tuya ID: name, Tuya integration entry
        self._tuya_id = ""
        self._data: dict[str, Any] = dict(DEFAULTS)
        self._reason = ""
        self._only_scenes = False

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
        """Ask which device, unless there is only one."""
        likely = []
        for entry in self.hass.config_entries.async_loaded_entries(c.TUYA_DOMAIN):
            for device in entry.runtime_data.manager.device_map.values():
                if getattr(device, "sub", False):  # joins through a hub, not WiFi
                    continue
                self._devices[device.id] = (device.name, entry.entry_id)
                if getattr(device, "category", None) == FEEDER:
                    likely.append(device.id)
        if not self._devices:
            return self.async_abort(reason="no_devices")
        if user_input is None and len(self._devices) > 1:
            choices = [
                s.SelectOptionDict(value=tuya_id, label=name)
                for tuya_id, (name, _) in sorted(self._devices.items(), key=lambda i: i[1][0].casefold())
            ]
            default = likely[0] if len(likely) == 1 else vol.UNDEFINED
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema(
                    {
                        vol.Required(c.CONF_DEVICE, default=default): s.SelectSelector(
                            s.SelectSelectorConfig(options=choices, mode=s.SelectSelectorMode.DROPDOWN)
                        )
                    }
                ),
            )
        self._tuya_id = user_input[c.CONF_DEVICE] if user_input else next(iter(self._devices))
        self._data[c.CONF_TUYA_ENTRY] = self._devices[self._tuya_id][1]
        return await self.async_step_ask_tuya()

    async def async_step_ask_tuya(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Check that Tuya allows it before asking for anything else."""
        refusals = []
        only_scenes = False
        try:
            device = await make_cloud(self.hass, self._data).device(self._tuya_id)
            home = device.get("owner_id")
            self._data |= {
                c.CONF_TUYA_ID: self._tuya_id,
                c.CONF_UUID: device.get("uuid"),
                c.CONF_UID: device["uid"],
                c.CONF_HOME_ID: str(home) if home else None,
                c.CONF_PRODUCT_ID: device["product_id"],
            }
        except CloudError as err:
            refusals.append(f"finding the device: {err}")
        else:
            await self.async_set_unique_id(self._data[c.CONF_UUID] or self._tuya_id)
            self._abort_if_unique_id_configured()
            for style in STYLES if c.CONF_TUYA_ENTRY in self._data else ("",):
                refused = await self._check({**self._data, c.CONF_STYLE: style})
                if not refused or (len(refused) == 1 and "scenes" in refused[0]):
                    self._data[c.CONF_STYLE] = style
                    only_scenes = bool(refused)
                if not refused:
                    return await self.async_step_wifi()
                refusals.append("; ".join(refused))
        self._reason = "\n".join(f"- {r}" for r in dict.fromkeys(refusals))
        self._only_scenes = only_scenes
        return await self.async_step_refused()

    async def async_step_refused(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show why, and what can still be done."""
        return self.async_show_menu(
            step_id="refused",
            menu_options=["ask_tuya", *(["without_scenes"] if self._only_scenes else []), "project"],
            description_placeholders={"reason": self._reason, "device": self._name},
        )

    @property
    def _name(self) -> str:
        return self._devices[self._tuya_id][0]

    async def async_step_without_scenes(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Go on with only the re-add."""
        self._data[c.CONF_REPAIR_SCENES] = False
        return await self.async_step_wifi()

    async def async_step_project(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Use a Tuya cloud project, offered only when the usual sign-in was refused."""
        if user_input is None:
            return await self._form("project", PROJECT, None)
        self._data = {**DEFAULTS, **user_input}
        return await self.async_step_ask_tuya()

    async def async_step_wifi(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The one thing Tuya can't tell us."""
        if user_input is None:
            return self.async_show_form(
                step_id="wifi", data_schema=vol.Schema(WIFI), description_placeholders={"device": self._name}
            )
        return self.async_create_entry(title=self._name, data={**self._data, **user_input})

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
