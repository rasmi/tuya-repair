"""Tuya Bluetooth setup protocol: framing, keys and messages.

Pure functions with no Bluetooth or Home Assistant dependency. The wire format
follows Tuya's published device-side code (github.com/tuya/TuyaOpen-Core,
iot-core/ble), and the tests run it against that code.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

SERVICE_FD50 = "0000fd50-0000-1000-8000-00805f9b34fb"
SERVICE_A201 = "0000a201-0000-1000-8000-00805f9b34fb"
MANUFACTURER_ID = 0x07D0

# (write, notify) characteristic pairs, newest generation first
CHARACTERISTICS = (
    (
        "00000001-0000-1001-8001-00805f9b07d0",
        "00000002-0000-1001-8001-00805f9b07d0",
    ),
    (
        "00002b11-0000-1000-8000-00805f9b34fb",
        "00002b10-0000-1000-8000-00805f9b34fb",
    ),
)

CMD_DEVICE_INFO = 0x0000
CMD_PAIR = 0x0001
CMD_NET_STATE = 0x001E
CMD_NET_CONFIG = 0x0021
CMD_CHANNEL = 0x801B
CHANNEL_NET_CONFIG = 0x0001

MODE_PLAIN = 0
MODE_AUTH = 11
MODE_PAIRING = 12

# 20 bytes always fits, whatever connection size the adapter negotiated.
PACKET_SIZE = 20


class ProtocolError(Exception):
    """The device sent something that does not parse."""


def crc16(data: bytes) -> int:
    """CRC-16/MODBUS."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        value, low = value >> 7, value & 0x7F
        out.append(low | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    for shift in (0, 7, 14, 21):
        if pos >= len(data):
            raise ProtocolError("truncated packet header")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
    raise ProtocolError("packet header too long")


def _aes(key: bytes, iv: bytes, data: bytes, encrypt: bool) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    ctx = cipher.encryptor() if encrypt else cipher.decryptor()
    return ctx.update(data) + ctx.finalize()


@dataclass(frozen=True)
class Message:
    """One decoded message from the device."""

    mode: int
    command: int
    data: bytes


@dataclass(frozen=True)
class DeviceInfo:
    """The parts of the device information reply that matter for setup."""

    protocol: tuple[int, int]
    bound: bool
    needs_certificate: bool
    session_random: bytes

    @classmethod
    def parse(cls, data: bytes) -> DeviceInfo:
        """Decode the reply to CMD_DEVICE_INFO."""
        if len(data) < 12:
            raise ProtocolError("device information reply is too short")
        return cls(
            protocol=(data[2], data[3]),
            bound=data[5] != 0,
            needs_certificate=bool(data[4] & 0x08),
            session_random=data[6:12],
        )


class Session:
    """Encodes and decodes messages for a single Bluetooth connection."""

    def __init__(self, auth_key: bytes | None = None, auth_random: bytes | None = None, version: int = 3):
        """Start a session. The key and random come from a Tuya Bluetooth token."""
        self._version = version
        self._auth_key = auth_key
        self._auth_random = auth_random
        self._pairing_key: bytes | None = None
        self._sequence = 0
        self._frame = 0
        self._buffer = bytearray()
        self._expected = 0
        self._total = 0

    def set_session_random(self, value: bytes) -> None:
        """Derive the pairing key once the device has sent its random."""
        if self._auth_key:
            self._pairing_key = hashlib.md5(self._auth_key + value).digest()

    def _key(self, mode: int) -> bytes:
        key = {MODE_AUTH: self._auth_key, MODE_PAIRING: self._pairing_key}.get(mode)
        if key is None:
            raise ProtocolError(f"no key for encryption mode {mode}")
        return key

    def encode(self, command: int, data: bytes, mode: int = MODE_PLAIN) -> list[bytes]:
        """Build the Bluetooth packets for one message."""
        self._sequence += 1
        body = struct.pack(">IIHH", self._sequence, 0, command, len(data)) + data
        body += struct.pack(">H", crc16(body))
        body += bytes(-len(body) % 16)
        if mode == MODE_PLAIN:
            envelope = bytes([mode]) + body
        else:
            # The device derives its own copy of the key from this IV, so it has
            # to be the random that Tuya issued together with the key.
            iv = self._auth_random if mode == MODE_AUTH else os.urandom(16)
            if iv is None:
                raise ProtocolError("no random for the encrypted handshake")
            envelope = bytes([mode]) + iv + _aes(self._key(mode), iv, body, True)

        packets: list[bytes] = []
        pos = 0
        while pos < len(envelope):
            header = _varint(len(packets))
            if not packets:
                header += _varint(len(envelope)) + bytes([self._version << 4 | self._frame])
            room = PACKET_SIZE - len(header)
            packets.append(header + envelope[pos : pos + room])
            pos += room
        self._frame = (self._frame + 1) % 16
        return packets

    def feed(self, packet: bytes) -> Message | None:
        """Add one received packet. Returns a message once it is complete."""
        number, pos = _read_varint(packet, 0)
        if number == 0:
            self._total, pos = _read_varint(packet, pos)
            pos += 1  # version and frame counter
            self._buffer.clear()
            self._expected = 0
        if number != self._expected:
            self._total = 0
            raise ProtocolError("packet out of order")
        self._expected += 1
        self._buffer += packet[pos:]
        if not self._total or len(self._buffer) < self._total:
            return None
        envelope, self._total = bytes(self._buffer[: self._total]), 0
        return self._decode(envelope)

    def _decode(self, envelope: bytes) -> Message:
        mode, body = envelope[0], envelope[1:]
        if mode == MODE_PLAIN:
            # Some firmware leaves 16 unused IV bytes in front of unencrypted
            # replies and some does not. The checksum tells them apart.
            return _parse_body(mode, body) or _require(_parse_body(mode, body[16:]))
        if len(body) < 32 or len(body) % 16:
            raise ProtocolError("encrypted message has a bad length")
        body = _aes(self._key(mode), body[:16], body[16:], False)
        return _require(_parse_body(mode, body))


def _parse_body(mode: int, body: bytes) -> Message | None:
    if len(body) < 14:
        return None
    _seq, _ack, command, length = struct.unpack(">IIHH", body[:12])
    end = 12 + length
    if body[end : end + 2] != struct.pack(">H", crc16(body[:end])):
        return None
    return Message(mode, command, body[12:end])


def _require(message: Message | None) -> Message:
    if message is None:
        raise ProtocolError("message failed its checksum")
    return message


def device_info_request() -> bytes:
    """Payload for CMD_DEVICE_INFO: the packet size we accept."""
    return struct.pack(">H", PACKET_SIZE)


def net_config(token: str, ssid: str, password: str) -> bytes:
    """WiFi details plus the token that says whose account to join."""
    details = {"token": token, "ssid": ssid, "pwd": password}
    return json.dumps(details, separators=(",", ":"), ensure_ascii=False).encode() + b"\0"


def channel_net_config(payload: bytes) -> bytes:
    """Wrap net_config for firmware that takes it over the data channel."""
    return struct.pack(">HH", 0, CHANNEL_NET_CONFIG) + payload


def compress_uuid(uuid: str) -> bytes:
    """The 16-byte form of a device UUID used over Bluetooth."""
    raw = uuid.encode()
    if len(raw) < 20:
        return raw.ljust(16, b"\0")[:16]
    out = bytearray()
    for i in range(0, 20, 4):
        a, b, c, d = (_base62(ch) for ch in raw[i : i + 4])
        out += bytes([((a << 2) | (b >> 4)) & 0xFF, ((b << 4) | (c >> 2)) & 0xFF, ((c << 6) | d) & 0xFF])
    return bytes(out) + b"\xff"


def expand_uuid(raw: bytes) -> str | None:
    """The device UUID behind its 16-byte form, or None if it is neither kind."""
    plain = raw.rstrip(b"\0")
    if plain and all(0x30 <= ch <= 0x7A for ch in plain):
        return plain.decode("ascii")
    if len(raw) != 16 or raw[15] != 0xFF:
        return None
    out = ""
    for i in range(0, 15, 3):
        bits = int.from_bytes(raw[i : i + 3], "big")
        for shift in (18, 12, 6, 0):
            digit = (bits >> shift) & 0x3F
            if digit >= len(_BASE62):
                return None
            out += _BASE62[digit]
    return out


_BASE62 = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _base62(ch: int) -> int:
    if 0x30 <= ch <= 0x39:
        return ch - 0x30
    if 0x61 <= ch <= 0x7A:
        return ch - 0x61 + 10
    if 0x41 <= ch <= 0x5A:
        return ch - 0x41 + 36
    raise ProtocolError("unexpected character in device UUID")


@dataclass(frozen=True)
class Advertisement:
    """What a Tuya device says about itself while advertising."""

    product_id: str | None
    bound: bool
    uuid_bytes: bytes | None
    version: int = 3

    @property
    def uuid(self) -> str | None:
        """The device's permanent hardware ID, as Tuya's cloud lists it."""
        return expand_uuid(self.uuid_bytes) if self.uuid_bytes else None


def _readable(ident: bytes) -> str | None:
    """A product ID. A paired device encrypts it, which leaves unreadable bytes."""
    text = ident.rstrip(b"\0")
    return text.decode() if text.isalnum() else None


def parse_advertisement(
    service_data: dict[str, bytes], manufacturer_data: dict[int, bytes]
) -> Advertisement | None:
    """Decode a Tuya advertisement, or return None if it is not one."""
    maker = manufacturer_data.get(MANUFACTURER_ID)
    product_id: str | None = None
    id_key: bytes | None = None
    bound: bool | None = None

    if (data := service_data.get(SERVICE_FD50)) and len(data) >= 4:
        bound = bool(data[0] & 0x08)
        size = data[3]
        ident = data[4 : 4 + size]
        if not bound and data[2] == 0 and len(ident) == size:
            product_id = _readable(ident)
            bound = product_id is None
        id_key = data[: 4 + size]
        id_pos, flag_pos = 4, 3
        version = data[0] >> 4
    elif (data := service_data.get(SERVICE_A201)) and len(data) > 1:
        if data[0] == 0:
            product_id = _readable(data[1:])
            bound = None if product_id else True
        id_key = data[1:]
        id_pos, flag_pos = 6, 0
        version = maker[1] if maker and len(maker) > 1 else 3
    else:
        return None

    uuid_bytes: bytes | None = None
    if maker and len(maker) > flag_pos:
        bound = bool(maker[flag_pos] & 0x80) or bool(bound)
        cipher = maker[id_pos : id_pos + 16]
        if len(cipher) == 16:
            key = hashlib.md5(id_key).digest()
            uuid_bytes = _aes(key, key, cipher, False)
    if bound is None:
        return None
    return Advertisement(product_id, bound, uuid_bytes, version if version in (3, 4) else 3)
