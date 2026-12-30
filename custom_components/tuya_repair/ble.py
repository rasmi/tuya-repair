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
HOLD_TIME = 15.0

type Connect = Callable[[Callable[[BleakClient], None]], Awaitable[BleakClient]]


class SetupError(Exception):
    """The device could not be set up over Bluetooth."""


class _NoAnswer(SetupError):
    """The device ignored the opening message."""


class _Link:
    def __init__(self, session: p.Session) -> None:
        self.session = session
        self.client: BleakClient | None = None
        self.closed = asyncio.Event()
        # None marks a reply that arrived but cannot be read. Some devices
        # answer under a key only they hold, and that still counts as an answer.
        self.replies: asyncio.Queue[p.Message | None] = asyncio.Queue()

    def on_disconnect(self, _client: BleakClient) -> None:
        self.closed.set()

    def on_notify(self, _char: object, data: bytearray) -> None:
        try:
            message = self.session.feed(bytes(data))
        except p.ProtocolError as err:
            _LOGGER.debug("Unreadable reply: %s", err)
            self.replies.put_nowait(None)
            return
        if message:
            _LOGGER.debug("Reply: mode %d, command %#06x", message.mode, message.command)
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
        """Whether anything at all comes back, or the device hangs up."""
        reply = asyncio.create_task(self.replies.get())
        closed = asyncio.create_task(self.closed.wait())
        done, pending = await asyncio.wait(
            (reply, closed), timeout=REPLY_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        return bool(done)


async def async_send_wifi(
    connect: Connect,
    token: PairingToken,
    ssid: str,
    password: str,
    uuid: str | None,
    allow_plaintext: bool,
) -> str:
    """Set the device up. Returns which method the device was given."""
    payload = p.net_config(token.value, ssid, password)
    if token.auth_key and token.auth_random and uuid:
        try:
            await _attempt(connect, payload, token, p.compress_uuid(uuid))
        except _NoAnswer:
            if not allow_plaintext:
                raise
            _LOGGER.info("No answer to the encrypted handshake, trying without")
        else:
            return "encrypted"
    elif not allow_plaintext:
        raise SetupError("Tuya sent no Bluetooth key and the unencrypted fallback is off")
    await _attempt(connect, payload, None, None)
    return "unencrypted"


async def _attempt(connect: Connect, payload: bytes, token: PairingToken | None, ident: bytes | None) -> None:
    encrypted = token is not None
    link = _Link(p.Session(token.auth_key, token.auth_random) if token else p.Session())
    try:
        link.client = await connect(link.on_disconnect)
    except (BleakError, TimeoutError) as err:
        raise SetupError(f"could not connect over Bluetooth: {err}") from err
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
        _LOGGER.debug(
            "Device protocol %s, paired: %s, needs certificate: %s",
            info.protocol,
            info.bound,
            info.needs_certificate,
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
            if await link.answered():
                break
        try:
            async with asyncio.timeout(HOLD_TIME):
                await link.closed.wait()
        except TimeoutError:
            pass
    except (BleakError, TimeoutError, p.ProtocolError) as err:
        # Devices often hang up as soon as they start joining WiFi.
        if not sent:
            raise SetupError(f"Bluetooth setup failed: {err}") from err
    finally:
        try:
            await link.client.disconnect()
        except (BleakError, TimeoutError):
            pass
