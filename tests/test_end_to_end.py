"""The whole sequence, in a real Home Assistant with its real Tuya integration.

Only the far ends are stand-ins: Tuya's servers, and the radio. The feeder is
Tuya's own device code.
"""

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bleak.exc import BleakError
from pytest_homeassistant_custom_component.common import MockConfigEntry
from tuya_sharing import CustomerDevice

try:
    from tuya_sharing.exceptions import ApiRequestException
except ImportError:  # Home Assistant 2026.2's version returns refusals
    ApiRequestException = None

from custom_components.tuya_repair import ble
from custom_components.tuya_repair import const as c
from custom_components.tuya_repair import manager as m
from custom_components.tuya_repair import protocol as p
from custom_components.tuya_repair import scenes as sc
from custom_components.tuya_repair.diagnostics import async_get_config_entry_diagnostics

from .fw import AUTH, PID, UUID, Firmware, cloud_keys

OLD, NEW, LAMP = "oldfeederid0000000001", "newfeederid0000000002", "lampid00000000000003"
NAMES = {OLD: "Feeder", NEW: "Feeder", LAMP: "Lamp"}
CODES = {OLD: "manual_feed", NEW: "manual_feed", LAMP: "switch_led"}


def scene(rule_id, name, *devices, status="enable", kind="automation"):
    return {
        "id": rule_id, "name": name, "space_id": "77", "type": kind, "decision_expr": "and", "status": status,
        "conditions": [] if kind == "scene" else [
            {"code": 1, "entity_id": "timer", "entity_type": "timer", "expr": {"time": "08:00"}}],
        "actions": [
            {"entity_id": d, "action_executor": "device_issue",
             "executor_property": {"function_code": CODES.get(d, "manual_feed"), "function_value": 2}} for d in devices
        ],
    }


def copy(value):
    return json.loads(json.dumps(value))


