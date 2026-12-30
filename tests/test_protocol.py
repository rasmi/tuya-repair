import pytest

from custom_components.tuya_repair import protocol as p

from .fw import PID, UUID, Firmware, cloud_keys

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


def test_plaintext_setup():
    fw = Firmware()
    fw.connect()
    s = p.Session()
    (reply,) = talk(fw, s, p.CMD_DEVICE_INFO, p.device_info_request(), p.MODE_PLAIN)
    info = p.DeviceInfo.parse(reply.data)
    assert info.protocol == (4, 4) and not info.bound and not info.needs_certificate
    payload = p.net_config(TOKEN, SSID, PASSWORD)
    # This firmware does not know the first form and must survive it.
    assert talk(fw, s, p.CMD_NET_CONFIG, payload, p.MODE_PLAIN) == []
    assert fw.net_config()[0] == 0 and not fw.disconnected
    talk(fw, s, p.CMD_CHANNEL, p.channel_net_config(payload), p.MODE_PLAIN)
    assert fw.net_config() == (1, SSID, PASSWORD, TOKEN)


def test_encrypted_setup():
    fw = Firmware()
    fw.connect()
    ident = p.compress_uuid(UUID)
    s = p.Session(*cloud_keys(ident))
    (reply,) = talk(fw, s, p.CMD_DEVICE_INFO, p.device_info_request(), p.MODE_AUTH)
    assert reply.mode == p.MODE_AUTH
    s.set_session_random(p.DeviceInfo.parse(reply.data).session_random)
    replies = talk(fw, s, p.CMD_PAIR, ident, p.MODE_PAIRING)
    assert replies[0].command == p.CMD_PAIR and replies[0].data == b"\0"
    replies = talk(
        fw, s, p.CMD_CHANNEL, p.channel_net_config(p.net_config(TOKEN, SSID, PASSWORD)), p.MODE_PAIRING
    )
    assert fw.net_config() == (1, SSID, PASSWORD, TOKEN)
    assert replies[-1].data[-2:] == b"\x01\x00"  # net config accepted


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
    talk(fw, s, p.CMD_CHANNEL, p.channel_net_config(p.net_config(TOKEN, SSID, PASSWORD)), p.MODE_PLAIN)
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
