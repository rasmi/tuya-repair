"""The whole sequence, in a real Home Assistant with its real Tuya integration.

Only the far ends are stand-ins: Tuya's servers, and the radio. The feeder is
Tuya's own device code.
"""

import asyncio
import base64
import hashlib
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from bleak.exc import BleakError
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from homeassistant.components.bluetooth import BaseHaRemoteScanner
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry
from tuya_mobile import PurePythonTuyaSigner, TuyaMobileApp, get_mobile_app_profile
from tuya_mobile.client import canonical_string
from tuya_sharing import CustomerDevice

from custom_components.tuya_repair import adapters, ble, cloud
from custom_components.tuya_repair import const as c
from custom_components.tuya_repair import manager as m
from custom_components.tuya_repair import protocol as p
from custom_components.tuya_repair import scenes as sc
from custom_components.tuya_repair.diagnostics import async_get_config_entry_diagnostics

from .fw import AUTH, PID, UUID, Firmware, OlderFeeder, cloud_keys

OLD, NEW, LAMP = "oldfeederid0000000001", "newfeederid0000000002", "lampid00000000000003"
NAMES = {OLD: "Feeder", NEW: "Feeder", LAMP: "Lamp"}
DPS = {OLD: "3", NEW: "3", LAMP: "20"}
SECURITY = {"psk": "s" * 1000}
LAMP_UUID = "lampuuid12345678"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=1024)
APP = get_mobile_app_profile(TuyaMobileApp.SMART_LIFE)
SIGNER = PurePythonTuyaSigner(APP.app_id, APP.app_secret, APP.cert_sha256_hex, APP.app_key, APP.package)


def scene(rule_id, name, *devices, enabled=True, genre=2):
    return {
        "id": rule_id, "name": name, "ruleGenre": genre, "enabled": enabled, "matchType": 1, "coverIcon": "x",
        "conditions": [] if genre == 1 else [
            {"id": "c1", "entityId": "timer", "entityType": 6, "entitySubIds": "timer", "expr": {"time": "08:00"}}],
        "actions": [
            {"id": f"a{n}", "entityId": d, "actionExecutor": "dpIssue", "devDelMark": False,
             "executorProperty": {DPS.get(d, "3"): 2}} for n, d in enumerate(devices)
        ],
    }


def copy(value):
    return json.loads(json.dumps(value))


def essence(rules, new_id=OLD):
    """Scenes without the numbers Tuya gives their parts, and with one ID for the feeder."""
    rules = json.loads(json.dumps(rules).replace(new_id, OLD))
    for rule in rules.values():
        for key in ("subMatchType", "needCleanGidSid"):  # always sent when saving
            rule.pop(key, None)
        for item in rule["conditions"] + rule["actions"]:
            item.pop("id", None)
            item.pop("devDelMark", None)
    return rules


class Refusal(Exception):
    pass


