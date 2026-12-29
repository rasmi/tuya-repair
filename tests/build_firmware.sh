#!/bin/sh
# Builds Tuya's own device-side Bluetooth code into a test library.
# usage: build_firmware.sh <TuyaOpen-Core checkout with submodules> <output.so>
set -e
src=$1 out=$2 here=$(cd "$(dirname "$0")" && pwd)
cd "$src"
inc=$(find port/linux iot-core third_party/cJSON third_party/core* third_party/backoff* -name '*.h' -printf '-I%h\n' | grep -v /test | sort -u)
gcc -shared -fPIC -w -o "$out" "$here/firmware_shim.c" \
  iot-core/ble/ble_mgr.c iot-core/ble/ble_cryption.c iot-core/ble/ble_trsmitr.c iot-core/ble/ble_channel.c iot-core/ble/ble_netcfg.c \
  iot-core/utilities/crc_16.c iot-core/utilities/mix_method.c third_party/cJSON/cJSON.c \
  $inc -Ithird_party/mbedtls/include -Wl,--no-undefined -lcrypto
