"""The whole sequence, in a real Home Assistant with its real Tuya integration.

Only the far ends are stand-ins: Tuya's servers, and the radio. The feeder is
Tuya's own device code.
"""

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from aiohttp import web
from bleak.exc import BleakError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from tuya_sharing import CustomerDevice

try:
    from tuya_sharing.exceptions import ApiRequestException
except ImportError:  # Home Assistant 2026.2's version returns refusals
    ApiRequestException = None

from custom_components.tuya_repair.diagnostics import async_get_config_entry_diagnostics
from custom_components.tuya_repair import ble, const as c, manager as m, protocol as p, scenes as sc
from homeassistant.helpers import device_registry as dr, issue_registry as ir

from .fw import AUTH, PID, UUID, Firmware, cloud_keys

OLD, NEW = "oldfeederid0000000001", "newfeederid0000000002"
ACCESS, SECRET = "access", "sssh"


def find_device(hass, tuya_id):
    for entry in hass.config_entries.async_entries("tuya"):
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
            if ("tuya", tuya_id) in device.identifiers:
                return device


def scene(rule_id, name, *entities, status="enable"):
    return {
        "id": rule_id, "name": name, "space_id": "77", "type": "automation", "decision_expr": "and", "status": status,
        "conditions": [{"code": 1, "entity_id": "timer", "entity_type": "timer", "expr": {"time": "08:00"}}],
        "actions": [
            {"entity_id": e, "action_executor": "device_issue", "executor_property": {"function_code": "manual_feed", "function_value": 2}}
            for e in entities
        ],
    }