class TuyaServers:
    """Tuya's side of the Smart Life app. Checks signatures and encryption as Tuya does."""

    def __init__(self):
        self.password = "hunter 2"
        self.sid = None
        self.down = False
        self.keys = True  # whether the feeder accepts the encrypted method
        self.taken = False
        self.old_versions = False
        self.domain = {"mobileApiUrl": "https://a1.tuyaus.com", "regionCode": "UE"}
        self.token_list = True
        self.refuse = set()  # parts of request names
        self.home_token = True  # whether tokens can be tied to a home
        self.homeless, self.no_home, self.refused = set(), {}, None
        self.names = dict(NAMES)
        self.rooms = {OLD: 501, LAMP: 502}
        self.favorites = {OLD: 3, LAMP: 2}  # the size of each card
        self.stubborn = False  # whether routines keep showing a returned device as removed
        self.rooms_kept = False  # whether rooms still list removed devices
        self.blips = 0
        self.fail_scene_writes = 0
        self.saved = []  # routines as they were sent
        self.new_rule_id = None
        self.save_switches_off = False
        self.break_scenes = "marked"
        self.devices = {OLD: 0, LAMP: 0}  # ID: when it joined
        self.offline = set()
        self.return_id = NEW
        self.tokens, self.used = [], {}
        self.asked, self.urls = [], set()
        self.scenes = {
            r["id"]: r for r in (scene("s1", "Breakfast", OLD), scene("s2", "Lights", LAMP), scene("s3", "Dinner", OLD, LAMP))
        }

    def uuid(self, device_id):
        return {LAMP: LAMP_UUID, "siblingfeederid000005": "uuidsibling000005"}.get(device_id, UUID)

    def remove(self, device_id=OLD):
        """Scenes stay and name the old device, marked or not, on or off, or lose its parts."""
        del self.devices[device_id]
        self.favorites.pop(device_id, None)
        if not self.rooms_kept:
            self.rooms.pop(device_id, None)
        for rule in self.scenes.values():
            if device_id not in [i["entityId"] for i in rule["conditions"] + rule["actions"]]:
                continue
            if self.break_scenes == "switched off" and rule["ruleGenre"] == 2:
                rule["enabled"] = False
            for key in ("conditions", "actions"):
                if self.break_scenes == "stripped":
                    rule[key] = [i for i in rule[key] if i["entityId"] != device_id]
                for item in rule[key]:
                    if item["entityId"] == device_id:
                        item["devDelMark"] = True

    def activate(self, value):
        """The feeder reached WiFi and presented its token."""
        assert value in self.tokens
        if self.refused:
            return
        (self.no_home if value in self.homeless else self.devices)[self.return_id] = time.time()
        self.used[value[2:10]] = self.return_id

    @asynccontextmanager
    async def post(self, url, data, timeout):
        if self.down:
            raise aiohttp.ClientConnectionError
        self.urls.add(url)
        form = dict(data)
        assert form.pop("sign") == SIGNER.sign(canonical_string(form))
        signed_in = "sid" in form
        key = SIGNER.derive_key(form["requestId"], "ecode1" if signed_in else None)
        raw = base64.b64decode(form["postData"])
        body = json.loads(AESGCM(key).decrypt(raw[:12], raw[12:], None))
        self.asked.append(form["a"])
        try:
            if signed_in and form["sid"] != self.sid:
                raise Refusal("USER_SESSION_INVALID")
            answer = {"success": True, "result": self.answer(form["a"], form["v"], body, form.get("gid"))}
            nonce = b"0" * 12
            sealed = base64.b64encode(nonce + AESGCM(key).encrypt(nonce, json.dumps(answer).encode(), None)).decode()
            answer = {"result": sealed}
        except Refusal as err:
            answer = {"success": False, "errorCode": str(err), "errorMsg": "nope"}

        async def as_json(content_type):
            return answer

        yield SimpleNamespace(json=as_json)

    def answer(self, action, version, body, gid):
        if [r for r in self.refuse if r in action]:
            raise Refusal("PERMISSION_DENIED")
        newer = {"m.scene.rule.simple.query", "m.scene.rule.detail", "m.thing.device.auth.key.get"}
        if self.old_versions and (action in newer or (action.endswith("token.create") and (version == "2.0" or action.startswith("s.m")))):
            raise Refusal("API_OR_API_VERSION_WRONG")
        if action == "thing.m.user.username.token.get":
            numbers = KEY.public_key().public_numbers()
            return {"publicKey": str(numbers.n), "exponent": str(numbers.e), "token": "login1"}
        if action == "thing.m.user.email.password.login":
            given = KEY.decrypt(bytes.fromhex(body["passwd"]), padding.PKCS1v15()).decode()
            if given != hashlib.md5(self.password.encode()).hexdigest():
                raise Refusal("USER_PASSWD_WRONG")
            assert (body["countryCode"], body["token"]) == ("1", "login1")
            self.sid = f"sid{len(self.asked)}"
            return {"sid": self.sid, "ecode": "ecode1", "uid": "user1", "domain": self.domain}
        assert self.sid, action
        if action == "m.life.home.space.list":
            return [{"gid": 77, "name": "Home"}]
        without_home = ("thing.m.device.list.token", "thing.m.device.security.config", "m.scene.rule.save", "thing.m.device.user.group.bind",
                        "thing.m.room.list", "thing.m.device.name.update", "thing.m.device.relation.save", "thing.m.linkage.rule.enable", "thing.m.linkage.rule.disable")
        assert gid == (None if action in without_home else "77"), action
        if action == "m.life.my.group.device.list":
            if self.blips:
                self.blips -= 1
                raise Refusal("BUSY")
            return [
                {"devId": i, "uuid": self.uuid(i), "name": self.names.get(i, "Feeder"), "productId": "lamp" if i == LAMP else PID,
                 "activeTime": t, "isOnline": i not in self.offline, "dataPointInfo": {"dps": {DPS.get(i, "3"): 1}}}
                for i, t in self.devices.items()
            ]
        if action.endswith("token.create"):
            assert body["timeZone"][0] in "+-" and body["timeZone"][3] == ":"
            if version == "1.0" and not self.home_token:
                raise Refusal("API_OR_API_VERSION_WRONG")
            token = f"tok{len(self.tokens):05d}"
            self.tokens.append(f"UE{token}s3cr")
            if version == "2.0":
                self.homeless.add(self.tokens[-1])
            return {"token": token, "secret": "s3cr"}
        if action == "thing.m.device.list.token":
            if not self.token_list:
                raise Refusal("API_OR_API_VERSION_WRONG")
            joined = self.used.get(body["token"])
            if self.refused:
                return {"successDevices": [], "errorDevices": [{"id": NEW, "uuid": UUID, **self.refused}]}
            return {"successDevices": [{"id": joined}] if joined else [], "errorDevices": []}
        if action == "thing.m.device.user.group.bind":
            assert body["groupId"] == 77
            self.devices[body["devId"]] = self.no_home.pop(body["devId"])
            return True
        if action == "m.life.app.home.page.card.list":
            assert version == "2.9" and body["gid"] == 77 and body["cardTypes"] == "diyHome"
            cards = [{"cardType": 7, "cardContentId": i, "cardStyle": style, "cardId": 1} for i, style in self.favorites.items()]
            return {"list": [{"cardType": 4, "cardContentId": "s1", "cardStyle": 1}, *cards], "errorCode": ""}
        if action == "m.life.app.home.page.card.add":
            assert version == "1.4" and body["spaceId"] == 77
            [card] = json.loads(body["cardAdds"])
            assert card["cardType"] == 7 and card["cardContentId"] in self.devices and card["cardContentId"] not in self.favorites
            self.favorites[card["cardContentId"]] = card["cardStyle"]
            return {"processSuccess": True}
        if action == "thing.m.room.list":
            assert (version, body) == ("3.0", {"gid": 77})
            return [{"id": room, "name": f"Room {room}", "ids": [{"id": "9", "type": 5}, *(
                {"id": i, "type": 6} for i, at in self.rooms.items() if at == room)]} for room in (501, 502, 503)]
        if action == "thing.m.device.name.update":
            assert version == "1.0" and body["devId"] in self.devices
            self.names[body["devId"]] = body["name"]
            return True
        if action == "thing.m.device.relation.save":
            assert (version, body["bizType"], body["parentType"]) == ("1.0", 6, 4) and body["bizId"] in self.devices
            self.rooms[body["bizId"]] = body["parentId"]
            return True
        if action.endswith("device.auth.key.get"):
            assert body["mac"] == ""
            if version == "2.0":
                return {"encryptedAuthKey": OlderFeeder.KEY.hex(), "random": OlderFeeder.RANDOM.hex()}
            if self.taken:
                return {"errorCode": "DEVICE_ALREADY_BIND", "errorMsg": "added to another account"}
            key, rnd = cloud_keys(p.compress_uuid(body["uuid"]), AUTH if self.keys else "x" * 32)
            return {"encryptedAuthKey": key.hex(), "random": rnd.hex()}
        if action == "thing.m.device.security.config":
            assert body == {"securityLevel": 1}
            return json.dumps(SECURITY)
        if action in ("m.scene.rule.simple.query", "thing.m.linkage.rule.query"):
            return [{k: r[k] for k in ("id", "name", "ruleGenre", "enabled")} for r in self.scenes.values()]
        if action == "m.scene.rule.detail":
            query = json.loads(body["ruleDetailQuery"])
            assert query["gid"] == 77 and query["ruleGenre"] == self.scenes[query["ruleId"]]["ruleGenre"]
            return copy(self.scenes[query["ruleId"]])
        if action == "thing.m.linkage.rule.detail.find":
            return copy(self.scenes[body["ruleId"]])
        if action == "m.scene.rule.save":
            assert body.keys() == {"gid", "id", "ruleExpr"} and body["gid"] == 77 and body["id"] == body["ruleExpr"]["id"]
            return self.save(body["ruleExpr"])
        assert action in ("thing.m.linkage.rule.enable", "thing.m.linkage.rule.disable"), action
        self.scenes[body["ruleId"]]["enabled"] = action.endswith("enable")
        return True

    def save(self, rule):
        if self.fail_scene_writes:
            self.fail_scene_writes -= 1
            raise Refusal("BUSY")
        assert rule["actions"] and rule["matchType"] and rule["subMatchType"] and rule["needCleanGidSid"] is False
        assert ("conditions" in rule) == (rule["ruleGenre"] == 2)
        self.saved.append(copy(rule))
        for item in rule.get("conditions", []) + rule["actions"]:
            assert item["entityId"] in {*self.devices, "timer"}, item
            assert not item.get("devDelMark"), item
            item.setdefault("id", "fresh")
            if self.stubborn and item["entityId"] == OLD:
                item["devDelMark"] = True
        self.scenes[rule["id"]] = {**self.scenes[rule["id"]], **rule}
        if self.save_switches_off:
            self.scenes[rule["id"]]["enabled"] = False
        if self.new_rule_id:
            self.scenes[self.new_rule_id] = {**self.scenes.pop(rule["id"]), "id": self.new_rule_id}
        return {"ruleId": self.new_rule_id or rule["id"], "name": rule["name"], "ruleGenre": rule["ruleGenre"]}

    def feeds(self, device_id):
        """Which enabled scenes use a device, by name."""
        return sorted(r["name"] for r in self.scenes.values()
                      if r["enabled"] and device_id in [a["entityId"] for a in r["actions"]])