class TuyaServers:
    """Tuya's side, reached through the Tuya integration's client."""

    def __init__(self):
        self.token_info = SimpleNamespace(uid="user1")
        self.keys = True  # whether the feeder accepts the encrypted method
        self.m_path = True  # which path style is accepted
        self.refuse = set()  # "paring", "cloud"
        self.blips = 0
        self.fail_scene_writes = 0
        self.break_scenes = "inactive"
        self.devices = {OLD: 0, LAMP: 0}  # ID: when it joined
        self.offline = set()
        self.return_id = NEW
        self.tokens, self.homes_asked = set(), []
        self.puts = []
        self.created = []
        self.scenes = {
            r["id"]: r for r in (scene("s1", "Breakfast", OLD), scene("s2", "Lights", LAMP), scene("s3", "Dinner", OLD, LAMP))
        }

    def uuid(self, device_id):
        return "lampuuid12345678" if device_id == LAMP else UUID

    def remove(self, device_id=OLD):
        """Scenes stay. They name the old device and are inactive or not, or lose its parts."""
        del self.devices[device_id]
        for rule in self.scenes.values():
            if device_id in [i["entity_id"] for i in rule["conditions"] + rule["actions"]]:
                if self.break_scenes != "still on":
                    rule["status"] = "inactive"
                if self.break_scenes == "stripped":
                    for key in ("conditions", "actions"):
                        rule[key] = [i for i in rule[key] if i["entity_id"] != device_id]

    def activate(self, value):
        """The feeder reached WiFi and presented its token."""
        assert value in self.tokens
        self.devices[self.return_id] = time.time()

    def _answer(self, method, path, params, body):
        if path == "/v1.0/m/life/users/homes":
            return [{"ownerId": 77, "name": "Home"}]
        if path == "/v1.0/m/life/ha/home/devices":
            assert params == {"homeId": "77"}
            if self.blips:
                self.blips -= 1
                return 500
            return [
                {"id": i, "uuid": self.uuid(i), "name": NAMES.get(i, "Feeder"), "product_id": "lamp" if i == LAMP else PID,
                 "active_time": t, "online": i not in self.offline, "status": [{"code": CODES.get(i, "manual_feed"), "value": 1}]}
                for i, t in self.devices.items()
            ]
        if ("/m/" in path) != self.m_path or [r for r in self.refuse if r in path]:
            return 1108
        path = path.replace("/m/", "/")
        if path == "/v1.0/device/paring/token":
            assert body["uid"] == "user1"
            self.homes_asked.append(body["home_id"])
            token = f"tok{len(self.homes_asked):05d}"
            self.tokens.add(f"AZ{token}s3cr")
            answer = {"region": "AZ", "token": token, "secret": "s3cr", "expire_time": 300}
            if body["paring_type"] == "BLE":
                key, rnd = cloud_keys(p.compress_uuid(body["extension"]["uuid"]), AUTH if self.keys else "x" * 32)
                answer["extension"] = {"encrypt_key": key.hex(), "random": rnd.hex()}
            return answer
        base = "/v2.0/cloud/scene/rule"
        assert path.startswith(base), path
        if method in ("PUT", "POST") and self.fail_scene_writes:
            self.fail_scene_writes -= 1
            return 500
        if path == base and method == "GET":
            assert params["space_id"] == "77"
            rules = [r for r in self.scenes.values() if r["type"] == params["type"]]
            page = params["page_no"] - 1  # one per page, to exercise paging
            return {"list": [{k: r[k] for k in ("id", "name", "status", "type")} for r in rules[page : page + 1]],
                    "has_more": page + 1 < len(rules)}
        if path == base and method == "DELETE":
            del self.scenes[params["ids"]]
            return True
        if path == f"{base}/state":
            assert self.scenes[body["ids"]]["type"] == "automation"
            self.scenes[body["ids"]]["status"] = "enable" if body["is_enable"] else "disable"
            return True
        if method == "GET":
            return copy(self.scenes[path.rsplit("/", 1)[1]])
        for item in body.get("conditions", []) + body["actions"]:
            assert item["entity_id"] in {*self.devices, "timer"}, item
        if method == "POST":
            rule_id = f"new{len(self.created) + 1}"
            self.created.append(rule_id)
            self.scenes[rule_id] = {"conditions": [], **copy(body), "id": rule_id, "status": "enable"}
            return {"id": rule_id}
        rule_id = path.rsplit("/", 1)[1]
        self.puts.append(rule_id)
        self.scenes[rule_id] = {**self.scenes[rule_id], **copy(body)}
        if body["type"] == "scene":
            self.scenes[rule_id]["status"] = "enable"
        return True

    def _send(self, method, path, params, body):
        result = self._answer(method, path, params or {}, body)
        if type(result) is not int:
            return {"success": True, "result": result}
        if ApiRequestException:
            raise ApiRequestException(error_code=str(result), error_message="nope")
        return {"success": False, "code": result, "msg": "nope"}

    def get(self, path, params=None):
        return self._send("GET", path, params, None)

    def delete(self, path, params=None):
        return self._send("DELETE", path, params, None)

    def post(self, path, params=None, body=None):
        return self._send("POST", path, params, body)

    def put(self, path, body=None):
        return self._send("PUT", path, None, body)

    def feeds(self, device_id):
        """Which enabled scenes use a device, by name."""
        return sorted(r["name"] for r in self.scenes.values() if r["status"] == "enable"
                      and device_id in [a["entity_id"] for a in r["actions"]])


class Radio:
    """Joins the Bluetooth client to Tuya's device code."""

    def __init__(self, servers):
        self.servers, self.fw, self.connections = servers, None, 0

    def adverts(self, *_a, **_k):
        if not self.fw:
            return []
        service, maker = self.fw.advert()
        return [SimpleNamespace(address="AA:BB", service_data=service, manufacturer_data=maker, rssi=-50, time=time.monotonic())]

    async def connect(self, _cls, _device, _name, disconnected_callback, **_k):
        self.connections += 1
        fw, servers, radio = self.fw, self.servers, self
        fw.connect()

        class Client:
            services = SimpleNamespace(get_characteristic=lambda u: u.endswith("d0"))

            async def start_notify(self, char, cb):
                assert char == p.CHARACTERISTICS[0][1]
                self.cb = cb

            async def write_gatt_char(self, char, data, response):
                if radio.fw is None:
                    raise BleakError("gone")
                fw.write(data)
                for out in fw.read():
                    self.cb(None, bytearray(out))
                if fw.net_config()[0]:
                    _n, ssid, password, token = fw.net_config()
                    assert (ssid, password) == ("Home", "pass word")
                    servers.activate(token)
                    radio.fw = None
                    disconnected_callback(self)

            async def disconnect(self):
                fw.drop()

        return Client()