class TuyaServers:
    """Tuya's developer API, including signature checks."""

    def __init__(self):
        self.keys = True
        self.expired = False
        self.blips = 0
        self.devices = {OLD}
        self.return_id = NEW
        self.tokens = {}
        self.minted = []
        self.puts = []
        self.scenes = {r["id"]: r for r in (scene("s1", "Breakfast", OLD), scene("s2", "Lights", "lamp"), scene("s3", "Dinner", OLD, "lamp"))}
        self.created = []
        self.strips_parts = False
        self.joined = {}
        self.sharing_calls = []
        self.sharing_allows = {}  # kind: whether its path needs m/
        self.fail_scene_writes = 0

    def remove_feeder(self, device_id=OLD):
        """Routines stay, inactive. Its parts stay too, or go as Tuya's help pages say."""
        self.devices.discard(device_id)
        for rule in self.scenes.values():
            if device_id in [i["entity_id"] for i in rule["conditions"] + rule["actions"]]:
                rule["status"] = "inactive"
                if self.strips_parts:
                    for key in ("conditions", "actions"):
                        rule[key] = [i for i in rule[key] if i["entity_id"] != device_id]

    def activate(self, value):
        """The feeder reached WiFi and presented its token."""
        assert value in self.tokens
        self.tokens[value] = True
        self.devices.add(self.return_id)
        self.joined[self.return_id] = time.time()

    async def handle(self, request):
        raw = await request.read()
        h = request.headers
        text = f"{ACCESS}{h.get('access_token', '')}{h['t']}{request.method}\n{hashlib.sha256(raw).hexdigest()}\n\n{request.path_qs}"
        good = hmac.new(SECRET.encode(), text.encode(), hashlib.sha256).hexdigest().upper()
        if h["client_id"] != ACCESS or h["sign"] != good:
            return web.json_response({"success": False, "code": 1004, "msg": "sign invalid"})
        result = self.route(request.method, request.path, request.query, json.loads(raw) if raw else None)
        if type(result) is int:
            return web.json_response({"success": False, "code": result, "msg": "nope"})
        return web.json_response({"success": True, "result": result})

    def route(self, method, path, query, body):
        if path == "/v1.0/token":
            return {"access_token": "AT", "expire_time": 7200}
        if self.expired:
            return 28841002
        if path.startswith("/v1.0/devices/"):
            if path.rsplit("/", 1)[1] not in self.devices:
                return 1106  # Tuya's answer for a device that is no longer yours
            return {"uuid": UUID, "uid": "user1", "owner_id": 77, "product_id": PID, "name": "Feeder"}
        if path == "/v1.0/device/paring/token":
            assert body["uid"] == "user1" and body["home_id"] == "77"
            self.minted.append(body["paring_type"])
            token = f"tok{len(self.minted):05d}"
            self.tokens[f"AZ{token}s3cr"] = False
            answer = {"region": "AZ", "token": token, "secret": "s3cr", "expire_time": 300}
            if body["paring_type"] == "BLE":
                assert body["extension"] == {"uuid": UUID}
                key, rnd = cloud_keys(p.compress_uuid(UUID), AUTH if self.keys else "x" * 32)
                answer["extension"] = {"encrypt_key": key.hex(), "random": rnd.hex()}
            return answer
        if path.startswith("/v1.0/device/paring/tokens/"):
            if self.blips:
                self.blips -= 1
                return 500
            joined = self.tokens[f"AZ{path.rsplit('/', 1)[1]}s3cr"]
            return {"success": [{"device_id": self.return_id}] if joined else [], "failed": []}
        if path == "/v1.0/users/user1/devices":
            return [{"id": i, "uuid": UUID} for i in self.devices] + [{"id": "lamp", "uuid": "other"}]
        base = "/v2.0/cloud/scene/rule"
        if method in ("PUT", "POST") and self.fail_scene_writes:
            self.fail_scene_writes -= 1
            return 500
        if path == base and method == "POST":
            self.check(body)
            rule_id = f"new{len(self.created) + 1}"
            self.created.append(rule_id)
            self.scenes[rule_id] = {"conditions": [], **body, "id": rule_id, "status": "enable"}
            return {"id": rule_id}
        if path == base and method == "DELETE":
            del self.scenes[query["ids"]]
            return True
        if path == base:
            assert query["space_id"] == "77"
            rules = [r for r in self.scenes.values() if r["type"] == query["type"]]
            page = int(query["page_no"]) - 1  # one per page, to exercise paging
            return {"list": [{k: r[k] for k in ("id", "name", "status", "type")} for r in rules[page : page + 1]],
                    "has_more": page + 1 < len(rules)}
        if path == f"{base}/state":
            assert self.scenes[body["ids"]]["type"] == "automation"
            self.scenes[body["ids"]]["status"] = "enable" if body["is_enable"] else "disable"
            return True
        if path.startswith(f"{base}/"):
            rule = path.rsplit("/", 1)[1]
            if method == "PUT":
                self.check(body)
                self.puts.append(rule)
                self.scenes[rule] = {**self.scenes[rule], **body}
                if body["type"] == "scene":
                    self.scenes[rule]["status"] = "enable"
                return True
            return json.loads(json.dumps(self.scenes[rule]))
        raise AssertionError(path)

    def check(self, body):
        """Tuya can only accept devices and scenes that exist."""
        known = self.devices | set(self.scenes) | {"lamp", "timer"}
        assert body["space_id"] == "77" and body["actions"]
        for item in body.get("conditions", []) + body["actions"]:
            assert item["entity_id"] in known, item

    def feeds(self, device_id):
        """Which enabled routines feed, by name."""
        return sorted(r["name"] for r in self.scenes.values() if r["status"] == "enable"
                      and device_id in [a["entity_id"] for a in r["actions"]])


