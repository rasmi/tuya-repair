"""Constants for Tuya Repair."""

DOMAIN = "tuya_repair"
TUYA_DOMAIN = "tuya"

CONF_DEVICE = "device"
CONF_TUYA_ENTRY = "tuya_entry"  # set when the Tuya integration's sign-in is used
CONF_STYLE = "style"
CONF_ACCESS_ID = "access_id"
CONF_ACCESS_SECRET = "access_secret"
CONF_REGION = "region"
CONF_SSID = "ssid"
CONF_WIFI_PASSWORD = "wifi_password"
CONF_AUTO = "auto"
CONF_REPAIR_SCENES = "repair_scenes"
CONF_ALLOW_PLAINTEXT = "allow_plaintext"

# Learned from Tuya during setup, while the device is still on the account.
CONF_TUYA_ID = "tuya_id"
CONF_UUID = "uuid"
CONF_UID = "uid"
CONF_HOME_ID = "home_id"
CONF_PRODUCT_ID = "product_id"

REGIONS = {
    "us": "https://openapi.tuyaus.com",
    "us-east": "https://openapi-ueaz.tuyaus.com",
    "eu": "https://openapi.tuyaeu.com",
    "eu-west": "https://openapi-weaz.tuyaeu.com",
    "in": "https://openapi.tuyain.com",
    "cn": "https://openapi.tuyacn.com",
}
