"""Constants for Tuya Repair."""

DOMAIN = "tuya_repair"
TUYA_DOMAIN = "tuya"
VERSION = "0.6.13"

PANEL_URL = "tuya-repair"  # the page's address in Home Assistant

CONF_ACCOUNT = "account"  # the Smart Life sign-in, without the password
CONF_EXCLUDED = "excluded"  # hardware IDs the owner unchecked
CONF_SSID = "ssid"
CONF_WIFI_PASSWORD = "wifi_password"
CONF_REPAIR_SCENES = "repair_scenes"
CONF_ALLOW_PLAINTEXT = "allow_plaintext"

DEFAULTS = {
    CONF_ACCOUNT: None,
    CONF_EXCLUDED: [],
    CONF_SSID: "",
    CONF_WIFI_PASSWORD: "",
    CONF_REPAIR_SCENES: True,
    CONF_ALLOW_PLAINTEXT: True,
}
