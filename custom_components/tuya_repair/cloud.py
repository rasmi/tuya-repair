"""The Smart Life account: its devices, pairing tokens and routines.

Uses the same requests as the Smart Life app.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid as uuid_lib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from tuya_mobile.client import _decrypt, _encrypt, canonical_string
from tuya_mobile.password_client import _normalized_mobile, _rsa_encrypt_password
from tuya_mobile.profiles import TuyaMobileApp, get_mobile_app_profile
from tuya_mobile.signer import PurePythonTuyaSigner

_LOGGER = logging.getLogger(__name__)

TIMEOUT = aiohttp.ClientTimeout(total=20)
SERVERS = {
    "us": "https://a1.tuyaus.com/api.json",
    "eu": "https://a1.tuyaeu.com/api.json",
    "cn": "https://a1.tuyacn.com/api.json",
    "in": "https://a1.tuyain.com/api.json",
}
# What a pairing token starts with, by server.
# Only for when Tuya leaves the region out. The more specific hosts come first.
REGIONS = {"ueaz": "UE", "weaz": "WE", "tuyaus": "AZ", "tuyaeu": "EU", "tuyacn": "AY", "tuyain": "IN"}
SIGNED_OUT = ("USER_SESSION_INVALID", "USER_SESSION_LOSS", "USER_SESSION_EXPIRED", "SESSION_INVALID")
# Fields that describe a routine. The rest of what Tuya returns is its own bookkeeping.
# What the Smart Life app sends when it saves a routine. Saving replaces the whole routine.
ROUTINE_FIELDS = (
    *("id", "name", "ownerId", "ruleGenre", "enabled", "matchType", "subMatchType"),
    *("preConditions", "conditions", "statusConditions", "actions"),
    *("coverIcon", "displayColor", "arrowIconUrl", "stickyOnTop", "roomIds", "categorys", "commonField"),
    *("boundForPanel", "boundForWiFiPanel", "panelType", "linkageType", "localLinkage", "newLocalScene"),
    *("gwId", "deviceIds", "hasTimer", "disableTime", "ruleSource", "validateDevice", "fullData"),
)
ACTION_FIELDS = (
    *("id", "ruleId", "entityId", "actionExecutor", "executorProperty", "extraProperty", "relationGroup"),
    *("entityName", "devDelMark", "devOnline", "actionDisplay", "actionDisplayNew", "i18nTime"),
    *("productId", "productPic", "pid", "uiid", "uiInfo", "androidUiInfo"),
    *("devIcon", "deleteDevIcon", "defaultIconUrl"),
)
CONDITION_FIELDS = (
    *("id", "ruleId", "entityId", "entityType", "entitySubIds", "expr", "extraInfo", "condType", "duration"),
    *("entityName", "entityNameV2", "devDelMark", "exprDisplay"),
    *("productId", "productPic", "iconUrl", "deleteDevIcon", "defaultIconUrl"),
)
SCENE, AUTOMATION = 1, 2  # ruleGenre
IS_ROOM, IS_DEVICE = 4, 6  # how Tuya numbers them
DEVICE_CARD, CARD_STYLE, CARD_VERSION = 7, 2, 55  # the app's home page
POLL_EVERY = 5
# Why Tuya refuses a device that reached it.
REFUSALS = {
    "DEVICE_ALREADY_BIND": "it is still on another Smart Life account. Remove it there first",
    "GUEST_NOT_SUPPORT_STRONG_BIND": "guest accounts cannot add it",
    "APP_PRODUCT_UNSUPPORT": "Smart Life does not support this model",
    "APP_UUID_UNSUPPORT": "Smart Life does not support this device",
}


class CloudError(Exception):
    """Tuya refused a request, or did not answer."""

    def __init__(self, code: str, message: str) -> None:
        """Keep the code so callers can react to it."""
        super().__init__(f"{message} (code {code})")
        self.code, self.message = code, message


class SignedOutError(CloudError):
    """The sign-in is missing or has ended."""

    def __init__(self) -> None:
        """Nothing more to say."""
        super().__init__("signed_out", "Not signed in to Smart Life")


@dataclass(frozen=True)
class PairingToken:
    """A one-time permission for a device to join an account."""

    value: str = field(repr=False)
    auth_key: bytes | None = field(default=None, repr=False)
    auth_random: bytes | None = field(default=None, repr=False)
    short: str = field(default="", repr=False)  # how Tuya names it when asked who used it
    home_id: str | None = None  # where the device goes


@dataclass(frozen=True)
class Device:
    """A device on the account."""

    id: str
    uuid: str
    name: str
    product_id: str
    home_id: str | None
    codes: list[str]  # its function numbers
    sub: bool  # joins through a hub
    online: bool
    active_time: int


@dataclass(frozen=True)
class Room:
    """A room in a home."""

    id: str
    name: str
    home_id: str
    devices: set[str]  # their IDs


class TuyaCloud:
    """One Smart Life account."""

    def __init__(
        self, hass: HomeAssistant, account: dict[str, Any] | None, signed_out: Callable[[], None]
    ) -> None:
        """Continue an earlier sign-in, if there is one."""
        self._hass, self.account, self._on_signed_out = hass, account, signed_out
        self._refusals: dict[str, str] = {}
        self._profile = p = get_mobile_app_profile(TuyaMobileApp.SMART_LIFE)
        self._signer = PurePythonTuyaSigner(p.app_id, p.app_secret, p.cert_sha256_hex, p.app_key, p.package)

    @property
    def signed_in(self) -> bool:
        """Whether there is a sign-in to use."""
        return bool(self.account and self.account.get("sid"))

    async def _send(
        self, account: dict[str, Any], action: str, version: str, payload: dict[str, Any], home_id: str | None
    ) -> Any:
        """Send one request and note in Home Assistant's log how it went."""
        name = f"{action} {version}"
        try:
            result = await self._request(account, action, version, payload, home_id)
        except CloudError as err:
            repeated = self._refusals.get(name) == str(err)
            self._refusals[name] = str(err)
            _LOGGER.log(logging.DEBUG if repeated else logging.WARNING, "%s failed: %s", name, err)
            raise
        self._refusals.pop(name, None)
        _LOGGER.debug("%s returned %s", name, _shape(result))
        return result

    async def _request(
        self, account: dict[str, Any], action: str, version: str, payload: dict[str, Any], home_id: str | None
    ) -> Any:
        """Send one request the way the app does. Returns its result."""
        profile, request_id = self._profile, str(uuid_lib.uuid4())
        key = self._signer.derive_key(request_id, account.get("ecode"))
        form = {
            "a": action,
            "v": version,
            "clientId": profile.app_id,
            "os": "Android",
            "osSystem": profile.os_system,
            "platform": profile.platform,
            "appVersion": profile.app_version,
            "appRnVersion": profile.app_rn_version,
            "sdkVersion": profile.sdk_version,
            "deviceCoreVersion": profile.device_core_version,
            "channel": profile.channel,
            "ttid": profile.ttid,
            "et": profile.et,
            "lang": "en",
            "timeZoneId": self._hass.config.time_zone,
            "cp": "gzip",
            "nd": "1",
            "chKey": self._signer.channel_key(),
            "deviceId": profile.stable_device_id(account["username"]),
            "time": str(int(time.time())),
            "requestId": request_id,
            "postData": _encrypt(key, payload),
        }
        if account.get("sid"):
            form["sid"] = account["sid"]
        if home_id:
            form["gid"] = home_id
        form["sign"] = self._signer.sign(canonical_string(form))
        try:
            async with async_get_clientsession(self._hass).post(
                account["server"], data=form, timeout=TIMEOUT
            ) as response:
                answer = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise CloudError("network", f"could not reach Tuya: {type(err).__name__}") from err
        if isinstance(answer, dict) and isinstance(answer.get("result"), str):
            try:
                answer = _decrypt(key, answer["result"])
            except Exception as err:
                raise CloudError("unreadable", "Tuya's answer could not be read") from err
        if not isinstance(answer, dict):
            raise CloudError("unreadable", "Tuya's answer could not be read")
        if answer.get("success") is False or answer.get("errorCode"):
            code = str(answer.get("errorCode") or "unknown")
            raise CloudError(code, str(answer.get("errorMsg") or "Tuya gave no reason"))
        return answer.get("result")

    async def _call(
        self, action: str, version: str, payload: dict[str, Any], home_id: str | None = None
    ) -> Any:
        if not self.signed_in:
            raise SignedOutError
        assert self.account
        account = self.account
        try:
            return await self._send(account, action, version, payload, home_id)
        except CloudError as err:
            if err.code not in SIGNED_OUT:
                raise
            if self.account is account:
                self.account = {"username": account["username"], "country_code": account["country_code"]}
                self._on_signed_out()
            raise SignedOutError from err

    async def _first_of(self, home_id: str | None, *requests: tuple[str, str, dict[str, Any]]) -> Any:
        """The answer to the first request Tuya accepts. Newer versions come first."""
        refusal: CloudError | None = None
        for request in requests:
            try:
                return await self._call(*request, home_id)
            except SignedOutError:
                raise
            except CloudError as err:
                if err.code == "network":
                    raise
                refusal = refusal or err
        assert refusal
        raise refusal

    # Signing in

    async def sign_in(self, country_code: str, username: str, password: str, server: str | None) -> None:
        """Sign in. The password is used once and not kept."""
        country_code, username = country_code.strip().lstrip("+"), username.strip()
        account = {
            "username": username,
            "country_code": country_code,
            "server": SERVERS[server or _server_for(country_code)],
        }
        token = await self._send(
            account,
            "thing.m.user.username.token.get",
            "2.0",
            {"countryCode": country_code, "username": username, "isUid": False},
            None,
        )
        try:
            login = {
                "countryCode": country_code,
                "passwd": _rsa_encrypt_password(password, token),
                "options": '{"group":1,"mfaCode":""}',
                "token": str(token["token"]),
                "ifencrypt": 1,
            }
        except Exception as err:
            raise CloudError("unreadable", "Tuya's answer could not be read") from err
        if "@" in username:
            request = ("thing.m.user.email.password.login", "3.0", login | {"email": username})
        else:
            try:
                login["mobile"] = _normalized_mobile(username, country_code)
            except Exception as err:
                raise CloudError("invalid", "Enter an email address or phone number") from err
            request = ("thing.m.user.mobile.passwd.login", "4.0", login)
        result = await self._send(account, *request, None)
        if not isinstance(result, dict) or not (result.get("sid") and result.get("ecode")):
            raise CloudError("unreadable", "Tuya did not complete the sign-in")
        domain = result.get("domain") or {}
        if url := domain.get("mobileApiUrl"):
            account["server"] = url.rstrip("/") + "/api.json"
        region = str(domain.get("regionCode") or "")
        account["region"] = region if len(region) == 2 else _region_of(account["server"])
        _LOGGER.info("Account region %s (given by Tuya: %s)", account["region"], region or "no")
        self.account = account | {key: str(result.get(key) or "") for key in ("sid", "ecode", "uid")}

    @property
    def region(self) -> str:
        """The part of a pairing token that tells a device which Tuya servers to use."""
        return (self.account or {}).get("region", "")

    @callback
    def sign_out(self) -> None:
        """Forget the sign-in."""
        self.account = None

    # Devices

    async def homes(self) -> list[str]:
        """IDs of the account's homes."""
        rows = _rows(await self._call("m.life.home.space.list", "1.0", {}))
        ids = [next((r[k] for k in ("gid", "groupId", "homeId", "id") if r.get(k)), None) for r in rows]
        return [str(i) for i in ids if i]

    async def devices(self) -> list[Device]:
        """Every device in every home."""
        found: list[Device] = []
        for home_id in await self.homes():
            listed = await self._call("m.life.my.group.device.list", "2.2", {"gid": int(home_id)}, home_id)
            found += [_device(raw, home_id) for raw in _rows(listed) if raw.get("devId")]
        return found

    async def rooms(self) -> list[Room]:
        """Every room in every home."""
        return [
            Room(
                id=str(row["id"]),
                name=str(row.get("name") or ""),
                home_id=home_id,
                devices={str(d.get("id")) for d in _rows(row.get("ids")) if d.get("type") == IS_DEVICE},
            )
            for home_id in await self.homes()
            for row in _rows(await self._call("thing.m.room.list", "3.0", {"gid": int(home_id)}))
            if row.get("id")
        ]

    async def rename(self, device_id: str, name: str) -> None:
        """Give a device a name."""
        await self._call("thing.m.device.name.update", "1.0", {"devId": device_id, "name": name})

    async def put_in_room(self, device_id: str, room_id: str) -> None:
        """Put a device in a room."""
        body = {"bizId": device_id, "bizType": IS_DEVICE, "parentId": int(room_id), "parentType": IS_ROOM}
        await self._call("thing.m.device.relation.save", "1.0", body)

    async def favorites(self) -> dict[str, int]:
        """The devices on the app's home page, with the size of their cards."""
        found: dict[str, int] = {}
        for home_id in await self.homes():
            home = int(home_id)
            query = {
                "gid": home,
                "cardTypes": "diyHome",
                "weatherInfo": json.dumps({"gid": home, "lat": "", "lon": ""}),
                "cloudApiVersion": CARD_VERSION,
                "isGray": False,
            }
            listed = await self._call("m.life.app.home.page.card.list", "2.9", query, home_id)
            cards = _rows(listed.get("list") if isinstance(listed, dict) else listed)
            found |= {
                str(card["cardContentId"]): int(card.get("cardStyle") or CARD_STYLE)
                for card in cards
                if card.get("cardType") == DEVICE_CARD and card.get("cardContentId")
            }
        return found

    async def add_favorite(self, device_id: str, home_id: str, style: int) -> None:
        """Show a device on the app's home page."""
        card = {
            "cardType": DEVICE_CARD,
            "cardStyle": style,
            "cardContentId": device_id,
            "cardId": 0,
            "sortNum": 0,
        }
        body = {
            "spaceId": int(home_id),
            "cardAdds": json.dumps([card]),
            "cloudApiVersion": CARD_VERSION,
            "isGray": False,
        }
        added = await self._call("m.life.app.home.page.card.add", "1.4", body, home_id)
        if isinstance(added, dict) and added.get("processSuccess") is False:
            raise CloudError("refused", "Tuya did not accept it")

    async def pairing_token(
        self, home_id: str | None, uuid: str | None, secure: bool = True, by_mac: bool = False
    ) -> PairingToken:
        """Ask for a token, with the device's Bluetooth key for its security generation."""
        now = datetime.now(ZoneInfo(self._hass.config.time_zone)).strftime("%z")
        body = {"timeZone": f"{now[:3]}:{now[3:]}"}
        action = "thing.m.device.token.create"
        # The app uses the first one. The last one ignores the home.
        token = await self._first_of(
            home_id, ("s.m.gw.token.create", "1.0", body), (action, "1.0", body), (action, "2.0", body)
        )
        value, short = _token(token, self.region)
        extra: Any = None
        if uuid:
            named = {"uuid": "", "mac": uuid} if by_mac else {"uuid": uuid, "mac": ""}
            action, version = (
                ("m.thing.device.auth.key.get", "3.0") if secure else ("thing.m.device.auth.key.get", "2.0")
            )
            try:
                extra = await self._call(action, version, named, home_id)
            except SignedOutError:
                raise
            except CloudError as err:
                if err.code == "network":
                    raise
        extra = extra if isinstance(extra, dict) else {}
        if code := extra.get("errorCode"):
            raise CloudError(str(code), str(extra.get("errorMsg") or "Tuya will not add this device"))
        return PairingToken(
            value=value,
            auth_key=_hex16(extra.get("encryptedAuthKey") or extra.get("authKey")),
            auth_random=_hex16(extra.get("random")),
            short=short,
            home_id=home_id,
        )

    async def security_settings(self, level: int) -> dict[str, Any]:
        """What a device of this security level needs to register with Tuya."""
        found = await self._call("thing.m.device.security.config", "1.0", {"securityLevel": level})
        if isinstance(found, str):
            try:
                found = json.loads(found)
            except ValueError:
                found = None
        if not isinstance(found, dict):
            raise CloudError("unexpected", "Tuya sent no security settings")
        return found

    async def _joined_with(self, token: PairingToken) -> tuple[set[str], list[dict[str, Any]]]:
        """IDs of the devices added with a token, and the devices Tuya refused."""
        found = await self._call("thing.m.device.list.token", "5.0", {"token": token.short})
        found = found if isinstance(found, dict) else {}
        added = {str(row.get("id") or row.get("devId") or "") for row in _rows(found.get("successDevices"))}
        return added - {""}, _rows(found.get("errorDevices"))

    async def _put_in_home(self, device_id: str, home_id: str) -> None:
        """Show a device in a home. Tuya can add one to the account without a home."""
        body = {"devId": device_id, "groupId": int(home_id)}
        await self._call("thing.m.device.user.group.bind", "1.0", body)
        _LOGGER.info("Put the device in the home")

    async def wait_for_device(
        self,
        timeout: float,
        token: PairingToken,
        uuid: str | None,
        before: set[str],
    ) -> Device:
        """Wait until the device is on the account again."""
        started = time.time() - 120  # allows for a clock that is a little off
        deadline = time.monotonic() + timeout
        problem = CloudError("timeout", "it got the WiFi details but did not come online")
        noted = ""
        homeless: set[str] = set()  # added, but in no home when last checked
        moved: set[str] = set()
        while True:
            joined: set[str] = set()
            refused: list[dict[str, Any]] = []
            try:
                joined, refused = await self._joined_with(token)
            except SignedOutError:
                raise
            except CloudError:
                pass  # the device list below shows it too
            codes = ", ".join(str(row.get("errorCode")) for row in refused)
            answer = f"{len(joined)} added, {len(refused)} refused" + (f" ({codes})" if codes else "")
            if answer != noted and (joined or refused):
                noted = answer
                _LOGGER.info("Tuya's answer about the device: %s", answer)
            if refused and not joined:
                row = refused[0]
                reason = (
                    REFUSALS.get(str(row.get("errorCode"))) or row.get("errorMsg") or "Tuya gave no reason"
                )
                problem = CloudError(str(row.get("errorCode") or "refused"), f"Tuya refused it: {reason}")
                if row.get("relyCloud"):  # final, as in the app
                    raise problem
            try:
                for device in await self.devices():
                    ours = device.uuid == uuid if uuid else device.id not in before
                    new = device.id not in before or device.active_time >= started
                    if device.id in joined or (ours and new):
                        return device
                # Tuya gets a moment to do this by itself.
                if token.home_id and (stuck := (joined & homeless) - moved):
                    moved |= stuck
                    for device_id in stuck:
                        await self._put_in_home(device_id, token.home_id)
                    continue
                homeless = joined
            except SignedOutError:
                raise
            except CloudError:
                pass  # it may well have joined, so one bad reply is no reason to give up
            if time.monotonic() >= deadline:
                if joined:
                    raise CloudError("no_home", "Tuya added it, but it does not show up in your home")
                raise problem
            await asyncio.sleep(POLL_EVERY)

    # Routines

    async def scene_list(self) -> list[dict[str, Any]]:
        """Every automation and tap-to-run scene, possibly without details."""
        found: dict[str, dict[str, Any]] = {}
        for home_id in await self.homes():
            query = {"gid": int(home_id), "filterNewGeofence": False, "filterStruct": False}
            listed = await self._first_of(
                home_id,
                ("m.scene.rule.simple.query", "1.0", {"params": query}),
                ("thing.m.linkage.rule.query", "1.0", {"gid": int(home_id)}),
            )
            found |= {str(r["id"]): {**r, "gid": home_id} for r in _rows(listed) if r.get("id")}
        return list(found.values())

    async def scenes(self) -> list[dict[str, Any]]:
        """Every routine, in full."""
        return [await self.scene(item) for item in await self.scene_list()]

    async def scene(self, item: dict[str, Any]) -> dict[str, Any]:
        """One routine, in full."""
        home_id, rule_id = item["gid"], item["id"]
        query = {"gid": int(home_id), "homeModel": True, "ruleGenre": genre(item), "ruleId": rule_id}
        rule = await self._first_of(
            home_id,
            ("m.scene.rule.detail", "3.0", {"ruleDetailQuery": json.dumps(query)}),
            ("thing.m.linkage.rule.detail.find", "2.0", {"gid": int(home_id), "ruleId": rule_id}),
        )
        # Saving a routine replaces all of it, so an incomplete one must never be used.
        if not isinstance(rule, dict) or not isinstance(rule.get("actions"), list):
            raise CloudError("incomplete", "Tuya did not return the whole routine")
        return {**rule, "id": rule_id, "gid": home_id, "ruleGenre": genre({**item, **rule})}

    async def save_scene(self, rule: dict[str, Any]) -> str:
        """Replace a routine. Returns its ID, which Tuya may change."""
        if not rule.get("actions"):
            raise CloudError("incomplete", "the routine has no actions to save")
        body = _only(ROUTINE_FIELDS, rule)
        body["actions"] = [_only(ACTION_FIELDS, part) for part in rule["actions"]]
        for key in ("conditions", "statusConditions"):
            if body.get(key):
                body[key] = [_only(CONDITION_FIELDS, part) for part in body[key]]
        if rule["ruleGenre"] == SCENE:
            body.pop("conditions", None)
            body["enabled"] = True
        body |= {key: body.get(key) or 1 for key in ("matchType", "subMatchType")}
        body["needCleanGidSid"] = False
        saved = await self._call(
            "m.scene.rule.save", "1.0", {"gid": int(rule["gid"]), "id": rule["id"], "ruleExpr": body}
        )
        return str((saved.get("ruleId") if isinstance(saved, dict) else None) or rule["id"])

    async def set_scene_enabled(self, rule_id: str, enabled: bool) -> None:
        """Switch an automation on or off."""
        action = f"thing.m.linkage.rule.{'enable' if enabled else 'disable'}"
        await self._call(action, "1.0", {"ruleId": rule_id})