def adapter(name, rssi, proxy=False):
    scanner = MagicMock(spec=BaseHaRemoteScanner) if proxy else MagicMock()
    scanner.name = name
    return SimpleNamespace(scanner=scanner, ble_device=name, advertisement=SimpleNamespace(rssi=rssi))


class Radio:
    """Joins the Bluetooth client to Tuya's device code."""

    def __init__(self, servers):
        self.servers, self.fw, self.connections = servers, None, 0
        self.report = None  # a WiFi problem the feeder reports instead of joining
        self.last = None
        self.paths = [adapter("hci0", -60)]
        self.broken, self.tried = set(), []
        self.rssi = -50
        self.others = []
        self.passive = None  # what a passive scan misses: "part" of the advert or "all" of it
        self.scans = 0

    async def scan(self, _hass, _duration):
        self.scans += 1
        self.asking = 2  # an active scan reaches a few looks

    def adverts(self, *_a, **_k):
        if not self.fw:
            return self.others
        service, maker = self.fw.advert()
        if self.passive:
            self.asking = getattr(self, "asking", 0) - 1
            if self.asking < 0:
                if self.passive == "all" and not self.fw.__dict__.get("met"):
                    return self.others
                maker = {}
            else:
                self.fw.met = True
        return [*self.others, SimpleNamespace(address="AA:BB", service_data=service, manufacturer_data=maker, rssi=self.rssi, time=time.monotonic())]

    async def connect(self, _cls, device, _name, disconnected_callback, **_k):
        self.tried.append(device)
        if device in self.broken:
            raise BleakError("Timeout waiting for connect response")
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
                    assert fw.security() == (None if isinstance(fw, OlderFeeder) else SECURITY)
                    if radio.report:
                        fw.got.clear()
                        fw.reply(p.CMD_NET_RESULT, bytes([radio.report]), p.MODE_PAIRING_V1)
                        for out in fw.read():
                            self.cb(None, bytearray(out))
                        return
                    radio.last = fw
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
        manager.customer_api.endpoint = "https://apigw.tuyaus.com"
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
        patch.object(m.bluetooth, "async_request_active_scan", radio.scan, create=True),
        patch.object(m.bluetooth, "async_scanner_devices_by_address", lambda *_a, **_k: list(radio.paths)),
        patch.object(m.bluetooth, "async_current_scanners", lambda _h: [x.scanner for x in radio.paths]),
        patch.object(adapters, "establish_connection", radio.connect),
        patch.object(ble, "REPLY_TIMEOUT", 0.2),
        patch.object(ble, "PLAIN_TIMEOUT", 0.05),
        patch.object(ble, "HOLD_TIME", 0.2),
        patch.object(cloud, "POLL_EVERY", 0.02),
        patch.object(cloud, "async_get_clientsession", return_value=servers),
        patch.object(m, "SETTLE", 0),
        patch.object(m, "SCAN_TIME", 0),
        patch.object(m, "SCAN_EVERY", 0),
        patch.object(m, "RETRY_AFTER", (0,)),
        patch.object(m, "REPAIR_AFTER", (0,)),
        patch.object(sc, "VERIFY_DELAY", 0),
        patch.object(m, "JOIN_TIMEOUT", 0.3),
    ):
        assert await hass.config_entries.async_setup(tuya.entry_id)
        await hass.async_block_till_done()
        w = SimpleNamespace(hass=hass, servers=servers, radio=radio, tuya=tuya, ws=hass_ws_client)
        yield w
        for entry in hass.config_entries.async_entries(c.DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)


WIFI = {"ssid": "Home", "wifi_password": "pass word"}
SIGN_IN = {"country_code": "+1", "username": "me@example.com", "password": "hunter 2"}


async def install(w):
    result = await w.hass.config_entries.flow.async_init(c.DOMAIN, context={"source": "user"})
    await w.hass.async_block_till_done(wait_background_tasks=True)
    return result


async def add_entry(w, **settings):
    """Install, then sign in and enter the WiFi details on the page."""
    result = await install(w)
    assert (await act(w, "sign_in", **SIGN_IN))["success"]
    assert (await act(w, "settings", settings={**WIFI, **settings}))["success"]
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
@pytest.mark.parametrize("broken", ["marked", "switched off", "stripped"])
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
    assert essence(w.servers.scenes, new_id) == essence(before)
    expected = ["Feeder was added back to Tuya.", "Feeder was removed from Tuya."]
    expected += [f"Routine “{name}” was repaired with Feeder." for name in ("Breakfast", "Dinner")]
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