def tuya_device(servers, device_id):
    return CustomerDevice(
        id=device_id, name=NAMES.get(device_id, "Feeder"), local_key="k", category="cwwsq", product_id=PID, product_name="Tuya",
        sub=False, uuid=servers.uuid(device_id), asset_id="77", online=device_id not in servers.offline, icon="", ip="",
        time_zone="+00:00", active_time=0, create_time=0, update_time=0, set_up=False, support_local=False, local_strategy={},
        status={}, function={}, status_range={},
    )


@pytest.fixture
async def world(hass, hass_ws_client):
    servers = TuyaServers()
    radio = Radio(servers)

    def make_manager(*_a, **_k):
        manager = MagicMock()
        manager.device_map = {i: tuya_device(servers, i) for i in servers.devices}
        manager.query_scenes.return_value = []
        manager.mq = MagicMock()
        manager.customer_api = servers
        return manager

    tuya = MockConfigEntry(
        domain="tuya", title="Tuya",
        data={"user_code": "u", "terminal_id": "t", "endpoint": "https://e", "token_info": {}},
    )
    tuya.add_to_hass(hass)
    for name in ("bluetooth", "bluetooth_adapters", "frontend", "panel_custom"):
        hass.config.components.add(name)
    import homeassistant.components.tuya as ha_tuya

    where = "homeassistant.components.tuya.coordinator.Manager" if hasattr(ha_tuya, "coordinator") else "homeassistant.components.tuya.Manager"
    with (
        patch(where, side_effect=make_manager),
        patch.object(m.bluetooth, "async_register_callback", return_value=lambda: None),
        patch.object(m.bluetooth, "async_discovered_service_info", radio.adverts),
        patch.object(m.bluetooth, "async_ble_device_from_address", return_value=object()),
        patch.object(m, "establish_connection", radio.connect),
        patch.object(ble, "REPLY_TIMEOUT", 0.2),
        patch.object(ble, "HOLD_TIME", 0.2),
        patch.object(m, "SETTLE", 0),
        patch.object(m, "RETRY_AFTER", (0,)),
        patch.object(sc, "VERIFY_DELAY", 0),
        patch.object(m, "JOIN_TIMEOUT", 0.3),
    ):
        assert await hass.config_entries.async_setup(tuya.entry_id)
        await hass.async_block_till_done()
        w = SimpleNamespace(hass=hass, servers=servers, radio=radio, tuya=tuya, ws=hass_ws_client)
        yield w
        for entry in hass.config_entries.async_entries(c.DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)


async def add_entry(w, **options):
    flows = w.hass.config_entries.flow
    result = await flows.async_init(c.DOMAIN, context={"source": "user"})
    if result.get("step_id") == "wifi":
        result = await flows.async_configure(result["flow_id"], {"ssid": "Home", "wifi_password": "pass word"})
        if options:
            w.hass.config_entries.async_update_entry(result["result"], options=options)
    await w.hass.async_block_till_done(wait_background_tasks=True)
    return result


def manager_of(w):
    return w.hass.config_entries.async_entries(c.DOMAIN)[0].runtime_data


def sync(w):
    """Tuya tells the Tuya integration at once when devices come and go."""
    w.tuya.runtime_data.manager.device_map = {i: tuya_device(w.servers, i) for i in w.servers.devices}


async def tick(w, times=1):
    for _ in range(times):
        sync(w)
        # Only the 30-second check, so nothing here depends on the 6-hourly one.
        if w.hass.config_entries.async_entries(c.DOMAIN):
            await manager_of(w)._check(None)
        await w.hass.async_block_till_done(wait_background_tasks=True)


async def remove(w):
    w.servers.remove()
    await tick(w)


async def reset_and_wait(w):
    w.radio.fw = Firmware()
    await tick(w, 3)


def log(w):
    return [e["text"] for e in manager_of(w).saved["log"]]


def notes(hass):
    return [n["message"] for n in hass.data.get("persistent_notification", {}).values()]


