# Tuya Repair for Home Assistant

Adds Tuya devices back to your account when they drop off and show as "removed", and repairs the
Smart Life routines that use them.

## Requirements

- Home Assistant 2026.2 or later, with a Bluetooth adapter
- The [Tuya integration](https://www.home-assistant.io/integrations/tuya/), signed in
- Tuya devices with WiFi and Bluetooth, within Bluetooth range

## Install

1. Add this repository to HACS, then download Tuya Repair:

   [![Open this repository in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rasmi&repository=tuya-repair&category=integration)
2. Restart Home Assistant.
3. Add the integration and enter your WiFi details:

   [![Add the integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tuya_repair)

## Use

Open **Tuya Repair** in the sidebar.

- **Devices** shows whether each device is online, offline or removed. Removed devices are added back
  automatically. **Re-add** does it now.
- **Routines** shows which routines need repair. They are repaired when their device is back. To use a
  different device instead, choose it and select **Repair**.
- **Log** lists re-added devices and repaired routines.

A device that was never on your account is only added when you select **It's mine, add it**.

To exclude devices or change the WiFi network, go to **Settings > Devices & services > Tuya Repair >
Configure**.

## WiFi password

Your WiFi password is stored in Home Assistant and sent to devices over Bluetooth when they are added
back. Devices that don't support encrypted setup receive it unencrypted. To prevent that, turn off
**Allow unencrypted Bluetooth setup** under **Configure**.

## Development

`tests/build_firmware.sh` builds the device side of the Bluetooth protocol from
[TuyaOpen-Core](https://github.com/tuya/TuyaOpen-Core). Set `TUYA_FW` to the resulting library and run
`pytest`.

This project is not affiliated with Tuya.