class SignIn:
    """The Tuya integration's client. Its own calls work, others only as allowed."""

    def __init__(self, servers):
        self.servers, self.token_info = servers, SimpleNamespace(uid="user1")

    def _send(self, method, path, params, body):
        s = self.servers
        s.sharing_calls.append(path)
        if path == "/v1.0/m/life/users/homes":
            return {"success": True, "result": [{"ownerId": 77, "name": "Home"}]}
        if path == "/v1.0/m/life/ha/home/devices":
            assert params == {"homeId": "77"}
            return {"success": True, "result": [
                {"id": i, "uuid": UUID, "product_id": PID, "active_time": s.joined.get(i, 0)} for i in s.devices]}
        kind = "paring" if "paring" in path else "scene"
        if s.sharing_allows.get(kind) != path.startswith(("/v1.0/m/", "/v2.0/m/")):
            return self._refuse("1108", "uri path invalid")
        result = s.route(method, path.replace("/m/", "/", 1), params or {}, body)
        if type(result) is int:
            return self._refuse(str(result), "nope")
        return {"success": True, "result": result}

    def _refuse(self, code, message):
        if ApiRequestException:
            raise ApiRequestException(error_code=code, error_message=message)
        return {"success": False, "code": code, "msg": message}

    def get(self, path, params=None):
        return self._send("GET", path, params, None)

    def delete(self, path, params=None):
        return self._send("DELETE", path, params, None)

    def post(self, path, params=None, body=None):
        return self._send("POST", path, params, body)

    def put(self, path, body=None):
        return self._send("PUT", path, None, body)


class Radio:
    """Joins the Bluetooth client to Tuya's device code."""

    def __init__(self, servers):
        self.servers, self.fw, self.connections = servers, None, 0

    def adverts(self, *_a, **_k):
        if not self.fw:
            return []
        service, maker = self.fw.advert()
        return [SimpleNamespace(address="AA:BB", service_data=service, manufacturer_data=maker, time=time.monotonic())]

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


def feeder(device_id):
    return CustomerDevice(
        id=device_id, name="Feeder", local_key="k", category="cwwsq", product_id=PID, product_name="Pet Feeder",
        sub=False, uuid=UUID, asset_id="77", online=True, icon="", ip="", time_zone="+00:00",
        active_time=0, create_time=0, update_time=0, set_up=False, support_local=False, local_strategy={},
        status={"manual_feed": 1, "slow_feed": False, "feed_report": 2},
        function={
            "manual_feed": SimpleNamespace(code="manual_feed", type="Integer", values='{"unit":"","min":1,"max":12,"scale":0,"step":1}'),
            "slow_feed": SimpleNamespace(code="slow_feed", type="Boolean", values="{}"),
        },
        status_range={
            "manual_feed": SimpleNamespace(code="manual_feed", type="Integer", values='{"unit":"","min":1,"max":12,"scale":0,"step":1}', report_type=None),
            "slow_feed": SimpleNamespace(code="slow_feed", type="Boolean", values="{}", report_type=None),
            "feed_report": SimpleNamespace(code="feed_report", type="Integer", values='{"unit":"","min":0,"max":12,"scale":0,"step":1}', report_type=None),
        },
    )


@pytest.fixture
async def world(hass, socket_enabled, aiohttp_server):
    servers = TuyaServers()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", servers.handle)
    server = await aiohttp_server(app)
    radio = Radio(servers)

    def make_manager(*_a, **_k):
        manager = MagicMock()
        manager.device_map = {i: feeder(i) for i in servers.devices}
        manager.query_scenes.return_value = []
        manager.mq = MagicMock()
        manager.customer_api = SignIn(servers)
        return manager

    tuya = MockConfigEntry(
        domain="tuya", title="Tuya",
        data={"user_code": "u", "terminal_id": "t", "endpoint": "https://e", "token_info": {}},
    )
    tuya.add_to_hass(hass)
    hass.config.components.add("bluetooth")
    hass.config.components.add("bluetooth_adapters")
    import homeassistant.components.tuya as ha_tuya

    where = "homeassistant.components.tuya.coordinator.Manager" if hasattr(ha_tuya, "coordinator") else "homeassistant.components.tuya.Manager"
    with (
        patch(where, side_effect=make_manager),
        patch.dict(c.REGIONS, {"us": str(server.make_url("")).rstrip("/")}),
        patch.object(m.bluetooth, "async_register_callback", return_value=lambda: None),
        patch.object(m.bluetooth, "async_discovered_service_info", radio.adverts),
        patch.object(m.bluetooth, "async_ble_device_from_address", return_value=object()),
        patch.object(m, "establish_connection", radio.connect),
        patch.object(ble, "REPLY_TIMEOUT", 0.2),
        patch.object(ble, "HOLD_TIME", 0.2),
        patch.object(m, "SETTLE", 0),
        patch.object(m, "RETRY_AFTER", (0,)),
        patch.object(m, "MISSING_EVERY", 0),
        patch.object(sc, "VERIFY_DELAY", 0),
        patch.object(m, "JOIN_TIMEOUT", 0.3),
    ):
        assert await hass.config_entries.async_setup(tuya.entry_id)
        await hass.async_block_till_done()
        yield SimpleNamespace(hass=hass, servers=servers, radio=radio, tuya=tuya)