@pytest.mark.parametrize("new_id", [NEW, OLD])
@pytest.mark.parametrize("keys", [True, False], ids=["encrypted", "plaintext"])
@pytest.mark.parametrize("broken", ["inactive", "still on", "stripped"])
async def test_removed_device_comes_back_by_itself(world, broken, keys, new_id):
    w = world
    w.servers.return_id, w.servers.keys, w.servers.break_scenes = new_id, keys, broken
    before = copy(w.servers.scenes)
    assert (await add_entry(w))["type"] == "create_entry"
    await remove(w)
    state = manager_of(w).state()
    assert [(d["name"], d["state"]) for d in state["devices"]] == [("Feeder", "removed"), ("Lamp", "online")]
    await reset_and_wait(w)

    assert w.radio.connections == (1 if keys else 2)
    # Every scene is as it was, apart from the device's ID.
    assert json.loads(json.dumps(w.servers.scenes).replace(new_id, OLD)) == before
    expected = ["Feeder was added back to Tuya.", "Feeder was removed from Tuya."]
    if (broken, new_id) != ("still on", OLD):
        expected = ["Routine “Breakfast” was repaired with Feeder.", "Routine “Dinner” was repaired with Feeder.", *expected]
    assert sorted(log(w)) == sorted(expected)
    assert {d["state"] for d in manager_of(w).state()["devices"]} == {"online"}
    assert w.hass.states.get("sensor.tuya_repair_status").state == "watching"


async def test_can_happen_twice(world):
    w = world
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    third = "thirdfeederid00000004"
    w.servers.remove(NEW)
    w.servers.return_id = third
    await tick(w)
    await reset_and_wait(w)
    assert w.servers.feeds(third) == ["Breakfast", "Dinner"]


@pytest.mark.parametrize("break_scenes", ["inactive", "still on"])
async def test_device_removed_before_setup(world, break_scenes):
    """Only scenes still name it. The owner confirms once, and the rest follows."""
    w = world
    w.servers.break_scenes = break_scenes
    w.servers.remove()
    sync(w)
    await add_entry(w)
    state = manager_of(w).state()
    assert ("removed", None) in [(d["state"], d["key"]) for d in state["devices"]]
    assert [r["name"] for r in state["routines"] if any(d["state"] == "removed" for d in r["devices"])] == ["Breakfast", "Dinner"]

    await reset_and_wait(w)
    assert w.radio.connections == 0  # never given the WiFi password unasked
    assert any("Is it yours?" in n for n in notes(w.hass))
    nearby = manager_of(w).state()["nearby"]
    assert nearby == [{"key": UUID, "signal": -50}]
    await act(w, "readd", key=nearby[0]["key"])
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]
    assert manager_of(w).state()["nearby"] == []


async def act(w, action, **data):
    entry = w.hass.config_entries.async_entries(c.DOMAIN)[0]
    client = await w.ws(w.hass)
    await client.send_json_auto_id({"type": "tuya_repair/act", "entry_id": entry.entry_id, "action": action, **data})
    result = await client.receive_json()
    await w.hass.async_block_till_done(wait_background_tasks=True)
    return result


async def test_scenes_of_a_device_replaced_before_setup(world):
    """It was added again under a new ID earlier, and the scenes still name the old one."""
    w = world
    w.servers.remove()
    w.servers.devices[NEW] = 0
    sync(w)
    await add_entry(w)
    routine = manager_of(w).state()["routines"][0]
    assert routine["name"] == "Breakfast"
    assert routine["devices"] == [{"id": OLD, "name": "Unknown device", "state": "removed", "fits": [{"id": NEW, "name": "Feeder"}]}]
    assert (await act(w, "replace", old_id=OLD, new_id=NEW))["success"]
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_page_gets_updates_and_reasons(world):
    w = world
    await add_entry(w)
    client = await w.ws(w.hass)
    await client.send_json_auto_id({"type": "tuya_repair/subscribe"})
    assert (await client.receive_json())["success"]
    account = (await client.receive_json())["event"]["accounts"][0]
    assert [r["name"] for r in account["routines"]] == ["Breakfast", "Dinner", "Lights"] and "pass word" not in json.dumps(account)
    w.servers.offline.add(LAMP)
    sync(w)
    assert (await act(w, "refresh"))["success"]
    account = (await client.receive_json())["event"]["accounts"][0]
    assert [d["state"] for d in account["devices"]] == ["offline", "online"]
    result = await act(w, "readd", key=UUID)
    assert "not in pairing mode" in result["error"]["message"]