@pytest.mark.parametrize("break_scenes", ["marked", "switched off"])
async def test_device_removed_before_setup(world, break_scenes):
    """Only scenes still name it, nothing tells its model, and it is not close by. The owner confirms once."""
    w = world
    w.radio.rssi = -80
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
    assert nearby == [{"key": UUID, "signal": -80, "starts_in": None, "maybe": "Unknown device"}]
    await act(w, "readd", key=nearby[0]["key"])
    assert manager_of(w).state()["nearby"] == []
    if break_scenes == "marked":
        assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]
    else:  # nobody knows whether the owner or Tuya switched them off
        assert w.servers.scenes["s1"]["actions"][0]["entityId"] == NEW and w.servers.feeds(NEW) == []
        assert "Routine “Breakfast” (switched off) was repaired with Feeder." in log(w)


async def act(w, action, **data):
    entry = w.hass.config_entries.async_entries(c.DOMAIN)[0]
    client = await w.ws(w.hass)
    await client.send_json_auto_id({"type": "tuya_repair/act", "entry_id": entry.entry_id, "action": action, **data})
    result = await client.receive_json()
    await w.hass.async_block_till_done(wait_background_tasks=True)
    return result


SIBLING = "siblingfeederid000005"


@pytest.mark.parametrize("known_by", ["sibling", "routine"])
async def test_model_shows_which_removed_device_is_nearby(world, known_by):
    """Removed before setup, but its model matches, so nobody has to confirm."""
    w = world
    if known_by == "sibling":
        w.servers.devices[SIBLING] = 0
    for rule in w.servers.scenes.values():
        for item in rule["actions"]:
            if item["entityId"] == OLD:
                item["entityName"] = "Poe feeder"
                if known_by == "routine":
                    item["productId"] = PID
    w.servers.remove()
    sync(w)
    await add_entry(w)
    w.radio.fw = Firmware()
    with patch.object(m, "SETTLE", 60):
        await tick(w)
        state = manager_of(w).state()
    assert state["nearby"] == []
    assert state["routines"][0]["devices"][0]["waiting"] == UUID
    found = next(d for d in state["devices"] if d["name"] == "Poe feeder")
    assert (found["key"], found["state"], found["waiting"], found["automatic"]) == (UUID, "removed", True, True)
    await tick(w, 3)
    assert w.radio.connections == 1 and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]
    assert not any("Is it yours?" in n for n in notes(w.hass))


async def test_only_removed_device_is_recognized_close_by(world, caplog):
    """Nothing tells its model, but it is the only one missing and in the same room."""
    w = world
    w.servers.remove()
    sync(w)
    await add_entry(w)
    await reset_and_wait(w)
    assert w.radio.connections == 1 and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]
    assert "not recognized" not in caplog.text


async def test_distant_device_is_ignored(world):
    w = world
    w.servers.remove()
    sync(w)
    await add_entry(w)
    service = {p.SERVICE_A201: b"\0othermodel"}
    w.radio.others = [SimpleNamespace(address="CC:DD", service_data=service, manufacturer_data={p.MANUFACTURER_ID: b"\0"}, rssi=-98, time=time.monotonic())]
    await tick(w)
    assert manager_of(w).state()["nearby"] == []
    w.radio.others[0].rssi = -80
    await tick(w)
    assert [d["signal"] for d in manager_of(w).state()["nearby"]] == [-80]
    w.radio.others[0].rssi = -98
    await reset_and_wait(w)
    assert w.radio.connections == 1 and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


@pytest.mark.parametrize("reason", ["two removed", "other model", "nothing removed", "excluded"])
async def test_model_is_not_enough_when_unsure(world, reason):
    w = world
    w.servers.devices[SIBLING] = 0
    if reason == "two removed":
        w.servers.scenes["s1"]["actions"][0] |= {"entityId": "anotherfeederid000006", "devDelMark": True}
    if reason == "other model":
        for rule in w.servers.scenes.values():
            for item in rule["actions"]:
                item["productId"] = "other"
    if reason != "nothing removed":
        w.servers.remove()
    else:
        w.servers.scenes = {"s2": w.servers.scenes["s2"]}
        del w.servers.devices[OLD]
    sync(w)
    await add_entry(w, excluded=[UUID] if reason == "excluded" else [])
    await reset_and_wait(w)
    assert w.radio.connections == 0


async def test_owner_says_which_removed_device_is_nearby(world):
    """Two are missing, so it can't be told apart. Adding it from a routine settles it."""
    w = world
    w.servers.scenes["s1"]["actions"][0] |= {"entityId": "anotherfeederid000006", "devDelMark": True}
    w.servers.remove()
    sync(w)
    await add_entry(w)
    await reset_and_wait(w)
    assert w.radio.connections == 0
    assert (await act(w, "readd", key=UUID, old_id=OLD))["success"]
    assert w.servers.feeds(NEW) == ["Dinner"]


async def test_scenes_of_a_device_replaced_before_setup(world):
    """It was added again under a new ID earlier, and the scenes still name the old one."""
    w = world
    w.servers.remove()
    w.servers.devices[NEW] = 0
    sync(w)
    await add_entry(w)
    routine = manager_of(w).state()["routines"][0]
    assert routine["name"] == "Breakfast"
    assert routine["devices"] == [{"id": OLD, "name": "Unknown device", "state": "removed", "waiting": None, "back": False, "starts_in": None,
                                   "fits": [{"id": NEW, "name": "Feeder"}]}]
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
    assert "not found over Bluetooth" in result["error"]["message"]


@pytest.mark.parametrize("missed", ["part", "all"])
@pytest.mark.parametrize("button", [True, False])
async def test_passive_scanning_does_not_hide_a_device(world, missed, button):
    w = world
    w.radio.passive = missed
    await add_entry(w)
    await tick(w, 3)
    assert w.radio.scans == 0  # nothing to look for
    await remove(w)
    w.radio.fw = Firmware()
    if button:
        assert (await act(w, "readd", key=UUID))["success"]
    await tick(w, 4)
    assert w.radio.scans and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]
    assert w.radio.last and w.radio.connections == 1


