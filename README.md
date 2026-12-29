# Tuya Repair for Home Assistant

**Experimental.** Tested with simulated Tuya servers and Bluetooth, not yet with a real device.

When a Tuya WiFi + Bluetooth device shows as "removed" in Smart Life, this adds it back over
your Home Assistant machine's own Bluetooth, then puts it back into its Smart Life scenes and
switches them on again.

It can use the sign-in your Tuya integration already has (user code and QR scan), if Tuya
allows that. Nobody seems to have published an answer to that, so setup finds out.

## Install

Do this while the device is working and visible in Home Assistant's Tuya integration.

1. Add this repository to HACS, then download Tuya Repair:

   [![Open this repository in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rasmi&repository=tuya-repair&category=integration)

   Or in HACS, open the three-dot menu, choose Custom repositories, paste
   `https://github.com/rasmi/tuya-repair` and pick Integration.
2. Restart Home Assistant.
3. Add the integration:

   [![Add the integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tuya_repair)

   Or go to Settings > Devices & services > Add integration > Tuya Repair.
4. Choose the device if asked, then enter the WiFi it uses.

Without HACS, copy `custom_components/tuya_repair` to `/config/custom_components/` and restart
instead of steps 1 and 2.

Before asking for your WiFi, setup asks Tuya for an unused pairing token and reads your scenes.
It changes nothing. If it saves, press **Test scene repair** next. If it says "Tuya said no",
copy the reasons it lists.

## If Tuya refuses that sign-in

That screen then offers "Use a Tuya cloud project instead":

1. Sign in at https://iot.tuya.com and create a project under Cloud. Set Development Method to
   "Smart Home" and pick the data center for the region of your Smart Life account.
2. Make sure the project has the IoT Core service.
3. Open that project and click its own Devices tab, along the top of the project page. Choose
   Link App Account (older pages say "Link Tuya App Account"), then Add App Account. Scan the
   code with Smart Life and confirm.
4. Copy the Access ID and Access Secret from the project's Overview.

## What you get

- **Status** sensor. "Asking to be paired" means Home Assistant can hear the device waiting for
  setup. The next time the device is removed, this is the thing to look at.
- **Re-add now** button, for trying again by hand.
- **Test scene repair** button. It creates a tap-to-run scene called "Tuya Repair test", changes
  it and deletes it. It is never run, so nothing is fed.
- A notification after each re-add, listing any scene that could not be repaired.
- **Download diagnostics**, from the integration's three-dot menu: how Tuya describes your scenes
  right now, including inactive ones. Passwords and keys are left out. Scene and device names
  are not.

If you add the device back with your phone instead, its scenes are still repaired.

If Status stays on "Watching" after the device was removed, the device is not asking to be
paired by itself. Hold its setup button once and see whether the status changes.

## Good to know

- Scenes are saved every 6 hours while the device works. One you edited after the last save is
  left alone and reported, and one you deleted stays deleted.
- A scene goes back to being on or off as it was when saved.
- Your WiFi password is kept in Home Assistant's own storage, and so is in its backups. So is
  the Access Secret, if you use a cloud project.
- WiFi details are sent encrypted first. If the device ignores that, they are sent unencrypted
  over Bluetooth for a few seconds. To prevent that, choose Reconfigure in the integration's
  menu and turn off "Allow an unencrypted Bluetooth fallback". Automatic re-adding and scene
  repair can be turned off there too.

## Tests

Passed on Home Assistant 2026.2.3 and 2026.10.4. `tests/build_firmware.sh` builds the
device side from Tuya's published code (github.com/tuya/TuyaOpen-Core). The Tuya servers and the
Bluetooth radio are simulated.

This project is not affiliated with Tuya.
