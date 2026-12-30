"""Tuya Bluetooth setup protocol: framing, keys and messages.

Pure functions with no Bluetooth or Home Assistant dependency. The wire format
follows Tuya's published device-side code (github.com/tuya/TuyaOpen-Core,
iot-core/ble) and the order of steps in the Smart Life app.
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
CMD_NET_RESULT = 0x0022
CMD_CHANNEL = 0x801B
CMD_CHANNEL_REPORTS = (0x801C, 0x801F)
CHANNEL_NET_CONFIG = 0x0001
CHANNEL_NET_RESULT = 0x0004

# Encryption modes. Devices have either the first or the second security generation.
MODE_PLAIN = 0
MODE_AUTH_V1, MODE_PAIRING_V1 = 1, 2
MODE_AUTH, MODE_PAIRING = 11, 12

FRAME_VERSION = 2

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


def _split(data: bytes, size: int) -> list[bytes]:
    """Cut a message into numbered parts of at most size bytes."""
    parts: list[bytes] = []
    pos = 0
    while pos < len(data):
        header = _varint(len(parts))
        if not parts:
            header += _varint(len(data)) + bytes([FRAME_VERSION << 4])
        room = size - len(header)
        parts.append(header + data[pos : pos + room])
        pos += room
    return parts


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
    auth_text: bytes = b""
    secured: bool = False  # takes Tuya's security settings along with the WiFi details
    security_level: int = -1
    packet_max: int = PACKET_SIZE
    structured: bool = False

    @classmethod
    def parse(cls, data: bytes) -> DeviceInfo:
        """Decode the reply to CMD_DEVICE_INFO."""
        if len(data) < 12:
            raise ProtocolError("device information reply is too short")
        protocol = (data[2], data[3])
        secured = structured = False
        level, packet_max = -1, PACKET_SIZE
        if protocol >= (4, 4) and len(data) >= 95:
            # Capability bits, then fields that each start with their length:
            # firmware key, Zigbee address, attachments, packet size, security level.
            abilities = int.from_bytes(data[85:88], "big")
            secured, structured = bool(abilities >> 8 & 1), bool(abilities >> 19 & 1)
            fields: list[bytes] = []
            pos = 95
            while pos < len(data) and len(fields) < 5:
                fields.append(data[pos + 1 : pos + 1 + data[pos]])
                pos += 1 + data[pos]
            if len(fields) > 3:
                packet_max = max(int.from_bytes(fields[3], "big"), PACKET_SIZE)
            if secured and len(fields) > 4 and fields[4]:
                level = int.from_bytes(fields[4], "big")
        return cls(
            protocol=protocol,
            bound=data[5] == 1,
            needs_certificate=bool(data[4] & 0x08),
            session_random=data[6:12],
            auth_text=data[14:46],
            secured=secured,
            security_level=level,
            packet_max=packet_max,
            structured=structured,
        )


class Session:
    """Encodes and decodes messages for a single Bluetooth connection."""

    def __init__(self, auth_key: bytes | None = None, auth_random: bytes | None = None, secure: bool = True):
        """Start a session. The key and random come from Tuya, for the device's security generation."""
        self.auth_mode, self.pairing_mode = MODE_PLAIN, MODE_PLAIN
        if auth_key:
            self.auth_mode = MODE_AUTH if secure else MODE_AUTH_V1
            self.pairing_mode = MODE_PAIRING if secure else MODE_PAIRING_V1
        self._auth_key = auth_key
        self._auth_random = auth_random
        self._pairing_key: bytes | None = None
        self._sequence = 0
        self._buffer = bytearray()
        self._expected = 0
        self._total = 0

    def set_device(self, info: DeviceInfo) -> None:
        """Derive the pairing key once the device has introduced itself."""
        if key := self._auth_key:
            if self.pairing_mode == MODE_PAIRING_V1 and info.protocol < (3, 3):
                key = hashlib.md5(info.auth_text).digest()
            self._pairing_key = hashlib.md5(key + info.session_random).digest()

    def _key(self, mode: int) -> bytes:
        key = {self.auth_mode: self._auth_key, self.pairing_mode: self._pairing_key}.get(mode)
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
            iv = self._auth_random if mode == self.auth_mode else os.urandom(16)
            if iv is None:
                raise ProtocolError("no random for the encrypted handshake")
            envelope = bytes([mode]) + iv + _aes(self._key(mode), iv, body, True)

        return _split(envelope, PACKET_SIZE)

    def feed(self, packet: bytes) -> Message | None:
        """Add one received packet. Returns a message once it is complete."""
        number, pos = _read_varint(packet, 0)
        if number == 0:
            self._total, pos = _read_varint(packet, pos)
            pos += 1  # version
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