@pytest.mark.parametrize("missed", ["part", "all", None])
@pytest.mark.parametrize("before_setup", [True, False])
async def test_oldest_kind_of_advert_is_seen_with_passive_scanning(world, missed, before_setup):
    w = world
    for rule in w.servers.scenes.values():
        for part in rule["actions"]:
            part["productId"] = PID if part["entityId"] == OLD else "lamp"
    w.radio.passive = missed
    if before_setup:
        w.servers.remove()
    await add_entry(w)
    if not before_setup:
        await remove(w)
    w.radio.fw = OlderFeeder(oldest=True)
    await tick(w, 4)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"], log(w)
    assert w.radio.connections == 1


async def test_countdown_starts_before_the_whole_advert_is_in(world):
    w = world
    await add_entry(w)
    await remove(w)
    w.radio.passive, w.radio.fw = "part", OlderFeeder(oldest=True)
    with patch.object(m, "SETTLE", 30), patch.object(m.bluetooth, "async_request_active_scan", AsyncMock()):
        await tick(w, 2)
        feeder = next(d for d in manager_of(w).state()["devices"] if d["name"] == "Feeder")
        assert feeder["waiting"] and 25 < feeder["starts_in"] <= 30


async def test_partial_advert_of_an_unknown_kind_starts_a_scan(world):
    w = world
    await add_entry(w)
    w.radio.others = [SimpleNamespace(address="CC:DD", service_data={p.SERVICE_A201: b"\0" + PID.encode()},
                                      manufacturer_data={}, rssi=-50, time=time.monotonic())]
    await tick(w, 3)
    assert w.radio.scans == 1


async def test_check_now_says_what_it_found(world, caplog):
    w = world
    caplog.set_level("INFO", logger="custom_components.tuya_repair")

    async def check():
        answer = await act(w, "refresh")
        return answer["result"]["message"] if answer["success"] else answer["error"]["message"]

    await add_entry(w)
    assert await check() == "No devices are removed."
    await remove(w)
    assert await check() == "Feeder is removed and was not found over Bluetooth."
    w.radio.paths[0].scanner.scanning = False
    assert (await check()).endswith("Home Assistant's Bluetooth is not scanning.")
    w.radio.paths[0].scanner.scanning = True
    w.radio.fw = Firmware()
    assert await check() == "Feeder is removed and was found over Bluetooth."
    assert f"model {PID}, in pairing mode, header" in caplog.text and "hci0 (not scanning, " in caplog.text
    assert UUID not in caplog.text and "AA:BB" not in caplog.text
    w.radio.fw = None
    await tick(w)
    assert "Feeder is no longer seen in pairing mode" in caplog.text
    w.servers.down = True
    assert "Could not check everything. Listing devices" in await check()


async def test_page_is_for_admins(world, hass_read_only_access_token):
    w = world
    await add_entry(w)
    client = await w.ws(w.hass, hass_read_only_access_token)
    await client.send_json_auto_id({"type": "tuya_repair/subscribe"})
    assert (await client.receive_json())["error"]["code"] == "unauthorized"


async def test_other_kinds_of_routine(world):
    w = world
    rules = w.servers.scenes
    rules["s1"]["enabled"] = False
    rules["tap"] = scene("tap", "Snack", OLD, genre=1)
    rules["low"] = scene("low", "Food low", LAMP)
    rules["low"]["conditions"] = [
        {"id": "c", "entityId": OLD, "entityType": 1, "entitySubIds": "3", "expr": [["$dp3", "==", True]]}]
    before = copy(rules)
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert essence(rules, NEW) == essence(before)


async def test_routine_stays_on_when_saving_switches_it_off(world):
    w = world
    w.servers.save_switches_off = True
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_device_is_swapped_in_place_with_one_save(world):
    w = world
    rule = scene("s1", "Breakfast", LAMP, OLD, LAMP, OLD)
    rule |= {"deviceIds": [LAMP, OLD], "roomIds": ["5"], "outOfWork": 2, "gmtModified": 1}
    for n, part in enumerate(rule["actions"]):
        part |= {"ruleId": "s1", "deleteDevIcon": "x", "orderNum": n, "status": 2, "extraProperty": {"n": n}}
    w.servers.scenes = {"s1": rule}
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    (sent,) = w.servers.saved
    assert [(i["entityId"], i["extraProperty"]["n"]) for i in sent["actions"]] == [(LAMP, 0), (NEW, 1), (LAMP, 2), (NEW, 3)]
    assert sent["deviceIds"] == [LAMP, NEW] and sent["roomIds"] == ["5"]
    assert not {"outOfWork", "gmtModified"} & sent.keys()
    for part in sent["actions"]:
        assert not {"orderNum", "status"} & part.keys()
        assert ("id" in part) == ("ruleId" in part) == ("deleteDevIcon" in part) == (part["entityId"] == LAMP)


async def test_routine_can_get_a_new_id_when_saved(world):
    w = world
    w.servers.scenes = {"s1": scene("s1", "Breakfast", OLD)}
    w.servers.new_rule_id, w.servers.save_switches_off = "s9", True
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert w.servers.feeds(NEW) == ["Breakfast"] and not manager_of(w).saved["jobs"]


async def test_incomplete_routine_is_never_saved(world):
    w = world
    await add_entry(w)
    await remove(w)
    del w.servers.scenes["s1"]["actions"]
    with pytest.raises(cloud.CloudError, match="whole routine"):
        await manager_of(w).cloud.scene({"id": "s1", "gid": "77", "ruleGenre": 2})
    with pytest.raises(cloud.CloudError, match="no actions"):
        await manager_of(w).cloud.save_scene({"id": "s1", "gid": "77", "actions": []})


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
@pytest.mark.parametrize("broken", ["marked", "stripped"])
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


