#!/bin/bash
# DeviceBridge:v1 generic Linux bootstrap. The URL in this file is private.
set -euo pipefail

installation_complete() {
    local state=/etc/device-bridge/installed.env
    local config=/etc/device-bridge/device.json
    [[ -f "$state" && ! -L "$state" && -s "$config" && ! -L "$config" ]] \
        && [[ $(stat -c %u -- "$state") == 0 && $(stat -c %u -- "$config") == 0 ]] \
        && grep -Fxq 'MANAGED_BY=DeviceBridge:v1' "$state"
}

# Define the whole script before invoking main: truncated downloads execute nothing.
main() {
    local register_url=@REGISTER_URL@
    local admin_access=@ADMIN_ACCESS@
    local pending=/var/lib/device-bridge-bootstrap
    local request_id bundle tool
    if [[ $(id -u) != 0 ]]; then
        printf '%s\n' 'DeviceBridge: run the installation command with sudo bash (or as root).' >&2
        return 1
    fi
    if [[ ! -d /run/systemd/system ]]; then
        printf '%s\n' 'DeviceBridge: this installer requires a running systemd system.' >&2
        return 1
    fi
    # Root sessions reached through automation may omit administrative tools.
    export PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin
    for tool in curl base64 sha256sum tar gzip mktemp stat hostname tr od flock grep; do
        if ! command -v "$tool" >/dev/null 2>&1; then
            printf 'DeviceBridge: missing required tool: %s\n' "$tool" >&2
            return 1
        fi
    done
    if installation_complete; then
        printf '%s\n' 'DeviceBridge is already installed on this device. No new identity was registered.'
        printf '%s\n' 'For diagnostics, run: sudo /opt/device-bridge/diagnose.sh'
        return 0
    fi
    if [[ -e /etc/device-bridge/device.json || -L /etc/device-bridge/device.json \
        || -e /etc/device-bridge/installed.env || -L /etc/device-bridge/installed.env ]]; then
        printf '%s\n' 'DeviceBridge: incomplete or unsafe existing installation; no new identity was registered.' >&2
        printf '%s\n' 'Run /opt/device-bridge/diagnose.sh and repair or uninstall the existing installation first.' >&2
        return 1
    fi
    umask 077
    if [[ -L "$pending" || ( -e "$pending" && ! -d "$pending" ) ]]; then
        printf '%s\n' 'DeviceBridge: refusing an unsafe bootstrap state path.' >&2
        return 1
    fi
    mkdir -p -- "$pending"
    if [[ $(stat -c %u -- "$pending") != 0 ]]; then
        printf '%s\n' 'DeviceBridge: bootstrap state must be owned by root.' >&2
        return 1
    fi
    chmod 0700 -- "$pending"
    if [[ -L "$pending/lock" || ( -e "$pending/lock" && ! -f "$pending/lock" ) ]]; then
        printf '%s\n' 'DeviceBridge: refusing an unsafe bootstrap lock.' >&2
        return 1
    fi
    exec 9>>"$pending/lock"
    if ! flock -n 9; then
        printf '%s\n' 'DeviceBridge: another installation is already running.' >&2
        return 1
    fi
    if [[ -L "$pending/request-id" || ( -e "$pending/request-id" && ! -f "$pending/request-id" ) ]]; then
        printf '%s\n' 'DeviceBridge: refusing an unsafe bootstrap request ID.' >&2
        return 1
    fi
    if [[ -f "$pending/request-id" ]]; then
        IFS= read -r request_id < "$pending/request-id"
        if [[ ! $request_id =~ ^[a-f0-9]{32}$ || $(stat -c %u -- "$pending/request-id") != 0 ]]; then
            printf '%s\n' 'DeviceBridge: invalid saved bootstrap request ID; contact the controller administrator.' >&2
            return 1
        fi
    else
        request_id=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
        [[ $request_id =~ ^[a-f0-9]{32}$ ]] || return 1
        printf '%s\n' "$request_id" > "$pending/request-id"
    fi
    if [[ $admin_access == true ]]; then
        printf '%s\n' 'DeviceBridge: enrolling with administrator access (passwordless sudo for the dedicated account).'
    else
        printf '%s\n' 'DeviceBridge: enrolling with a dedicated ordinary account.'
    fi
    bundle=$(mktemp "$pending/onboarding.XXXXXXXX.sh")
    chmod 0600 -- "$bundle"
    DEVICE_BRIDGE_BOOTSTRAP_BUNDLE=$bundle
    trap 'rm -f -- "$DEVICE_BRIDGE_BOOTSTRAP_BUNDLE"' EXIT
    trap 'exit 130' INT TERM HUP
    if ! curl --fail --silent --show-error --proto '=https' --tlsv1.2 \
        --connect-timeout 15 --max-time 180 \
        --data-urlencode "request_id=$request_id" \
        --data-urlencode "hostname=$(hostname)" \
        --output "$bundle" "$register_url"; then
        printf '%s\n' 'DeviceBridge: registration/download failed. Run the same command again to retry the same identity.' >&2
        return 1
    fi
    if ! /bin/bash "$bundle" < /dev/null; then
        printf '%s\n' 'DeviceBridge: installation failed. The request ID was retained for retry.' >&2
        return 1
    fi
    if ! installation_complete; then
        printf '%s\n' 'DeviceBridge: installer did not produce a valid completion record. The request ID was retained for retry.' >&2
        return 1
    fi
    rm -f -- "$bundle" "$pending/request-id" "$pending/lock"
    rmdir -- "$pending"
    trap - EXIT INT TERM HUP
    printf '%s\n' 'DeviceBridge installed. Services start automatically; the installation terminal can be closed.'
}

main "$@"
# DeviceBridge bootstrap end
