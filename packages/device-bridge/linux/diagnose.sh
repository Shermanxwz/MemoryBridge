#!/usr/bin/env bash
# DeviceBridge:v1 Linux device diagnostics (read-only). Prints no private key material.
set -euo pipefail

readonly MARKER='DeviceBridge:v1'
readonly KEYS_DIR=/etc/device-bridge/keys
readonly INSTALLED_ENV=/etc/device-bridge/installed.env
readonly SSHD_UNIT=device-bridge-sshd.service
readonly TUNNEL_UNIT=device-bridge-tunnel.service
readonly LOCAL_PORT=22122
readonly RE_ENV_LINE='^[A-Z_]+=[A-Za-z0-9._:+-]*$'

die() { printf 'error: %s\n' "$*" >&2; exit 1; }

section() { printf '\n== %s ==\n' "$*"; }

main() {
    local unit active enabled out tmpdir
    if [[ $(id -u) -ne 0 ]]; then
        die 'diagnose.sh must run as root'
    fi
    if [[ -L $INSTALLED_ENV ]]; then
        die 'installed.env is a symlink; refusing to read it'
    fi
    if [[ ! -f $INSTALLED_ENV ]]; then
        printf 'No DeviceBridge installation found (no %s).\n' "$INSTALLED_ENV"
        exit 0
    fi
    local line
    local -a lines=()
    mapfile -t lines <"$INSTALLED_ENV"
    for line in "${lines[@]}"; do
        [[ $line =~ $RE_ENV_LINE ]] || die 'installed.env is malformed'
    done
    if [[ ${lines[0]} != "MANAGED_BY=$MARKER" ]]; then
        die 'installed.env ownership marker mismatch'
    fi

    section 'installed.env'
    printf '%s\n' "${lines[@]}"

    section 'units'
    for unit in "$SSHD_UNIT" "$TUNNEL_UNIT"; do
        active=$(systemctl is-active "$unit" 2>/dev/null || true)
        enabled=$(systemctl is-enabled "$unit" 2>/dev/null || true)
        printf '%s: active=%s enabled=%s\n' "$unit" "${active:-unknown}" "${enabled:-unknown}"
    done

    section 'local listener'
    if command -v ss >/dev/null 2>&1; then
        out=$(ss -ltnH "sport = :$LOCAL_PORT" 2>/dev/null || true)
    elif (exec 3<>"/dev/tcp/127.0.0.1/$LOCAL_PORT") 2>/dev/null; then
        out="127.0.0.1:$LOCAL_PORT"
    else
        out=''
    fi
    if [[ $out == *"127.0.0.1:$LOCAL_PORT"* ]]; then
        printf '127.0.0.1:%s is listening\n' "$LOCAL_PORT"
    else
        printf '127.0.0.1:%s is NOT listening\n' "$LOCAL_PORT"
    fi

    section 'journal (last 30 lines per unit)'
    for unit in "$SSHD_UNIT" "$TUNNEL_UNIT"; do
        printf -- '--- %s ---\n' "$unit"
        journalctl -u "$unit" -n 30 --no-pager 2>/dev/null || printf '(no journal available)\n'
    done

    section 'fingerprints (public material only)'
    if [[ -f $KEYS_DIR/host.key && ! -L $KEYS_DIR/host.key ]]; then
        tmpdir=$(mktemp -d)
        if ssh-keygen -y -f "$KEYS_DIR/host.key" </dev/null >"$tmpdir/host.pub" 2>/dev/null; then
            printf 'host key: '
            ssh-keygen -lf "$tmpdir/host.pub" || true
        else
            printf 'host key: unavailable\n'
        fi
        rm -rf -- "$tmpdir"
    else
        printf 'host key: missing\n'
    fi
    if [[ -f $KEYS_DIR/relay_known_hosts && ! -L $KEYS_DIR/relay_known_hosts ]]; then
        printf 'relay pin: '
        ssh-keygen -lf "$KEYS_DIR/relay_known_hosts" || printf 'unavailable\n'
    else
        printf 'relay pin: missing\n'
    fi
    exit 0
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