async def test_excluded_device_is_left_alone_until_asked(world):
    w = world
    await add_entry(w, excluded=[UUID])
    await remove(w)
    await reset_and_wait(w)
    assert w.radio.connections == 0
    assert [d["automatic"] for d in manager_of(w).state()["devices"]] == [False, True]
    assert (await act(w, "readd", key=UUID))["success"]
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_unknown_device_is_ignored_unless_confirmed(world):
    w = world
    await add_entry(w)
    w.radio.fw = Firmware(uuid="uuid0123456789abZZZZ")
    await tick(w, 3)
    assert w.radio.connections == 0 and log(w) == []
    found = "No devices are removed. A new Tuya device was found over Bluetooth."
    assert (await act(w, "refresh"))["result"]["message"] == found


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
        w.servers.token_list = False

    with patch.object(w.servers, "activate", activate_then_blip), patch.object(m, "JOIN_TIMEOUT", 10):
        await reset_and_wait(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_device_of_the_first_security_generation_comes_back(world):
    w = world
    await add_entry(w, allow_plaintext=False)
    await remove(w)
    w.radio.fw = OlderFeeder()
    await tick(w, 3)
    assert w.radio.connections == 1 and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_device_added_without_a_home_is_put_in_one(world, caplog):
    w = world
    caplog.set_level("INFO", logger="custom_components.tuya_repair")
    w.servers.home_token = False
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"] and not w.servers.no_home
    assert "Tuya's answer about the device: 1 added, 0 refused" in caplog.text and NEW not in caplog.text


@pytest.mark.parametrize("refuse", [None, "name.update", "relation.save", "room.list", "card.add", "card.list"])
async def test_name_and_room_come_back(world, refuse):
    w = world
    w.servers.names |= {OLD: "Poe feeder", NEW: "F13-W"}
    w.servers.refuse = {refuse} if refuse else set()
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    await tick(w, 3)
    assert w.servers.names[NEW] == ("F13-W" if refuse == "name.update" else "Poe feeder")
    assert w.servers.rooms.get(NEW) == (None if refuse in ("relation.save", "room.list") else 501)
    assert w.servers.favorites.get(NEW) == (None if refuse and "card" in refuse else 3)
    problem = {"name.update": "renamed", "relation.save": "put in Room 501", "card.add": "added to the favorites"}.get(refuse)
    assert not problem or any(problem in text for text in log(w))
    assert w.servers.rooms[LAMP] == 502 and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


@pytest.mark.parametrize("known_from", ["tuya", "device", None])
async def test_room_of_a_device_removed_before_setup(world, known_from):
    w = world
    for rule in w.servers.scenes.values():
        for item in rule["actions"]:
            if item["entityId"] == OLD:
                item |= {"entityName": "Poe feeder", "productId": PID}
    w.servers.names[NEW] = "F13-W"
    w.servers.rooms_kept = known_from == "tuya"
    if known_from and known_from != "tuya":
        area = ar.async_get(w.hass).async_create("room 501")
        devices = dr.async_get(w.hass)
        device = devices.async_get_or_create(config_entry_id=w.tuya.entry_id, identifiers={("tuya", OLD)})
        devices.async_update_device(device.id, area_id=area.id)
    w.servers.remove()
    sync(w)
    await add_entry(w)
    await reset_and_wait(w)
    assert w.servers.names[NEW] == "Poe feeder" and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]
    assert w.servers.rooms.get(NEW) == (501 if known_from else None)
    assert ("Poe feeder has no room, because its earlier one is not known." in log(w)) == (not known_from)
    assert w.servers.favorites[NEW] == 2


async def test_choice_of_room_and_favorites_is_kept(world):
    w = world
    del w.servers.rooms[OLD], w.servers.favorites[OLD]
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert w.servers.feeds(NEW) and NEW not in w.servers.rooms and NEW not in w.servers.favorites
    assert not any("room" in text for text in log(w))


async def test_device_removed_before_setup_returns_with_its_old_id(world):
    """As with a real feeder: Tuya gives the same ID, but routines go on showing it as removed."""
    w = world
    for rule in w.servers.scenes.values():
        for item in rule["actions"]:
            if item["entityId"] == OLD:
                item |= {"entityName": "Poe feeder", "productId": PID}
    w.servers.return_id = OLD
    w.servers.remove()
    sync(w)
    await add_entry(w)
    await reset_and_wait(w)
    assert w.servers.feeds(OLD) == ["Breakfast", "Dinner"] and len(w.servers.saved) == 2
    assert not any(i.get("devDelMark") for r in w.servers.scenes.values() for i in r["actions"])
    assert "Routine “Breakfast” was repaired with Poe feeder." in log(w)
    assert all(d["state"] == "online" and not d["back"] for r in manager_of(w).state()["routines"] for d in r["devices"])


def mark(w):
    for item in w.servers.scenes["s1"]["actions"]:
        item["devDelMark"] = True


async def test_routine_left_broken_is_repaired_at_the_next_check(world):
    w = world
    mark(w)
    await add_entry(w)
    await tick(w)
    assert "Routine “Breakfast” was repaired with Feeder." in log(w) and len(w.servers.saved) == 1
    assert not w.servers.scenes["s1"]["actions"][0].get("devDelMark")


async def test_page_shows_a_routine_that_still_has_a_removed_device(world):
    w = world
    await add_entry(w, repair_scenes=False)
    mark(w)
    assert "Routine “Breakfast” needs repair." in (await act(w, "refresh"))["result"]["message"]
    [device] = manager_of(w).state()["routines"][0]["devices"]
    assert (device["state"], device["back"]) == ("removed", True) and not w.servers.saved
    assert (await act(w, "replace", old_id=OLD, new_id=OLD))["success"]
    [device] = manager_of(w).state()["routines"][0]["devices"]
    assert (device["state"], device["back"]) == ("online", False)


async def test_routine_that_stays_broken_is_not_saved_forever(world, caplog):
    w = world
    w.servers.stubborn = True
    mark(w)
    await add_entry(w)
    for _ in range(3):
        await tick(w)
        await manager_of(w).async_refresh()
    assert len(w.servers.saved) == m.MARK_TRIES
    assert manager_of(w).state()["routines"][0]["devices"][0]["state"] == "removed"
    assert any("still shows the device as removed" in text for text in log(w))
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("custom_components"))
    assert "dpIssue (removed)" in ours and OLD not in ours