def _only(fields: tuple[str, ...], part: dict[str, Any]) -> dict[str, Any]:
    return {key: part[key] for key in fields if part.get(key) is not None}


def _shape(value: Any) -> str:
    """What an answer looks like, without its contents."""
    if isinstance(value, dict):
        return f"fields {sorted(value)}"
    if isinstance(value, list):
        return f"{len(value)} entries" + (f", {_shape(value[0])}" if value else "")
    return type(value).__name__


def genre(rule: dict[str, Any]) -> int:
    """Whether a routine is a tap-to-run scene or an automation."""
    return rule.get("ruleGenre") or (AUTOMATION if rule.get("conditions") else SCENE)


def _server_for(country_code: str) -> str:
    if country_code in ("86", "91"):
        return {"86": "cn", "91": "in"}[country_code]
    return "eu" if country_code[:1] in ("2", "3", "4", "7", "9") else "us"


def _rows(result: Any) -> list[dict[str, Any]]:
    """The entries of a list, whether Tuya sent it bare or wrapped."""
    if isinstance(result, dict):
        result = [row for value in result.values() if isinstance(value, list) for row in value]
    return [row for row in result or [] if isinstance(row, dict)]


def _device(raw: dict[str, Any], home_id: str) -> Device:
    dps = raw.get("dps") or (raw.get("dataPointInfo") or {}).get("dps") or {}
    return Device(
        id=str(raw["devId"]),
        uuid=raw.get("uuid") or str(raw["devId"]),
        name=raw.get("name") or "Tuya device",
        product_id=raw.get("productId") or "",
        home_id=home_id,
        codes=sorted(str(code) for code in dps),
        sub=bool(raw.get("nodeId")),
        online=bool(next((raw[k] for k in ("isOnline", "cloudOnline") if raw.get(k) is not None), False)),
        active_time=int(raw.get("activeTime") or 0),
    )


def _region_of(server: str) -> str:
    return next((region for host, region in REGIONS.items() if host in server), "AZ")


def _token(raw: Any, region: str) -> tuple[str, str]:
    """The token a device needs, and the part of it Tuya looks it up by."""
    if isinstance(raw, dict) and raw.get("token") and raw.get("secret"):
        token, secret, given = raw["token"], raw["secret"], raw.get("region")
        _LOGGER.info(
            "Pairing token: %d characters, secret %d, its region %s, account region %s",
            len(token),
            len(secret),
            given,
            region,
        )
        # The app uses the account's region, whatever comes with the token.
        return f"{region or given}{token}{secret}", token
    text = raw.get("token") if isinstance(raw, dict) else raw
    if isinstance(text, str) and len(text) > 10:  # region, token and secret in one
        return text, text[2:10]
    raise CloudError("unreadable", "Tuya did not return a pairing token")


def _hex16(value: Any) -> bytes | None:
    try:
        raw = bytes.fromhex(value)
    except (TypeError, ValueError):
        return None
    return raw if len(raw) == 16 else None
