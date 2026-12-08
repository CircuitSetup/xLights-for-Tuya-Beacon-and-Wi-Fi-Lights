#!/bin/sh
# Stage distributable files only. App options, private pairing and counters live outside these directories.
set -eu
src=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
config=${HA_CONFIG_DIR:-/config}
[ -d "$config" ] || { echo "Set HA_CONFIG_DIR to the Home Assistant configuration directory." >&2; exit 1; }
mode=${1:-local}
case "$mode" in local|--integration-only|--dmx-only) ;; *) echo "Usage: sh tools/install-ha.sh [--integration-only|--dmx-only]" >&2; exit 2;; esac
apps=${APPS_DIR:-/local_apps}
if [ -z "${APPS_DIR:-}" ] && [ ! -d "$apps" ]; then apps=/addons; fi
if [ "$mode" = local ] && [ ! -d "$apps" ]; then echo "Local apps directory is unavailable." >&2; exit 1; fi
umask 022
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
components=$config/custom_components
mkdir -p "$components"
dmx=$components/dmx
if [ -e "$dmx" ]; then
    grep -Eq '"version"[[:space:]]*:[[:space:]]*"v1\.0\.0-BETA\.14"' "$dmx/manifest.json" || {
        echo "An existing DMX integration has a different version. This release is tested with v1.0.0-BETA.14." >&2; exit 1; }
else
    archive=$tmp/dmx.tar.gz
    wget -qO "$archive" https://codeload.github.com/Breina/ha-artnet-led/tar.gz/772d2a80280150253e7fb9cc158f722ccaadf18c
    echo "5bc60ac36d6ef05b76721289a4309916bf1f255525704c3524ca270716d3d0b1  $archive" | sha256sum -c -
    tar -xzf "$archive" -C "$tmp"
    cp -R "$tmp"/ha-artnet-led-*/custom_components/dmx "$tmp/dmx"
    cp "$tmp"/ha-artnet-led-*/LICENSE "$tmp/dmx/LICENSE"
fi
if [ "$mode" = local ]; then
    bridge=$apps/tuya_beacon_p2_lamps
    mqtt=$apps/tuya_beacon_p2_mqtt
    if [ -f "$bridge/app/tuya_beacon_bridge/bridge.py" ]; then
        sh "$src/tools/stage-ha-addons.sh" "$apps"
    else
        for name in tuya_beacon_p2_lamps tuya_beacon_p2_mqtt; do
            if [ -e "$apps/$name" ]; then
                [ -f "$apps/$name/.beacon-guided-package" ] || {
                    echo "Unrecognized existing app directory $apps/$name; files were preserved." >&2; exit 1; }
            fi
        done
        for pair in "bridge-patch $bridge" "mqtt $mqtt"; do
            folder=${pair%% *}; dest=${pair#* }
            mkdir -p "$dest"
            cp "$src/$folder"/*.py "$src/$folder/Dockerfile" "$dest/"
            if [ "$folder" = bridge-patch ]; then
                mkdir -p "$dest/tuya_beacon_bridge"
                cp "$src/$folder/tuya_beacon_bridge/"*.py "$dest/tuya_beacon_bridge/"
                cp "$src/$folder/LICENSE-upstream" "$dest/"
            else
                cp "$src/$folder/LICENSE" "$dest/"
            fi
            cp "$src/$folder/config.yaml" "$dest/config.yaml"
            touch "$dest/.beacon-guided-package"
        done
    fi
fi
if [ ! -d "$dmx" ]; then cp -R "$tmp/dmx" "$dmx"; fi
if [ "$mode" = --dmx-only ]; then
    echo "DMX receiver is ready. Restart Home Assistant Core after checking the configuration."
    exit 0
fi
mkdir -p "$components/xlights_beacon"
cp -R "$src/homeassistant/custom_components/xlights_beacon/." "$components/xlights_beacon/"
echo "Component staged. Restart Home Assistant Core after checking the configuration."
if [ "$mode" = local ]; then echo "Reload the app store. Install or update Bridge first, then MQTT."; fi
