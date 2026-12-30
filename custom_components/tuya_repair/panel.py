"""The Tuya Repair page in the sidebar, and the commands it uses."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from . import const as c
from .manager import RepairManager

FILE_URL = f"/{c.DOMAIN}/panel.js"
_READY = f"{c.DOMAIN}_panel"


async def async_add_panel(hass: HomeAssistant) -> None:
    """Show the page. The file and commands only need registering once."""
    if not hass.data.get(_READY):
        hass.data[_READY] = True
        path = str(Path(__file__).parent / "panel.js")
        await hass.http.async_register_static_paths([StaticPathConfig(FILE_URL, path, False)])
        for command in (_subscribe, _act):
            websocket_api.async_register_command(hass, command)
    if c.PANEL_URL not in hass.data.get(frontend.DATA_PANELS, {}):
        await panel_custom.async_register_panel(
            hass,
            frontend_url_path=c.PANEL_URL,
            webcomponent_name="tuya-repair-panel",
            sidebar_title="Tuya Repair",
            sidebar_icon="mdi:wrench-clock",
            module_url=f"{FILE_URL}?v={c.VERSION}",
            require_admin=True,
        )


@callback
def async_remove_panel(hass: HomeAssistant) -> None:
    """Take the page out of the sidebar."""
    frontend.async_remove_panel(hass, c.PANEL_URL)


def _managers(hass: HomeAssistant) -> dict[str, RepairManager]:
    return {e.entry_id: e.runtime_data for e in hass.config_entries.async_loaded_entries(c.DOMAIN)}


@websocket_api.websocket_command({vol.Required("type"): f"{c.DOMAIN}/subscribe"})
@websocket_api.require_admin
@callback
def _subscribe(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """Send the state now, and again whenever it changes."""

    @callback
    def send() -> None:
        accounts = [{"entry_id": i, **m.state()} for i, m in managers.items()]
        connection.send_message(websocket_api.event_message(msg["id"], {"accounts": accounts}))

    managers = _managers(hass)
    stops: list[Callable[[], None]] = [m.listen(send) for m in managers.values()]
    connection.subscriptions[msg["id"]] = lambda: [stop() for stop in stops]
    connection.send_result(msg["id"])
    send()


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{c.DOMAIN}/act",
        vol.Required("entry_id"): str,
        vol.Required("action"): vol.In(
            ["refresh", "readd", "replace", "test", "sign_in", "sign_out", "settings", "clear_log"]
        ),
        vol.Optional("key"): str,
        vol.Optional("old_id"): str,
        vol.Optional("new_id"): str,
        vol.Optional("country_code"): vol.All(str, vol.Match(r"^\s*\+?\d{1,4}\s*$")),
        vol.Optional("username"): str,
        vol.Optional("password"): str,
        vol.Optional("settings"): {
            vol.Optional(c.CONF_SSID): vol.All(str, vol.Length(max=32)),
            vol.Optional(c.CONF_WIFI_PASSWORD): vol.All(str, vol.Length(max=64)),
            vol.Optional(c.CONF_EXCLUDED): [str],
            vol.Optional(c.CONF_REPAIR_SCENES): bool,
            vol.Optional(c.CONF_ALLOW_PLAINTEXT): bool,
        },
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _act(hass: HomeAssistant, connection: Any, msg: dict[str, Any]) -> None:
    """Do what a button on the page says."""
    text = None
    try:
        if (manager := _managers(hass).get(msg["entry_id"])) is None:
            raise HomeAssistantError("Tuya Repair is restarting. Try again in a minute.")
        if msg["action"] == "refresh":
            await manager.async_refresh()
        elif msg["action"] == "readd":
            await manager.async_readd(msg["key"], msg.get("old_id"))
        elif msg["action"] == "replace":
            await manager.async_replace(msg["old_id"], msg["new_id"])
        elif msg["action"] == "sign_in":
            await manager.async_sign_in(msg["country_code"], msg["username"], msg["password"])
        elif msg["action"] == "sign_out":
            await manager.async_sign_out()
        elif msg["action"] == "clear_log":
            await manager.async_clear_log()
        elif msg["action"] == "settings":
            await manager.async_change_settings(msg["settings"])
        else:
            text = await manager.async_test()
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "failed", str(err))
    else:
        connection.send_result(msg["id"], {"text": text})