async def test_token_is_tied_to_the_home(world):
    w = world
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]
    assert "s.m.gw.token.create" in w.servers.asked and "thing.m.device.user.group.bind" not in w.servers.asked


@pytest.mark.parametrize("final", [True, False])
@pytest.mark.parametrize("code, reason", [
    ("DEVICE_ALREADY_BIND", "it is still on another Smart Life account"), ("SOMETHING_ELSE", "Limit reached")])
async def test_reason_is_shown_when_tuya_refuses_the_device(world, caplog, code, reason, final):
    w = world
    caplog.set_level("INFO", logger="custom_components.tuya_repair")
    w.servers.refused = {"errorCode": code, "errorMsg": "Limit reached", "relyCloud": final}
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert any(f"Tuya refused it: {reason}" in t for t in log(w))
    assert f"0 added, 1 refused ({code})" in caplog.text


async def test_device_reports_why_it_cannot_join(world):
    w = world
    await add_entry(w)
    await remove(w)
    w.radio.report, w.radio.fw = 3, OlderFeeder()
    with patch.object(m, "RETRY_AFTER", (300,)):
        await tick(w, 3)
    assert any("could not be added back: the WiFi password is wrong" in n for n in notes(w.hass))
    assert w.radio.fw.acks == [b"\0"]


async def test_device_tuya_will_not_add(world):
    w = world
    w.servers.taken = True
    await add_entry(w)
    await remove(w)
    with patch.object(m, "RETRY_AFTER", (300,)):
        await reset_and_wait(w)
    assert w.radio.connections == 0
    assert any("added to another account" in n for n in notes(w.hass))


async def test_no_plaintext_when_turned_off(world):
    w = world
    w.servers.keys = False
    await add_entry(w, allow_plaintext=False)
    await remove(w)
    await reset_and_wait(w)
    assert w.radio.fw.net_config()[0] == 0
    assert any("could not be added back" in n for n in notes(w.hass))


async def test_older_requests_are_used_when_newer_ones_are_refused(world):
    w = world
    w.servers.old_versions = True
    w.servers.token_list = False
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


@pytest.mark.parametrize("refuse", ["token.create", "rule"])
async def test_refusal_is_shown_and_devices_still_listed(world, refuse):
    w = world
    w.servers.refuse = {refuse}
    await add_entry(w)
    state = manager_of(w).state()
    what = {"token.create": "Adding devices", "rule": "Reading routines"}[refuse]
    assert state["refused"] == [f"{what}: nope (code PERMISSION_DENIED)"]
    assert len(state["devices"]) == 2


async def test_installing_asks_nothing(world):
    w = world
    w.hass.config.country = "US"
    result = await install(w)
    assert result["type"] == "create_entry"
    state = manager_of(w).state()
    assert (state["signed_in"], state["country_code"], state["settings"]["ssid"]) == (False, "1", "")
    await tick(w)
    assert w.servers.asked == [] and w.hass.states.get("sensor.tuya_repair_status").state == "signed_out"
    again = await w.hass.config_entries.flow.async_init(c.DOMAIN, context={"source": "user"})
    assert again["reason"] == "single_instance_allowed"


async def test_sign_in_problems_are_explained(world):
    w = world
    await install(w)
    result = await act(w, "sign_in", **{**SIGN_IN, "password": "wrong"})
    assert result["error"]["message"] == "Sign-in failed: nope (code USER_PASSWD_WRONG)"
    w.servers.down = True
    assert "could not reach Tuya" in (await act(w, "sign_in", **SIGN_IN))["error"]["message"]
    assert not manager_of(w).state()["signed_in"]
    w.servers.down = False
    assert (await act(w, "sign_in", **SIGN_IN))["success"]
    entry = w.hass.config_entries.async_entries(c.DOMAIN)[0]
    assert "hunter" not in json.dumps(dict(entry.data)) and w.servers.urls == {"https://a1.tuyaus.com/api.json"}


async def test_ended_sign_in_is_reported_and_work_carries_on_after(world):
    w = world
    await add_entry(w)
    await remove(w)
    w.servers.sid = "another"
    await reset_and_wait(w)
    assert w.radio.connections == 0
    assert w.hass.states.get("sensor.tuya_repair_status").state == "signed_out"
    assert any("Sign in again" in n for n in notes(w.hass))
    asked = len(w.servers.asked)
    await tick(w, 2)
    assert len(w.servers.asked) == asked
    state = manager_of(w).state()
    assert (state["signed_in"], state["username"]) == (False, "me@example.com")
    assert (await act(w, "sign_in", **SIGN_IN))["success"]
    await tick(w, 2)
    assert w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_sign_out_forgets_the_account(world):
    w = world
    await add_entry(w)
    assert (await act(w, "sign_out"))["success"]
    state = manager_of(w).state()
    assert not state["signed_in"] and state["devices"] == [] and state["routines"] == []
    entry = w.hass.config_entries.async_entries(c.DOMAIN)[0]
    assert entry.data["account"] is None and entry.data["ssid"] == "Home"


async def test_countdown_and_start_on_time(world):
    w = world
    assert m.CHECK_EVERY.total_seconds() == 5
    await add_entry(w)
    await remove(w)
    w.radio.fw = Firmware()
    manager = manager_of(w)
    with patch.object(m, "SETTLE", 0.5):
        manager._look()
        state = manager.state()
        feeder = next(d for d in state["devices"] if d["name"] == "Feeder")
        assert 0.3 < feeder["starts_in"] <= 0.5
        assert state["routines"][0]["devices"][0]["starts_in"] == pytest.approx(feeder["starts_in"])
        assert next(d for d in state["devices"] if d["name"] == "Lamp")["starts_in"] is None
        await asyncio.sleep(0.25)
        assert w.radio.connections == 0
        await asyncio.sleep(0.5)
        await w.hass.async_block_till_done(wait_background_tasks=True)
    assert w.radio.connections == 1 and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_own_bluetooth_is_used_before_a_stronger_proxy(world):
    w = world
    w.radio.paths = [adapter("Kitchen proxy", -40, proxy=True), adapter("hci0", -70)]
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert w.radio.tried == ["hci0"] and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_proxy_is_used_when_own_bluetooth_fails(world):
    w = world
    w.radio.paths = [adapter("Kitchen proxy", -40, proxy=True), adapter("hci0", -70)]
    w.radio.broken = {"hci0"}
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert w.radio.tried == ["hci0", "Kitchen proxy"] and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_pairing_mode_started_again_is_tried_at_once(world):
    w = world
    w.radio.broken = {"hci0"}
    await add_entry(w)
    await remove(w)
    with patch.object(m, "RETRY_AFTER", (3600,)):
        await reset_and_wait(w)
        assert len(w.radio.tried) == 1
        w.radio.broken, fw, w.radio.fw = set(), w.radio.fw, None
        await tick(w)
        w.radio.fw = fw
        await tick(w)
        assert len(w.radio.tried) == 1  # only a gap in the signal
        w.radio.fw = None
        await tick(w)
        with patch.object(m, "NEW_START", -1):
            w.radio.fw = fw
            await tick(w, 3)
    assert len(w.radio.tried) == 2 and w.servers.feeds(NEW) == ["Breakfast", "Dinner"]


