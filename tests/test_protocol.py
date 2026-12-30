import pytest

from custom_components.tuya_repair import protocol as p

from .fw import PID, UUID, Firmware, OlderFeeder, cloud_keys

TOKEN = "AZabcdefghs3cr"
SSID, PASSWORD = "Home Net ü", 'pä"ss\\word' + "x" * 40


def talk(fw, session, command, data, mode):
    for packet in session.encode(command, data, mode):
        assert len(packet) <= 20
        fw.write(packet)
    return [m for raw in fw.read() if (m := session.feed(raw))]


@pytest.mark.parametrize("uuid", [UUID, "short16charsuuid"])
def test_advert_identifies_the_reset_device(uuid):
    service, maker = Firmware(uuid=uuid).advert()
    ad = p.parse_advertisement(service, maker)
    assert not ad.bound and ad.product_id == PID
    assert ad.uuid_bytes == p.compress_uuid(uuid)
    assert (ad.product_id, ad.uuid) == (PID, uuid)


def test_unreadable_product_id_means_paired():
    """Some paired devices only show it by encrypting their product ID."""
    service = {p.SERVICE_FD50: b"\x43\x04\x00\x10" + bytes(range(150, 166))}
    assert p.parse_advertisement(service, {}).bound
    service = {p.SERVICE_A201: b"\0" + bytes(range(150, 166))}
    assert p.parse_advertisement(service, {}).bound


def test_advert_of_paired_device_says_bound():
    ad = p.parse_advertisement(*Firmware(bound=True).advert())
    assert ad.bound


def test_advert_tells_the_security_generation():
    assert p.parse_advertisement(*Firmware().advert()).secure
    ad = p.parse_advertisement(*OlderFeeder().advert())
    assert not ad.secure and not ad.bound and (ad.product_id, ad.uuid) == (PID, UUID)


def test_device_known_by_its_address():
    service = {p.SERVICE_FD50: b"\x43\x04\x00\x10" + PID.encode()}
    ad = p.parse_advertisement(service, {p.MANUFACTURER_ID: b"\x06\0\x04\x00\x00" + bytes.fromhex("a1b2c3d4e5f6")})
    assert ad.mac == ad.uuid == "a1b2c3d4e5f6"


SETTINGS = {"psk": "x" * 900, "pub": 1}


def setup(fw, session, ident, settings):
    """The app's steps. Returns the last replies."""
    (reply,) = talk(fw, session, p.CMD_DEVICE_INFO, p.device_info_request(), session.auth_mode)
    assert reply.mode == session.auth_mode
    info = p.DeviceInfo.parse(reply.data)
    session.set_device(info)
    if ident:
        replies = talk(fw, session, p.CMD_PAIR, p.pairing_request(ident, info, True), session.pairing_mode)
        assert replies[0].command == p.CMD_PAIR and replies[0].data == b"\0"
    parts = p.channel_net_config(p.net_config(TOKEN, SSID, PASSWORD, settings), info.packet_max)
    for part in parts[:-1]:
        taken = talk(fw, session, p.CMD_CHANNEL, part, session.pairing_mode)
        # The device has no key to answer with if the setup is unencrypted.
        assert [(t.command, t.data[2]) for t in taken] == ([(p.CMD_CHANNEL, 1)] if ident else [])
    return info, len(parts), talk(fw, session, p.CMD_CHANNEL, parts[-1], session.pairing_mode)


@pytest.mark.parametrize("settings", [{"psk": "short"}, SETTINGS, {"psk": "y" * 3000}])
@pytest.mark.parametrize("encrypted", [True, False])
def test_setup(encrypted, settings):
    fw = Firmware()
    fw.connect()
    ident = p.compress_uuid(UUID) if encrypted else None
    session = p.Session(*cloud_keys(ident)) if encrypted else p.Session()
    info, parts, replies = setup(fw, session, ident, settings)
    assert info.protocol == (4, 4) and not info.bound and not info.needs_certificate
    assert (info.secured, info.security_level, info.packet_max) == (True, 1, 960)
    assert parts == (1 if len(settings["psk"]) < 100 else 2 if settings is SETTINGS else 4)
    assert fw.net_config() == (1, SSID, PASSWORD, TOKEN)
    assert fw.security() == settings
    assert [p.net_result(r) for r in replies][-1:] == ([0] if encrypted else [])