async def add_entry(w, project=True, access_secret=SECRET, **settings):
    """Set up as an owner would. Without a project, only what Tuya's sign-in allows."""
    flows = w.hass.config_entries.flow
    result = await flows.async_init(c.DOMAIN, context={"source": "user"})
    if project and result["step_id"] == "refused":
        await flows.async_configure(result["flow_id"], {"next_step_id": "project"})
        result = await flows.async_configure(
            result["flow_id"], {"access_id": ACCESS, "access_secret": access_secret, "region": "us"}
        )
    if result.get("step_id") == "wifi":
        result = await flows.async_configure(result["flow_id"], {"ssid": "Home", "wifi_password": "pass word"})
        if settings:
            entry = result["result"]
            w.hass.config_entries.async_update_entry(entry, data={**entry.data, **settings})
            await w.hass.config_entries.async_reload(entry.entry_id)
    await w.hass.async_block_till_done(wait_background_tasks=True)
    return result


async def remove(w):
    """Tuya drops the feeder, and Home Assistant hears about it."""
    assert find_device(w.hass, OLD)
    w.servers.remove_feeder()
    runtime = w.tuya.runtime_data
    listener = getattr(runtime, "listener", runtime)
    listener.async_remove_device(OLD)
    await w.hass.async_block_till_done()
    assert find_device(w.hass, OLD) is None


async def tick(w):
    async_fire_time_changed(w.hass, fire_all=True)
    await w.hass.async_block_till_done(wait_background_tasks=True)


async def run_readd(w):
    w.radio.fw = Firmware()
    for _ in range(3):
        await tick(w)


def notes(hass):
    return [n["message"] for n in hass.data.get("persistent_notification", {}).values()]


@pytest.mark.parametrize("new_id", [NEW, OLD])
@pytest.mark.parametrize("keys", [True, False], ids=["encrypted", "plaintext"])
@pytest.mark.parametrize("strips", [False, True], ids=["inactive", "stripped"])
async def test_feeder_comes_back_by_itself(world, strips, new_id, keys):
    w, hass = world, world.hass
    w.servers.return_id, w.servers.keys = new_id, keys
    w.servers.strips_parts = strips
    before = json.loads(json.dumps(w.servers.scenes))
    assert (await add_entry(w))["type"] == "create_entry"
    await remove(w)
    assert w.servers.scenes["s1"]["status"] == "inactive"
    await run_readd(w)

    assert w.radio.connections == (1 if keys else 2)
    assert hass.config_entries.async_entries(c.DOMAIN)[0].data[c.CONF_TUYA_ID] == new_id
    # Every routine is as it was, apart from the device's ID.
    assert json.loads(json.dumps(w.servers.scenes).replace(new_id, OLD)) == before
    assert w.servers.created == [] and sorted(w.servers.puts) == ["s1", "s3"]
    assert notes(hass) == ["Feeder was removed from Tuya and is back. Its Smart Life routines are repaired."]


async def test_can_happen_twice(world):
    w = world
    await add_entry(w)
    await remove(w)
    await run_readd(w)
    third = "thirdfeederid00000003"
    w.servers.remove_feeder(NEW)
    w.servers.return_id = third
    await run_readd(w)
    assert w.servers.feeds(third) == ["Breakfast", "Dinner"]
    assert len(w.servers.scenes) == 3


