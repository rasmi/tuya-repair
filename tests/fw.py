"""Drives Tuya's own device-side code, built by build_firmware.sh."""

import ctypes
import hashlib
import json
import os

from custom_components.tuya_repair import protocol as p

LIB = ctypes.CDLL(os.environ.get("TUYA_FW", "libtuyafw.so"))
UUID, AUTH, PID = "uuid0123456789abCDEF", "k" * 16 + "Z" * 16, "feederpid1234567"


class Firmware:
    """A factory-reset (or bound) device."""

    def __init__(self, uuid=UUID, auth=AUTH, pid=PID, bound=False):
        self.uuid, self.auth = uuid, auth
        rt = LIB.fw_start(uuid.encode(), auth.encode(), pid.encode(), int(bound), b"L" * 16, b"S" * 16)
        assert rt == 0, rt

    def connect(self):
        LIB.fw_connect()

    def drop(self):
        LIB.fw_drop()

    def write(self, data):
        LIB.fw_write(bytes(data), len(data))

    def read(self):
        out, buf = [], ctypes.create_string_buffer(2048)
        while n := LIB.fw_read(buf):
            out.append(buf.raw[:n])
        return out

    @property
    def disconnected(self):
        return bool(LIB.fw_disconnected())

    def net_config(self):
        """(times received, ssid, password, token) as the firmware understood them."""
        s, p, t = (ctypes.create_string_buffer(200) for _ in range(3))
        n = LIB.fw_netcfg(s, p, t)
        return n, s.value.decode(), p.value.decode(), t.value.decode()

    def security(self):
        """The security settings it was given."""
        out = ctypes.create_string_buffer(4096)
        LIB.fw_reg(out)
        return json.loads(out.value) if out.value else None

    def advert(self):
        a, r, n = ctypes.create_string_buffer(64), ctypes.create_string_buffer(64), ctypes.c_int()
        alen = LIB.fw_adv(a, r, ctypes.byref(n))
        service, maker = {}, {}
        for raw in (a.raw[:alen], r.raw[: n.value]):
            while raw:
                size, kind, body = raw[0], raw[1], raw[2 : raw[0] + 1]
                if kind == 0x16:
                    service["0000%02x%02x-0000-1000-8000-00805f9b34fb" % (body[1], body[0])] = body[2:]
                if kind == 0xFF:
                    maker[body[0] | body[1] << 8] = body[2:]
                raw = raw[size + 1 :]
        return service, maker


def cloud_keys(compressed_uuid, auth=AUTH):
    """What Tuya's cloud returns for this device: MD5(auth key + uuid + random)."""
    rnd = os.urandom(16)
    return hashlib.md5(auth.encode() + compressed_uuid + rnd).digest(), rnd


class OlderFeeder:
    """A device of the first security generation, which Tuya's published code no longer covers.

    Written from what the Smart Life app sends and expects.
    """

    KEY, RANDOM = b"1" * 16, b"2" * 16

    def __init__(self, uuid=UUID, pid=PID, version=(4, 2), oldest=False):
        self.oldest = oldest  # advertises the way the first Bluetooth devices do
        self.uuid, self.pid, self.version = uuid, pid, version
        self.acks, self.got, self.out = [], [], []
        self.disconnected = False

    def connect(self):
        self.out, self.paired = [], False
        self.session = p.Session(self.KEY, self.RANDOM, secure=False)

    def drop(self):
        pass

    def advert(self):
        if self.oldest:
            service = b"\0" + self.pid.encode()
            key = hashlib.md5(service[1:]).digest()
            maker = b"\0\x03\0\0\0\0" + p._aes(key, key, p.compress_uuid(self.uuid), True)
            return {p.SERVICE_A201: service}, {p.MANUFACTURER_ID: maker}
        service = b"\x43\x00\x00\x10" + self.pid.encode()
        key = hashlib.md5(service).digest()
        maker = b"\0\0\x04\x01" + p._aes(key, key, p.compress_uuid(self.uuid), True)
        return {p.SERVICE_FD50: service}, {p.MANUFACTURER_ID: maker}

    def info(self):
        head = bytes([1, 0, *self.version, 0, 0]) + b"abcdef" + b"\1\0"
        return p.DeviceInfo.parse(head + b"A" * 32 + bytes(40))

    def reply(self, command, data, mode):
        self.out += self.session.encode(command, data, mode)

    def write(self, data):
        try:
            message = self.session.feed(data)
        except p.ProtocolError:
            return
        if not message:
            return
        if message.command == p.CMD_DEVICE_INFO and message.mode == p.MODE_AUTH_V1:
            self.reply(0, bytes([1, 0, *self.version, 0, 0]) + b"abcdef" + b"\1\0" + b"A" * 32 + bytes(40), message.mode)
            self.session.set_device(self.info())
        elif message.mode != p.MODE_PAIRING_V1:
            return
        elif message.command == p.CMD_PAIR:
            assert message.data == p.compress_uuid(self.uuid) + bytes(29) + b"\x01"
            self.paired = True
            self.reply(p.CMD_PAIR, b"\0", message.mode)
        elif message.command == p.CMD_NET_CONFIG and self.paired:
            assert message.data[-1:] == b"\0"
            self.got.append(json.loads(message.data[:-1]))
            self.reply(p.CMD_NET_CONFIG, b"\0", message.mode)
        elif message.command == p.CMD_NET_RESULT:
            self.acks.append(message.data)

    def read(self):
        out, self.out = self.out, []
        return out

    def net_config(self):
        last = self.got[-1] if self.got else {}
        return len(self.got), last.get("ssid"), last.get("pwd"), last.get("token")

    def security(self):
        return self.got[-1].get("reg") if self.got else None