def test_net_results():
    assert p.net_result(p.Message(0, p.CMD_NET_RESULT, b"\x03")) == 3
    report = b'\0\0\0\x04{"type":0,"stage":2,"status":2}\0'
    assert p.net_result(p.Message(0, 0x801F, report)) == 2
    for other in (b"\0\0\0\x03{}", b"\0\0\0\x04{", b"\0\0\0\x04[]", b"", b"\0\x02\0\x04{}"):
        assert p.net_result(p.Message(0, 0x801F, other)) is None
    assert p.net_result(p.Message(0, p.CMD_NET_STATE, b"\x01")) is None


@pytest.mark.parametrize("version", [(3, 1), (3, 3), (4, 2)])
def test_older_device_setup(version):
    fw = OlderFeeder(version=version)
    fw.connect()
    s = p.Session(fw.KEY, fw.RANDOM, secure=False)
    (reply,) = talk(fw, s, p.CMD_DEVICE_INFO, p.device_info_request(), s.auth_mode)
    info = p.DeviceInfo.parse(reply.data)
    assert not info.secured
    s.set_device(info)
    talk(fw, s, p.CMD_PAIR, p.pairing_request(p.compress_uuid(UUID), info, False), s.pairing_mode)
    talk(fw, s, p.CMD_NET_CONFIG, p.net_config(TOKEN, SSID, PASSWORD) + b"\0", s.pairing_mode)
    assert fw.net_config() == (1, SSID, PASSWORD, TOKEN)


def test_wrong_key_gets_no_reply():
    fw = Firmware()
    fw.connect()
    s = p.Session(*cloud_keys(p.compress_uuid(UUID), "x" * 32))
    assert talk(fw, s, p.CMD_DEVICE_INFO, p.device_info_request(), p.MODE_AUTH) == []


def test_paired_device_ignores_setup():
    fw = Firmware(bound=True)
    fw.connect()
    s = p.Session()
    assert talk(fw, s, p.CMD_DEVICE_INFO, p.device_info_request(), p.MODE_PLAIN) == []
    talk(fw, s, p.CMD_CHANNEL, p.channel_net_config(p.net_config(TOKEN, SSID, PASSWORD), 960)[0], p.MODE_PLAIN)
    assert fw.net_config()[0] == 0


def test_cloud_key_can_be_reused_with_a_new_connection():
    ident = p.compress_uuid(UUID)
    keys = cloud_keys(ident)
    for _ in range(2):
        fw = Firmware()
        fw.connect()
        assert talk(fw, p.Session(*keys), p.CMD_DEVICE_INFO, p.device_info_request(), p.MODE_AUTH)


@pytest.mark.parametrize("bad", [b"", b"\x05\x00", b"\x00\x10", b"\xff\xff\xff\xff\xff"])
def test_garbage_raises_cleanly(bad):
    with pytest.raises(p.ProtocolError):
        s = p.Session()
        s.feed(bad)
        s.feed(b"\x03abc")


@pytest.mark.parametrize("uuid", ["uuid0123456789abCDEF", "0123456789abcdef", "ZZZZzzzz0000AAAAaaaa"])
def test_uuid_survives_the_short_form(uuid):
    assert p.expand_uuid(p.compress_uuid(uuid)) == uuid


def test_unreadable_uuid_is_refused():
    assert p.expand_uuid(bytes(range(128, 144))) is None
    assert p.expand_uuid(b"\xff" * 16) is None