def pairing_request(ident: bytes, info: DeviceInfo, secure: bool) -> bytes:
    """Payload for CMD_PAIR. A new device has no key or ID yet, so those are blank."""
    data = ident + bytes(6 + 22 + 1) + b"\x01"
    if secure:
        data += bytes(16 + 16 + 4)
    if info.protocol >= (4, 8):
        data += (b"\x01\x01" if info.structured else b"\0") + bytes(2)
    return data


def net_config(token: str, ssid: str, password: str, security: dict | None = None) -> bytes:
    """WiFi details plus the token that says whose account to join."""
    details: dict = {"token": token, "ssid": ssid, "pwd": password}
    if security is not None:
        details["reg"] = security
    return json.dumps(details, separators=(",", ":"), ensure_ascii=False).encode()


def channel_net_config(payload: bytes, packet_max: int) -> list[bytes]:
    """Wrap net_config for the data channel, in parts if the device cannot take it whole."""
    data = struct.pack(">H", CHANNEL_NET_CONFIG) + payload
    if len(data) <= packet_max:
        return [b"\0\0" + data]
    return [b"\0\x03" + part for part in _split(data, max(packet_max - 2, PACKET_SIZE))]


def net_result(message: Message) -> int | None:
    """The code in a report on joining WiFi: 0 and 9 are good news. None for other messages."""
    data = message.data
    if message.command == CMD_NET_RESULT and data:
        return data[0]
    if message.command == CMD_NET_CONFIG and data:
        return 1 if data[0] else 0
    if message.command in CMD_CHANNEL_REPORTS and len(data) > 4 and not data[1] & 0x02:
        subject = int.from_bytes(data[2:4], "big")
        if subject == CHANNEL_NET_CONFIG:
            return 1 if data[4] else 0
        if subject == CHANNEL_NET_RESULT:
            try:
                return int(json.loads(data[4:].rstrip(b"\0"))["status"])
            except (ValueError, KeyError, TypeError):
                return None
    return None


def compress_uuid(uuid: str) -> bytes:
    """The 16-byte form of a device UUID used over Bluetooth."""
    raw = uuid.encode()
    if len(raw) < 20:
        return raw.ljust(16, b"\xff")[:16]
    out = bytearray()
    for i in range(0, 20, 4):
        a, b, c, d = (_base62(ch) for ch in raw[i : i + 4])
        out += bytes([((a << 2) | (b >> 4)) & 0xFF, ((b << 4) | (c >> 2)) & 0xFF, ((c << 6) | d) & 0xFF])
    return bytes(out) + b"\xff"


def expand_uuid(raw: bytes) -> str | None:
    """The device UUID behind its 16-byte form, or None if it is neither kind."""
    plain = raw.rstrip(b"\0" if raw[-1:] == b"\0" else b"\xff") if len(raw) == 16 else raw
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
    secure: bool = False  # second security generation
    mac: str | None = None  # some devices are known by their address instead of a UUID

    @property
    def uuid(self) -> str | None:
        """The device's permanent hardware ID, as Tuya's cloud lists it."""
        if self.mac:
            return self.mac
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
    mac: str | None = None

    if (data := service_data.get(SERVICE_FD50)) and len(data) >= 4:
        bound = bool(data[0] & 0x08)
        size = data[3]
        ident = data[4 : 4 + size]
        if not bound and data[2] == 0 and len(ident) == size:
            product_id = _readable(ident)
            bound = product_id is None
        id_key = data[: 4 + size]
        id_pos = 4
        version = data[0] >> 4
        secure = bool(data[1] & 0x04)
        if maker and maker[0] in (6, 7, 8) and len(maker) >= 11:
            mac = maker[5:11].hex()
    elif (data := service_data.get(SERVICE_A201)) and len(data) > 1:
        if data[0] == 0:
            # A device that is set up encrypts this, so a readable one is waiting to be paired.
            product_id = _readable(data[1:])
            bound = product_id is None
        id_key = data[1:]
        id_pos = 6
        version = maker[1] if maker and len(maker) > 1 else 3
        secure = bool(maker and maker[0] & 0x20)
        if maker:
            bound = bool(maker[0] & 0x80) or bool(bound)
    else:
        return None

    uuid_bytes: bytes | None = None
    if maker and not mac:
        cipher = maker[id_pos : id_pos + 16]
        if len(cipher) == 16:
            key = hashlib.md5(id_key).digest()
            uuid_bytes = _aes(key, key, cipher, False)
    if bound is None:
        return None
    return Advertisement(product_id, bound, uuid_bytes, version, secure, mac)
