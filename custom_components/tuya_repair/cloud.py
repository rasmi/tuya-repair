"""The few Tuya cloud calls needed to put a device back on its account."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from typing import Any

from aiohttp import ClientError, ClientSession

SCENES = "/v2.0/cloud/scene/rule"
EXPIRED = (28841002, 28841004)
EXPLAIN = {
    1004: "the Access Secret is wrong",
    1106: "Tuya refused permission: wrong region, or this Smart Life account is not linked to the project",
    2007: "the project only allows certain IP addresses",
    2009: "the Access ID is wrong",
    28841002: "the project's free trial has expired and needs renewing",
    28841004: "the project's free quota is used up",
    28841105: "the project has not been given access to this API",
}


class CloudError(Exception):
    """Tuya refused a request."""

    def __init__(self, code: int | str, message: str) -> None:
        """Keep the code so callers can react to it."""
        super().__init__(f"{EXPLAIN.get(code, message) if isinstance(code, int) else message} (code {code})")
        self.code = code


@dataclass(frozen=True)
class PairingToken:
    """A one-time permission for a device to join an account."""

    value: str = field(repr=False)
    lookup: str = field(repr=False)
    auth_key: bytes | None = field(default=None, repr=False)
    auth_random: bytes | None = field(default=None, repr=False)


class TuyaCloud:
    """A signed client for Tuya's documented developer API."""

    def __init__(self, session: ClientSession, base: str, access_id: str, secret: str) -> None:
        """Create the client."""
        self._session, self._base = session, base
        self._id, self._secret = access_id, secret
        self._token = ""
        self._expires = 0.0

    async def _send(self, method: str, path: str, body: Any, token: str) -> Any:
        raw = (
            json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode() if body is not None else b""
        )
        now = str(int(time.time() * 1000))
        text = f"{self._id}{token}{now}{method}\n{hashlib.sha256(raw).hexdigest()}\n\n{path}"
        headers = {
            "client_id": self._id,
            "t": now,
            "sign_method": "HMAC-SHA256",
            "sign": hmac.new(self._secret.encode(), text.encode(), hashlib.sha256).hexdigest().upper(),
            "Content-Type": "application/json",
        }
        if token:
            headers["access_token"] = token
        try:
            async with (
                asyncio.timeout(20),
                self._session.request(method, self._base + path, data=raw or None, headers=headers) as resp,
            ):
                answer = await resp.json(content_type=None)
        except (ClientError, TimeoutError, ValueError) as err:
            raise CloudError("network", f"could not reach Tuya: {err or type(err).__name__}") from err
        if not isinstance(answer, dict) or not answer.get("success"):
            answer = answer if isinstance(answer, dict) else {}
            raise CloudError(answer.get("code", "unknown"), str(answer.get("msg", "no reason given")))
        return answer.get("result")

    async def call(self, method: str, path: str, body: Any = None) -> Any:
        """Make a request, signing in first when needed."""
        for retry in (False, True):
            if retry or time.monotonic() >= self._expires:
                result = await self._send("GET", "/v1.0/token?grant_type=1", None, "")
                self._token = result["access_token"]
                self._expires = time.monotonic() + result["expire_time"] - 60
            try:
                return await self._send(method, path, body, self._token)
            except CloudError as err:
                if retry or err.code not in (1010, 1011):  # sign-in expired early
                    raise
        raise AssertionError

    async def device(self, device_id: str) -> dict[str, Any]:
        """Details of a device that is on the account."""
        return await self.call("GET", f"/v1.0/devices/{device_id}")

    async def pairing_token(
        self, uid: str, home_id: str | None, time_zone: str, uuid: str | None
    ) -> PairingToken:
        """Ask for a token, with the Bluetooth key when Tuya will give one."""
        body: dict[str, Any] = {"uid": uid, "time_zone_id": time_zone}
        if home_id:
            body["home_id"] = home_id
        result = None
        if uuid:
            try:
                result = await self.call(
                    "POST",
                    "/v1.0/device/paring/token",
                    {**body, "paring_type": "BLE", "extension": {"uuid": uuid}},
                )
            except CloudError as err:
                if err.code == "network" or err.code in EXPIRED:
                    raise
        if result is None:
            result = await self.call("POST", "/v1.0/device/paring/token", {**body, "paring_type": "EZ"})
        extra = result.get("extension") or {}
        return PairingToken(
            value=result["region"] + result["token"] + result["secret"],
            lookup=result["token"],
            auth_key=_hex16(extra.get("encrypt_key")),
            auth_random=_hex16(extra.get("random")),
        )

    async def wait_for_device(
        self, token: PairingToken, timeout: float, interval: float = 3, uuid: str | None = None
    ) -> str:
        """Wait until the device has joined the account. Returns its ID."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                result = await self.call("GET", f"/v1.0/device/paring/tokens/{token.lookup}") or {}
            except CloudError as err:
                # The device may well have joined, so one bad reply is no reason to give up.
                if err.code in EXPIRED or time.monotonic() >= deadline:
                    raise
                result = {}
            if joined := result.get("success"):
                return joined[0]["device_id"]
            if failed := result.get("failed"):
                raise CloudError(
                    failed[0].get("code", "unknown"), str(failed[0].get("msg", "device rejected"))
                )
            if time.monotonic() >= deadline:
                raise CloudError(
                    "timeout", "the device did not come online; check the WiFi name and password"
                )
            await asyncio.sleep(interval)

    async def find_device(self, uid: str, uuid: str) -> str | None:
        """The current ID of a device, from the hardware ID that never changes."""
        devices = await self.call("GET", f"/v1.0/users/{uid}/devices")
        return next((d["id"] for d in devices or [] if d.get("uuid") == uuid), None)

    async def scene_list(self, home_id: str) -> list[dict[str, Any]]:
        """Every automation and tap-to-run scene in the home, without details."""
        found: dict[str, dict[str, Any]] = {}
        for kind in ("automation", "scene"):
            for page in range(1, 11):
                result = await self.call(
                    "GET", f"{SCENES}?page_no={page}&page_size=50&space_id={home_id}&type={kind}"
                )
                found |= {item["id"]: item for item in (result or {}).get("list") or []}
                if not (result or {}).get("has_more"):
                    break
        return list(found.values())

    async def scenes(self, home_id: str) -> list[dict[str, Any]]:
        """Every routine in the home, in full."""
        return [await self.scene(item["id"]) for item in await self.scene_list(home_id)]

    async def scene(self, rule_id: str) -> dict[str, Any]:
        """One routine."""
        rule = await self.call("GET", f"{SCENES}/{rule_id}")
        if not isinstance(rule, dict):
            raise CloudError("unknown", "Tuya returned no details for it")
        return rule

    async def create_scene(self, rule: dict[str, Any]) -> str:
        """Create a routine. Returns its ID."""
        return (await self.call("POST", SCENES, _scene_body(rule)))["id"]

    async def update_scene(self, rule: dict[str, Any]) -> None:
        """Replace a routine."""
        await self.call("PUT", f"{SCENES}/{rule['id']}", _scene_body(rule))

    async def set_scene_enabled(self, rule: dict[str, Any], enabled: bool) -> None:
        """Switch an automation on or off."""
        await self.call("PUT", f"{SCENES}/state", {"ids": rule["id"], "is_enable": enabled})

    async def delete_scene(self, home_id: str, rule_id: str) -> None:
        """Delete a routine."""
        await self.call("DELETE", f"{SCENES}?ids={rule_id}&space_id={home_id}")


def _scene_body(rule: dict[str, Any]) -> dict[str, Any]:
    fields = ("space_id", "name", "type", "decision_expr", "conditions", "actions", "effective_time")
    return {key: rule[key] for key in fields if rule.get(key)}


def _hex16(value: Any) -> bytes | None:
    try:
        raw = bytes.fromhex(value)
    except (TypeError, ValueError):
        return None
    return raw if len(raw) == 16 else None
