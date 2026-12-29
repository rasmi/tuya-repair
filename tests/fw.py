"""Drives Tuya's own device-side code, built by build_firmware.sh."""

import ctypes
import hashlib
import os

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