async def test_page_is_for_admins(world, hass_read_only_access_token):
    w = world
    await add_entry(w)
    client = await w.ws(w.hass, hass_read_only_access_token)
    await client.send_json_auto_id({"type": "tuya_repair/subscribe"})
    assert (await client.receive_json())["error"]["code"] == "unauthorized"


async def test_other_kinds_of_routine(world):
    w = world
    rules = w.servers.scenes
    rules["s1"]["status"] = "disable"
    rules["tap"] = scene("tap", "Snack", OLD, kind="scene")
    rules["low"] = scene("low", "Food low", LAMP)
    rules["low"]["conditions"] = [{"code": 1, "entity_id": OLD, "entity_type": "device_report", "expr": {"status_code": "x"}}]
    before = copy(rules)
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert json.loads(json.dumps(rules).replace(NEW, OLD)) == before


@pytest.mark.parametrize("stripped", [False, True])
async def test_edited_and_deleted_routines(world, stripped):
    w = world
    await add_entry(w)
    if stripped:
        w.servers.break_scenes = "stripped"
    await remove(w)
    w.servers.scenes["s3"]["conditions"][0]["expr"]["time"] = "09:30"
    del w.servers.scenes["s1"]
    await reset_and_wait(w)
    assert w.servers.scenes["s3"]["conditions"][0]["expr"]["time"] == "09:30"
    assert w.servers.feeds(NEW) == ([] if stripped else ["Dinner"]) and "s1" not in w.servers.scenes
    assert "Routine “Breakfast” no longer exists." in log(w)
    assert ("Routine “Dinner” was edited and no longer uses the device, so it was not changed." in log(w)) == stripped


async def test_unfinished_routines_are_tried_again(world):
    w = world
    await add_entry(w)
    await remove(w)
    w.servers.fail_scene_writes = 2
    await reset_and_wait(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]
    assert any("could not be repaired yet" in t for t in log(w)) and not manager_of(w).saved["jobs"]


@pytest.mark.parametrize("new_id", [NEW, OLD])
@pytest.mark.parametrize("broken", ["inactive", "stripped"])
async def test_routines_are_repaired_after_a_phone_re_add(world, broken, new_id):
    w = world
    w.servers.break_scenes = broken
    await add_entry(w)
    await remove(w)
    w.servers.devices[new_id] = 0
    await tick(w, 2)
    assert w.radio.connections == 0
    assert w.servers.feeds(new_id) == ["Breakfast", "Dinner"]
    assert "Feeder was added back to Tuya outside Tuya Repair." in log(w)


async def test_restart_in_the_middle_of_a_repair(world):
    w = world
    await add_entry(w)
    await remove(w)
    w.servers.fail_scene_writes = 100
    await reset_and_wait(w)
    w.servers.fail_scene_writes = 0
    entry = w.hass.config_entries.async_entries(c.DOMAIN)[0]
    await w.hass.config_entries.async_reload(entry.entry_id)
    await tick(w, 2)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_routine_test_leaves_nothing_behind(world):
    w = world
    before = copy(w.servers.scenes)
    await add_entry(w)
    result = await act(w, "test")
    assert result["result"]["text"] == "Test passed: routines can be repaired."
    assert w.servers.scenes == before and w.servers.created == ["new1"]


async def test_excluded_device_is_left_alone_until_asked(world):
    w = world
    await add_entry(w)
    entry = w.hass.config_entries.async_entries(c.DOMAIN)[0]
    flow = await w.hass.config_entries.options.async_init(entry.entry_id)
    shown = flow["data_schema"]({"ssid": "Home"})
    assert sorted(shown["devices"]) == sorted([UUID, w.servers.uuid(LAMP)])
    await w.hass.config_entries.options.async_configure(
        flow["flow_id"],
        {"devices": [w.servers.uuid(LAMP)], "ssid": "Home", "wifi_password": "pass word", "repair_scenes": True, "allow_plaintext": True},
    )
    await w.hass.async_block_till_done(wait_background_tasks=True)
    await remove(w)
    await reset_and_wait(w)
    assert w.radio.connections == 0
    assert (await act(w, "readd", key=UUID))["success"]
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_unknown_device_is_ignored_unless_confirmed(world):
    w = world
    await add_entry(w)
    w.radio.fw = Firmware(uuid="uuid0123456789abZZZZ")
    await tick(w, 3)
    assert w.radio.connections == 0 and log(w) == []


