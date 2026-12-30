"""Hands WiFi details and a pairing token to a reset Tuya device over Bluetooth."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from bleak import BleakClient
from bleak.exc import BleakError

from . import protocol as p
from .cloud import PairingToken

_LOGGER = logging.getLogger(__name__)

REPLY_TIMEOUT = 5.0
PLAIN_TIMEOUT = 1.0
HOLD_TIME = 120.0

type Connect = Callable[[Callable[[BleakClient], None]], Awaitable[BleakClient]]
type Security = Callable[[int], Awaitable[dict]]

# What a device reports when it cannot join. 0 and 9 mean success.
PROBLEMS = {
    1: "the device could not read the WiFi details",
    2: "the device could not find the WiFi network",
    3: "the WiFi password is wrong",
    4: "the device could not connect to the router",
    5: "the router gave the device no address",
    6: "the device joined WiFi but has no internet",
    7: "the device could not find Tuya's servers",
    8: "the device reached Tuya but was not added",
}


class SetupError(Exception):
    """The device could not be set up over Bluetooth."""


class _NoAnswer(SetupError):
    """The device ignored the opening message."""


class _Link:
    def __init__(self, session: p.Session, steps: list[str]) -> None:
        self.session, self.steps = session, steps
        self.client: BleakClient | None = None
        self.closed = asyncio.Event()
        self.failed = asyncio.Event()
        self.problem = ""
        self.replies: asyncio.Queue[p.Message] = asyncio.Queue()
        self.acks: set[asyncio.Task[None]] = set()

    def on_disconnect(self, _client: BleakClient) -> None:
        self.steps.append("disconnected")
        self.closed.set()

    def on_notify(self, _char: object, data: bytearray) -> None:
        try:
            message = self.session.feed(bytes(data))
        except p.ProtocolError as err:
            self.steps.append(f"unreadable reply ({err})")
            return
        if not message:
            return
        if message.command != p.CMD_DEVICE_INFO:  # that one holds a key
            self.steps.append(f"device sent {message.command:#06x}: {message.data[:8].hex()}")
        if message.command == p.CMD_NET_RESULT:
            ack = asyncio.create_task(self._acknowledge(message))
            self.acks.add(ack)
            ack.add_done_callback(self.acks.discard)
        code = p.net_result(message)
        if code is not None and 0 < code < 255 and code != 9 and not self.problem:
            self.steps.append(f"device reported code {code}")
            self.problem = PROBLEMS.get(code, f"the device could not join WiFi (code {code})")
            self.failed.set()
        self.replies.put_nowait(message)

    async def _acknowledge(self, message: p.Message) -> None:
        try:
            await self.send(message.command, b"\0", message.mode)
        except (BleakError, TimeoutError):
            pass  # it often hangs up right after reporting

    async def start(self) -> None:
        assert self.client
        for write, notify in p.CHARACTERISTICS:
            if self.client.services.get_characteristic(write):
                self._write = write
                await self.client.start_notify(notify, self.on_notify)
                return
        raise SetupError("the device has no Tuya setup service")

    async def send(self, command: int, data: bytes, mode: int) -> None:
        assert self.client
        _LOGGER.debug("Sending command %#06x, mode %d", command, mode)
        for packet in self.session.encode(command, data, mode):
            await self.client.write_gatt_char(self._write, packet, response=False)
            await asyncio.sleep(0.02)

    async def request(
        self, command: int, data: bytes, mode: int, timeout: float | None = None
    ) -> p.Message | None:
        """Send, then return the matching reply, or None if there is none."""
        await self.send(command, data, mode)
        try:
            async with asyncio.timeout(timeout or REPLY_TIMEOUT):
                while True:
                    message = await self.replies.get()
                    if message.command == command:
                        return message
        except TimeoutError:
            return None


async def async_send_wifi[T](
    connect: Connect,
    token: PairingToken,
    ssid: str,
    password: str,
    uuid: str | None,
    allow_plaintext: bool,
    secure: bool,
    security: Security,
    wait: Callable[[str], Awaitable[T]],
    steps: list[str],
) -> T:
    """Set the device up, and stay connected while waiting for it to come online."""
    if token.auth_key and token.auth_random and uuid:
        session = p.Session(token.auth_key, token.auth_random, secure)
        try:
            return await _attempt(
                connect, session, token.value, ssid, password, uuid, secure, security, wait, steps
            )
        except _NoAnswer:
            if not allow_plaintext:
                raise
            steps.append("no answer to the encrypted handshake")
    elif not allow_plaintext:
        raise SetupError("Tuya sent no Bluetooth key and the unencrypted fallback is off")
    return await _attempt(
        connect, p.Session(), token.value, ssid, password, uuid, secure, security, wait, steps
    )


async def _attempt[T](
    connect: Connect,
    session: p.Session,
    token: str,
    ssid: str,
    password: str,
    uuid: str | None,
    secure: bool,
    security: Security,
    wait: Callable[[str], Awaitable[T]],
    steps: list[str],
) -> T:
    encrypted = session.auth_mode != p.MODE_PLAIN
    link = _Link(session, steps)
    try:
        link.client = await connect(link.on_disconnect)
    except (BleakError, TimeoutError) as err:
        raise SetupError(f"could not connect over Bluetooth: {err}") from err
    try:
        steps.append("connected")
        await _hand_over(link, token, ssid, password, uuid if encrypted else None, secure, security)
        online = asyncio.ensure_future(wait("encrypted" if encrypted else "unencrypted"))
        closed = asyncio.create_task(link.closed.wait())
        failed = asyncio.create_task(link.failed.wait())
        try:
            await asyncio.wait(
                (online, closed, failed), timeout=HOLD_TIME, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            online.cancel()
            raise
        finally:
            closed.cancel()
            failed.cancel()
        if link.problem and not online.done():
            online.cancel()
            raise SetupError(link.problem)
    finally:
        if link.acks:
            await asyncio.wait(link.acks, timeout=1)
        try:
            await link.client.disconnect()
        except (BleakError, TimeoutError):
            pass
    return await online


async def _hand_over(
    link: _Link, token: str, ssid: str, password: str, uuid: str | None, secure: bool, security: Security
) -> None:
    """The steps of the Smart Life app, in its order."""
    session = link.session
    sent = False
    try:
        await link.start()
        reply = await link.request(p.CMD_DEVICE_INFO, p.device_info_request(), session.auth_mode)
        if reply is None:
            raise _NoAnswer("the device did not answer the opening message")
        info = p.DeviceInfo.parse(reply.data)
        link.steps.append(
            f"protocol {info.protocol[0]}.{info.protocol[1]}, "
            f"security level {info.security_level if info.secured else 'none'}, "
            f"certificate {'wanted' if info.needs_certificate else 'not wanted'}"
        )
        if info.bound:
            raise SetupError("the device says it is already paired")
        session.set_device(info)
        mode = session.pairing_mode
        if uuid:
            ident = p.compress_uuid(uuid)
            paired = await link.request(p.CMD_PAIR, p.pairing_request(ident, info, secure), mode)
            if paired is None or paired.data[:1] not in (b"\0", b"\x02"):
                raise SetupError("the device refused the encrypted pairing step")

        if not info.secured:
            await link.send(p.CMD_NET_CONFIG, p.net_config(token, ssid, password) + b"\0", mode)
            sent = True
            link.steps.append(f"sent WiFi details with {p.CMD_NET_CONFIG:#06x}")
            return
        # Without Tuya's security settings, the device joins WiFi but cannot register.
        settings = await security(info.security_level) if info.security_level >= 0 else {}
        parts = p.channel_net_config(p.net_config(token, ssid, password, settings), info.packet_max)
        for part in parts[:-1]:
            # Without encryption, devices take the parts but cannot answer.
            plain = mode == p.MODE_PLAIN
            taken = await link.request(p.CMD_CHANNEL, part, mode, PLAIN_TIMEOUT if plain else None)
            if taken.data[2:3] != b"\x01" if taken else not plain:
                raise SetupError("the device stopped taking the WiFi details")
        await link.send(p.CMD_CHANNEL, parts[-1], mode)
        sent = True
        link.steps.append(f"sent WiFi details with {p.CMD_CHANNEL:#06x} in {len(parts)} part(s)")
    except (BleakError, TimeoutError, p.ProtocolError) as err:
        # Devices often hang up as soon as they start joining WiFi.
        if not sent:
            raise SetupError(f"Bluetooth setup failed: {err}") from err
