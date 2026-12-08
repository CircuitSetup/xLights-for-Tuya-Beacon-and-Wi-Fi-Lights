#!/bin/sh
# Overlay the two already-installed HA local add-ons without changing their data or launchers.
set -eu

src=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
mqtt_only=false
if [ "${1:-}" = "--mqtt-only" ]; then
    mqtt_only=true
    shift
fi
root=${1:-/local_apps}
if [ "$#" -eq 0 ] && [ ! -d "$root/tuya_beacon_p2_lamps" ]; then
    root=/addons
fi
bridge=$root/tuya_beacon_p2_lamps
mqtt=$root/tuya_beacon_p2_mqtt
check_addon() {
    addon=$1
    grep -Eq "^slug: [\"']?$(basename "$addon")[\"']?[[:space:]]*$" "$addon/config.yaml" || { echo "Unexpected slug in $addon" >&2; exit 1; }
    [ -f "$2" ] || { echo "Missing installed add-on file: $2" >&2; exit 1; }
}
check_addon "$mqtt" "$mqtt/beacon_mqtt.py"
# Generate both manifests before replacing anything. Re-running is safe.
stage=$(mktemp -d)
trap 'rm -f "$stage/bridge.yaml" "$stage/mqtt.yaml" "$stage/Dockerfile"; rmdir "$stage"' EXIT
if [ "$mqtt_only" = false ]; then
    check_addon "$bridge" "$bridge/app/tuya_beacon_bridge/bridge.py"
    awk '
    /^version:/ {print "version: \"0.5.3\""; versions++; next}
    /^  repeat_count:/ {next}
    {print}
    /^  transmit_seconds:/ {
        if ($0 ~ /float\(/) {print "  repeat_count: int(1,5)"; schemas++}
        else {print "  repeat_count: 2"; defaults++}
    }
    END {if (versions != 1 || schemas != 1 || defaults != 1) exit 1}
' "$bridge/config.yaml" > "$stage/bridge.yaml"
fi
awk '/^version:/ {print "version: \"1.4.1\""; n++; next} {print} END {if(n != 1) exit 1}' "$mqtt/config.yaml" > "$stage/mqtt.yaml"
cp "$mqtt/Dockerfile" "$stage/Dockerfile"
if ! grep -Fxq 'COPY LICENSE /app/LICENSE' "$stage/Dockerfile"; then
    printf '\nCOPY LICENSE /app/LICENSE\n' >> "$stage/Dockerfile"
fi
if ! grep -Eq '^COPY .*settings\.py|^COPY \. ' "$stage/Dockerfile"; then
    cat >> "$stage/Dockerfile" <<'EOF'

COPY settings.py /tmp/beacon-service-settings.py
RUN python3 -c 'import os,shutil,sysconfig; p="/tmp/beacon-service-settings.py"; shutil.copyfile(p,sysconfig.get_path("purelib")+"/settings.py"); os.unlink(p)'
EOF
fi

install_file() {
    cp "$1" "$2.new"
    mv -f "$2.new" "$2"
}
if [ "$mqtt_only" = false ]; then
    package=$src/bridge-patch/tuya_beacon_bridge
    for file in __init__ bridge inventory mgmt node_discovery protocol; do
        install_file "$package/$file.py" "$bridge/app/tuya_beacon_bridge/$file.py"
    done
    install_file "$package/management.py" "$bridge/app/tuya_beacon_bridge/http_api.py"
    install_file "$src/bridge-patch/LICENSE-upstream" "$bridge/app/LICENSE-upstream"
    install_file "$stage/bridge.yaml" "$bridge/config.yaml"
fi
install_file "$src/mqtt/beacon_mqtt.py" "$mqtt/beacon_mqtt.py"
install_file "$src/mqtt/settings.py" "$mqtt/settings.py"
install_file "$src/mqtt/LICENSE" "$mqtt/LICENSE"
install_file "$stage/Dockerfile" "$mqtt/Dockerfile"
install_file "$stage/mqtt.yaml" "$mqtt/config.yaml"
echo "Staged the guided setup update. Reload the app store, then update Bridge before MQTT."
