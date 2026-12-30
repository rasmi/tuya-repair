# Tuya Repair for Home Assistant

Adds Tuya devices back to your account when they drop off and show as "removed", and repairs the
Smart Life routines that use them.

## Requirements

- Home Assistant 2026.2 or later, with a Bluetooth adapter
- A Smart Life account with a password
- Tuya devices with WiFi and Bluetooth, within Bluetooth range

## Install

1. Add this repository to HACS, then download Tuya Repair:

   [![Open this repository in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rasmi&repository=tuya-repair&category=integration)
2. Restart Home Assistant.
3. Add the integration. Skip this step when updating:

   [![Add the integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tuya_repair)

## Use

Open **Tuya Repair** in the sidebar, sign in to Smart Life and enter your WiFi details.

- **Devices** shows whether each device is online, offline or removed. Removed devices are added back
  automatically, with the name, room and place in favorites they had. **Re-add** does it now.
- **Routines** shows which routines need repair. They are repaired when their device is back. To use a
  different device instead, choose it and select **Repair**.
- **Log** lists re-added devices and repaired routines.

A nearby device is added automatically when it was on your account, or when it matches the one removed
device your routines still use. It matches if it is the same model. If the model is unknown, it matches
if its signal is strong. Any other device is only added when you select **It's mine, add it**.

Select **Settings** to exclude devices, change the WiFi network or sign out.

## Sign-in and passwords

Tuya Repair signs in the way the Smart Life app does. Tuya does not officially support this for other
software. Your Smart Life password is sent to Tuya and not stored. The signed-in session is stored in
Home Assistant.

If you use Google or Apple to sign in to Smart Life, set a password in the app first. Accounts that need a
verification code at sign-in are not supported.

Your WiFi password is stored in Home Assistant and sent to devices over Bluetooth when they are added
back. Devices that don't support encrypted setup receive it unencrypted. To prevent that, turn off
**Allow unencrypted Bluetooth setup** in **Settings**.

## Development

`tests/build_firmware.sh` builds the device side of the Bluetooth protocol from
[TuyaOpen-Core](https://github.com/tuya/TuyaOpen-Core). Set `TUYA_FW` to the resulting library and run
`pytest`.

This project is not affiliated with Tuya.
