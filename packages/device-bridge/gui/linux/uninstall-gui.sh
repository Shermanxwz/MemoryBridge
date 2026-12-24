#!/usr/bin/env bash
# DeviceBridgeGui:v1 Linux uninstaller (preserves primary Device-Bridge SSH).
set -euo pipefail

readonly GUI_MARKER='# DeviceBridgeGui:v1'
readonly SYSTEMD_DIR='/etc/systemd/system'
readonly GUI_UNIT='device-bridge-gui.service'
readonly TUNNEL_UNIT='device-bridge-gui-tunnel.service'

if [[ $(id -u) -ne 0 ]]; then
    printf 'error: uninstall-gui.sh must run as root\n' >&2
    exit 1
fi

for unit in "$GUI_UNIT" "$TUNNEL_UNIT"; do
    path="$SYSTEMD_DIR/$unit"
    if [[ -f $path && ! -L $path && $(head -n 1 -- "$path") == "$GUI_MARKER" ]]; then
        systemctl disable --now "$unit" 2>/dev/null || true
        rm -f -- "$path"
    fi
done
systemctl daemon-reload 2>/dev/null || true

rm -rf -- /etc/device-bridge-gui /opt/device-bridge-gui /opt/device-bridge-cua
printf 'Removed Device-Bridge GUI. Primary Device-Bridge SSH was preserved.\n'