async def test_device_that_never_joins_is_reported_and_not_hammered(world):
    w = world
    await add_entry(w)
    await remove(w)
    with patch.object(w.servers, "activate"), patch.object(m, "RETRY_AFTER", (300,)):
        await reset_and_wait(w)
    assert any("could not be added back" in n and "did not come online" in n for n in notes(w.hass))
    assert w.hass.states.get("sensor.tuya_repair_status").state == "failed"
    assert w.radio.connections == 1


async def test_one_bad_reply_while_joining_is_survived(world):
    w = world
    await add_entry(w)
    await remove(w)
    activate = w.servers.activate

    def activate_then_blip(value):
        activate(value)
        w.servers.blips = 1

    with patch.object(w.servers, "activate", activate_then_blip), patch.object(m, "JOIN_TIMEOUT", 10):
        await reset_and_wait(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_no_plaintext_when_turned_off(world):
    w = world
    w.servers.keys = False
    await add_entry(w, allow_plaintext=False)
    await remove(w)
    await reset_and_wait(w)
    assert w.radio.fw.net_config()[0] == 0
    assert any("could not be added back" in n for n in notes(w.hass))


@pytest.mark.parametrize("m_path", [True, False])
async def test_either_path_style_works(world, m_path):
    w = world
    w.servers.m_path = m_path
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


@pytest.mark.parametrize("refuse", [{"paring"}, {"cloud"}, {"paring", "cloud"}])
async def test_refusal_is_shown_and_devices_still_listed(world, refuse):
    w = world
    w.servers.refuse = refuse
    flows = w.hass.config_entries.flow
    result = await flows.async_init(c.DOMAIN, context={"source": "user"})
    assert result["step_id"] == "refused"
    reason = result["description_placeholders"]["reason"]
    assert ("Adding devices: nope (code 1108)" in reason) == ("paring" in refuse)
    assert ("Reading routines: nope (code 1108)" in reason) == ("cloud" in refuse)
    result = await flows.async_configure(result["flow_id"], {})
    if "paring" not in refuse:
        result = await flows.async_configure(result["flow_id"], {"ssid": "Home", "wifi_password": "pass word"})
    assert result["type"] == "create_entry"
    await w.hass.async_block_till_done(wait_background_tasks=True)
    state = manager_of(w).state()
    assert len(state["devices"]) == 2 and len(state["refused"]) == len(refuse)


async def test_report_has_scenes_but_no_secrets(world):
    w = world
    await add_entry(w)
    await remove(w)
    entry = w.hass.config_entries.async_entries(c.DOMAIN)[0]
    text = json.dumps(await async_get_config_entry_diagnostics(w.hass, entry))
    assert '"inactive"' in text
    assert not [x for x in ("pass word", '"Home"', UUID, "user1") if x in text]


async def test_single_device_setup_is_migrated(world):
    w = world
    old = MockConfigEntry(domain=c.DOMAIN, version=1, unique_id=UUID, data={
        "tuya_entry": w.tuya.entry_id, "style": "m/", "uid": "user1", "tuya_id": OLD, "uuid": UUID, "ssid": "Home",
        "wifi_password": "pass word", "auto": True, "repair_scenes": True, "allow_plaintext": False})
    old.add_to_hass(w.hass)
    assert await w.hass.config_entries.async_setup(old.entry_id)
    await w.hass.async_block_till_done(wait_background_tasks=True)
    assert old.version == 2 and old.data == {
        "tuya_entry": w.tuya.entry_id, "ssid": "Home", "wifi_password": "pass word", "repair_scenes": True, "allow_plaintext": False}
    assert len(manager_of(w).devices) == 2