async def test_other_kinds_of_routine(world):
    """Switched off, tap-to-run, and started by the feeder."""
    w = world
    rules = w.servers.scenes
    rules["s1"]["status"] = "disable"
    rules["tap"] = {**scene("tap", "Snack", OLD), "type": "scene", "conditions": []}
    rules["low"] = scene("low", "Food low", "lamp")
    rules["low"]["conditions"] = [{"code": 1, "entity_id": OLD, "entity_type": "device_report", "expr": {"status_code": "x"}}]
    before = json.loads(json.dumps(rules))
    await add_entry(w)
    await remove(w)
    await run_readd(w)
    after = json.loads(json.dumps(rules).replace(NEW, OLD))
    assert after == before


async def test_deleted_routine_stays_deleted(world):
    w = world
    await add_entry(w)
    await remove(w)
    del w.servers.scenes["s3"]
    await run_readd(w)
    assert w.servers.feeds(NEW) == ["Breakfast"] and w.servers.created == []
    assert any("Dinner” no longer exists" in n for n in notes(w.hass))


async def test_report_has_scenes_but_no_secrets(world):
    w = world
    await add_entry(w)
    await remove(w)
    entry = w.hass.config_entries.async_entries(c.DOMAIN)[0]
    text = json.dumps(await async_get_config_entry_diagnostics(w.hass, entry))
    assert '"inactive"' in text
    assert not [x for x in (SECRET, "pass word", UUID, "user1") if x in text]