async def test_failed_connection_names_the_adapters(world, caplog):
    w = world
    w.radio.paths = [adapter("Kitchen proxy", -40, proxy=True)]
    w.radio.broken = {"Kitchen proxy"}
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    assert any("could not connect over Bluetooth using Kitchen proxy" in e for e in log(w))
    assert "in range of: Kitchen proxy (-40 dBm)" in caplog.text


async def test_client_only_uses_the_chosen_adapter():
    """Runs against Home Assistant's real Bluetooth client."""
    path = adapter("hci0", -70)
    with patch("habluetooth.wrappers.get_manager"):
        client = adapters._client_through(path)("AA:BB", _is_retry_client=True)
    with patch.object(client, "_async_get_backend_for_ble_device", return_value="backend") as get:
        assert client._async_get_best_available_backend_and_device("manager") == "backend"
        get.assert_called_once_with("manager", path.scanner, path.ble_device)
        get.return_value = None
        with pytest.raises(BleakError):
            client._async_get_best_available_backend_and_device("manager")


@pytest.mark.parametrize(
    ("domain", "region"),
    [
        ({"mobileApiUrl": "https://a1.tuyaeu.com", "regionCode": "WE"}, "WE"),
        ({"mobileApiUrl": "https://a1-ueaz.tuyaus.com"}, "UE"),
        ({"mobileApiUrl": "https://a1.tuyaus.com"}, "AZ"),
    ],
)
async def test_token_names_the_region_of_the_account(world, domain, region):
    w = world
    w.servers.domain = domain
    await add_entry(w)
    assert (await manager_of(w).cloud.pairing_token("77", None)).value.startswith(f"{region}tok")


async def test_failure_leaves_the_steps_in_the_log(world, caplog):
    w = world
    await add_entry(w)
    await remove(w)
    with patch.object(w.servers, "activate"), patch.object(m, "RETRY_AFTER", (300,)):
        await reset_and_wait(w)
    steps = next(r.getMessage() for r in caplog.records if "Steps taken to add Feeder" in r.getMessage())
    assert "region UE" in steps and "connected; protocol" in steps and "sent WiFi details with 0x801b" in steps
    assert not [x for x in ("pass word", "Home", "s3cr", "tok0", UUID) if x in steps]


async def test_home_assistant_log_helps_without_secrets(world, caplog):
    w = world
    caplog.set_level("DEBUG", logger="custom_components.tuya_repair")
    w.servers.old_versions = True
    await add_entry(w)
    await remove(w)
    await reset_and_wait(w)
    ours = [r for r in caplog.records if r.name.startswith("custom_components.tuya_repair")]
    text = "\n".join(r.getMessage() for r in ours)
    assert "m.scene.rule.detail 3.0 failed: nope (code API_OR_API_VERSION_WRONG)" in text
    assert "m.scene.rule.save 1.0 returned" in text and "Steps taken to add Feeder: model" in text
    assert len([r for r in ours if r.levelname == "WARNING" and "rule.detail 3.0" in r.getMessage()]) == 1
    secrets = ("hunter", "pass word", "me@example.com", "ecode1", w.servers.sid, "s3cr", "tok0", UUID, "login1", "ssss")
    assert not [x for x in secrets if x in text]


async def test_log_can_be_cleared(world):
    w = world
    await add_entry(w)
    await remove(w)
    assert log(w) == ["Feeder was removed from Tuya."]
    assert (await act(w, "clear_log"))["success"]
    assert log(w) == []
    await w.hass.config_entries.async_reload(w.hass.config_entries.async_entries(c.DOMAIN)[0].entry_id)
    await w.hass.async_block_till_done(wait_background_tasks=True)
    assert log(w) == [] and manager_of(w).devices[UUID]["removed"]


async def test_report_has_scenes_but_no_secrets(world):
    w = world
    await add_entry(w)
    await remove(w)
    entry = w.hass.config_entries.async_entries(c.DOMAIN)[0]
    text = json.dumps(await async_get_config_entry_diagnostics(w.hass, entry))
    assert '"devDelMark": true' in text
    secrets = ("pass word", '"Home"', "user1", "me@example.com", "ecode1", w.servers.sid)
    assert not [x for x in secrets if x in text]


@pytest.mark.parametrize("version", [1, 2])
async def test_earlier_versions_keep_their_settings(world, version):
    w = world
    data = {"tuya_entry": w.tuya.entry_id, **WIFI, "repair_scenes": True, "allow_plaintext": False}
    if version == 1:
        data |= {"style": "m/", "uid": "user1", "tuya_id": OLD, "uuid": UUID, "auto": True}
    old = MockConfigEntry(domain=c.DOMAIN, version=version, unique_id="x", data=data, options={"excluded": ["a"]})
    old.add_to_hass(w.hass)
    assert await w.hass.config_entries.async_setup(old.entry_id)
    await w.hass.async_block_till_done(wait_background_tasks=True)
    assert old.version == 4 and old.data == {
        "account": None, **WIFI, "repair_scenes": True, "allow_plaintext": False, "excluded": ["a"]}
    assert (await act(w, "sign_in", **SIGN_IN))["success"]
    assert len(manager_of(w).devices) == 2
