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
HOLD_TIME = 120.0

type Connect = Callable[[Callable[[BleakClient], None]], Awaitable[BleakClient]]


class SetupError(Exception):
    """The device could not be set up over Bluetooth."""


class _NoAnswer(SetupError):
    """The device ignored the opening message."""


class _Link:
    def __init__(self, session: p.Session, steps: list[str]) -> None:
        self.session, self.steps = session, steps
        self.client: BleakClient | None = None
        self.closed = asyncio.Event()
        # None marks a reply that arrived but cannot be read. Some devices
        # answer under a key only they hold, and that still counts as an answer.
        self.replies: asyncio.Queue[p.Message | None] = asyncio.Queue()

    def on_disconnect(self, _client: BleakClient) -> None:
        self.steps.append("disconnected")
        self.closed.set()

    def on_notify(self, _char: object, data: bytearray) -> None:
        try:
            message = self.session.feed(bytes(data))
        except p.ProtocolError as err:
            self.steps.append(f"unreadable reply ({err})")
            self.replies.put_nowait(None)
            return
        if message:
            if message.command != p.CMD_DEVICE_INFO:  # that one holds a key
                self.steps.append(f"device sent {message.command:#06x}: {message.data[:8].hex()}")
            # The network state comes unasked, so it is not an answer to anything.
            if message.command != p.CMD_NET_STATE:
                self.replies.put_nowait(message)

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

    async def request(self, command: int, data: bytes, mode: int) -> p.Message | None:
        """Send, then return the matching reply, or None if there is none."""
        await self.send(command, data, mode)
        try:
            async with asyncio.timeout(REPLY_TIMEOUT):
                while True:
                    message = await self.replies.get()
                    if message and message.command == command:
                        return message
        except TimeoutError:
            return None

    async def answered(self) -> bool:
        """Whether anything but a refusal comes back, or the device hangs up."""
        reply = asyncio.create_task(self.replies.get())
        closed = asyncio.create_task(self.closed.wait())
        done, pending = await asyncio.wait(
            (reply, closed), timeout=REPLY_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if reply not in done:
            return bool(done)
        message = reply.result()
        return not (message and message.command == p.CMD_NET_CONFIG and message.data[:1] not in (b"", b"\0"))


async def async_send_wifi[T](
    connect: Connect,
    token: PairingToken,
    ssid: str,
    password: str,
    uuid: str | None,
    allow_plaintext: bool,
    version: int,
    wait: Callable[[str], Awaitable[T]],
    steps: list[str],
) -> T:
    """Set the device up, and stay connected while waiting for it to come online."""
    payload = p.net_config(token.value, ssid, password)
    if token.auth_key and token.auth_random and uuid:
        try:
            return await _attempt(connect, payload, token, p.compress_uuid(uuid), version, wait, steps)
        except _NoAnswer:
            if not allow_plaintext:
                raise
            steps.append("no answer to the encrypted handshake")
    elif not allow_plaintext:
        raise SetupError("Tuya sent no Bluetooth key and the unencrypted fallback is off")
    return await _attempt(connect, payload, None, None, version, wait, steps)


async def _attempt[T](
    connect: Connect,
    payload: bytes,
    token: PairingToken | None,
    ident: bytes | None,
    version: int,
    wait: Callable[[str], Awaitable[T]],
    steps: list[str],
) -> T:
    encrypted = token is not None
    keys = (token.auth_key, token.auth_random) if token else (None, None)
    link = _Link(p.Session(*keys, version), steps)
    try:
        link.client = await connect(link.on_disconnect)
    except (BleakError, TimeoutError) as err:
        raise SetupError(f"could not connect over Bluetooth: {err}") from err
    try:
        steps.append("connected")
        await _hand_over(link, payload, ident, encrypted)
        online = asyncio.ensure_future(wait("encrypted" if encrypted else "unencrypted"))
        closed = asyncio.create_task(link.closed.wait())
        try:
            await asyncio.wait((online, closed), timeout=HOLD_TIME, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            online.cancel()
            raise
        finally:
            closed.cancel()
    finally:
        try:
            await link.client.disconnect()
        except (BleakError, TimeoutError):
            pass
    return await online


async def _hand_over(link: _Link, payload: bytes, ident: bytes | None, encrypted: bool) -> None:
    mode = p.MODE_PAIRING if encrypted else p.MODE_PLAIN
    sent = False
    try:
        await link.start()
        reply = await link.request(
            p.CMD_DEVICE_INFO,
            p.device_info_request(),
            p.MODE_AUTH if encrypted else p.MODE_PLAIN,
        )
        if reply is None:
            raise _NoAnswer("the device did not answer the opening message")
        info = p.DeviceInfo.parse(reply.data)
        link.steps.append(
            f"protocol {info.protocol[0]}.{info.protocol[1]}, "
            f"certificate {'wanted' if info.needs_certificate else 'not wanted'}"
        )
        if info.bound:
            raise SetupError("the device says it is already paired")
        link.session.set_session_random(info.session_random)
        if ident:
            paired = await link.request(p.CMD_PAIR, ident, mode)
            if paired is None or paired.data[:1] != b"\0":
                raise SetupError("the device refused the encrypted pairing step")

        # Two firmware families take the WiFi details under different commands
        # and ignore the one they do not know.
        for command, data in (
            (p.CMD_NET_CONFIG, payload),
            (p.CMD_CHANNEL, p.channel_net_config(payload)),
        ):
            while not link.replies.empty():
                link.replies.get_nowait()
            await link.send(command, data, mode)
            sent = True
            link.steps.append(f"sent WiFi details with {command:#06x}")
            if await link.answered():
                break
    except (BleakError, TimeoutError, p.ProtocolError) as err:
        # Devices often hang up as soon as they start joining WiFi.
        if not sent:
            raise SetupError(f"Bluetooth setup failed: {err}") from err