async def test_unfinished_routines_are_tried_again(world):
    w = world
    await add_entry(w)
    await remove(w)
    w.servers.fail_scene_writes = 2
    await run_readd(w)
    for _ in range(3):
        await tick(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"] and len(w.servers.scenes) == 3
    assert notes(w.hass) == ["Feeder was removed from Tuya and is back. Its Smart Life routines are repaired."]


@pytest.mark.parametrize("new_id", [NEW, OLD])
@pytest.mark.parametrize("seen", [True, False])
async def test_routines_are_repaired_after_a_phone_re_add(world, new_id, seen):
    w = world
    await add_entry(w, auto=False)
    await remove(w)
    if seen:
        w.radio.fw = Firmware()
    await tick(w)
    w.radio.fw = None
    w.servers.devices.add(new_id)
    for _ in range(3):
        await tick(w)
    assert w.radio.connections == 0
    assert w.servers.feeds(new_id) == ["Breakfast", "Dinner"] and len(w.servers.scenes) == 3


async def test_scene_test_button_leaves_nothing_behind(world):
    w = world
    before = json.dumps(w.servers.scenes)
    await add_entry(w)
    await w.hass.services.async_call("button", "press", {"entity_id": "button.feeder_re_add_test_scene_repair"}, blocking=True)
    assert json.dumps(w.servers.scenes) == before and w.servers.created == ["new1"]
    assert notes(w.hass) == ["Tuya accepts scene changes on this account. Saved routines: “Breakfast”, “Dinner”."]


async def test_edited_routine_is_left_alone(world):
    w = world
    await add_entry(w)
    await remove(w)
    w.servers.scenes["s3"]["conditions"][0]["expr"]["time"] = "09:30"
    await run_readd(w)
    assert w.servers.puts == ["s1"] and w.servers.feeds(NEW) == ["Breakfast"]
    assert any("Dinner” was changed" in n for n in notes(w.hass))


async def test_neighbours_feeder_is_ignored(world):
    w = world
    await add_entry(w)
    await remove(w)
    w.radio.fw = Firmware(uuid="uuid0123456789abZZZZ")
    for _ in range(3):
        await tick(w)
    # tick() also fires the 6-hourly check, which asks for a token by design,
    # so what matters is that nothing was contacted and no attempt was made.
    assert w.radio.connections == 0 and w.servers.puts == []
    assert not [n for n in notes(w.hass) if "is back" in n]
    assert [s.state for s in w.hass.states.async_all("sensor") if "re_add" in s.entity_id] == ["watching"]


async def test_feeder_that_never_joins_is_reported_and_not_hammered(world):
    w = world
    await add_entry(w)
    await remove(w)
    with patch.object(w.servers, "activate"):
        await run_readd(w)
    assert any("could not be added back" in n and "has been fed" in n for n in notes(w.hass))
    assert w.hass.states.get("sensor.feeder_re_add_status").state == "failed"
    assert w.radio.connections == 1


async def test_no_plaintext_when_turned_off(world):
    w = world
    w.servers.keys = False
    await add_entry(w, allow_plaintext=False)
    await remove(w)
    await run_readd(w)
    assert w.radio.fw.net_config()[0] == 0
    assert any("could not be added back" in n for n in notes(w.hass))


async def test_setup_explains_a_refusal(world):
    result = await add_entry(world, access_secret="wrong")
    assert result["step_id"] == "refused"
    assert "Access Secret is wrong" in result["description_placeholders"]["reason"]


async def test_setup_with_several_devices_suggests_the_feeder(world):
    w = world
    w.servers.sharing_allows = {"paring": True}
    lamp = feeder("lampid")
    lamp.name, lamp.category = "Lamp", "dj"
    w.tuya.runtime_data.manager.device_map["lampid"] = lamp
    flows = w.hass.config_entries.flow
    result = await flows.async_init(c.DOMAIN, context={"source": "user"})
    assert result["step_id"] == "user" and result["data_schema"]({}) == {"device": OLD}
    result = await flows.async_configure(result["flow_id"], {"device": OLD})
    result = await flows.async_configure(result["flow_id"], {"next_step_id": "without_scenes"})
    assert result["step_id"] == "wifi" and result["description_placeholders"] == {"device": "Feeder"}
    result = await flows.async_configure(result["flow_id"], {"ssid": "Home", "wifi_password": "x"})
    assert result["type"] == "create_entry" and result["data"]["repair_scenes"] is False


async def test_expired_trial_warns_before_it_is_needed(world):
    w = world
    await add_entry(w)
    w.servers.expired = True
    await tick(w)
    issues = [i for i in ir.async_get(w.hass).issues.values() if i.domain == c.DOMAIN]
    assert len(issues) == 1 and "expired" in issues[0].translation_placeholders["reason"]
    w.servers.expired = False
    await tick(w)
    assert not [i for i in ir.async_get(w.hass).issues.values() if i.domain == c.DOMAIN]


async def test_removed_device_is_not_mistaken_for_a_broken_account(world):
    w = world
    await add_entry(w)
    await remove(w)
    await tick(w)  # a save runs while the feeder is missing and not yet advertising
    assert not [i for i in ir.async_get(w.hass).issues.values() if i.domain == c.DOMAIN]
    await run_readd(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_one_bad_reply_while_joining_is_survived(world):
    w = world
    await add_entry(w)
    await remove(w)
    w.servers.blips = 1
    with patch.object(m, "JOIN_TIMEOUT", 10):
        await run_readd(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


@pytest.mark.parametrize("new_id", [NEW, OLD])
@pytest.mark.parametrize("m_path", [True, False])
async def test_existing_sign_in_is_enough_if_tuya_allows_it(world, m_path, new_id):
    w = world
    w.servers.return_id = new_id
    w.servers.sharing_allows = {"paring": m_path, "scene": m_path}
    result = await add_entry(w, project=False)
    assert result["type"] == "create_entry" and "access_secret" not in result["data"]
    await remove(w)
    await run_readd(w)
    assert w.servers.feeds(new_id) == ["Breakfast", "Dinner"] and len(w.servers.scenes) == 3
    assert notes(w.hass) == ["Feeder was removed from Tuya and is back. Its Smart Life routines are repaired."]


@pytest.mark.parametrize(
    ("allows", "refused"),
    [({}, ["adding devices", "reading scenes"]), ({"paring": False}, ["reading scenes"]), ({"scene": True}, ["adding devices"])],
)
async def test_setup_says_what_the_existing_sign_in_cannot_do(world, allows, refused):
    world.servers.sharing_allows = allows
    before = json.dumps(world.servers.scenes)
    result = await add_entry(world, project=False)
    reason = result["description_placeholders"]["reason"]
    assert result["type"] == "menu" and "uri path invalid (code 1108)" in reason
    assert ("without_scenes" in result["menu_options"]) == ("paring" in allows)
    assert all(r in reason for r in refused)
    assert json.dumps(world.servers.scenes) == before
