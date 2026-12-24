#!/usr/bin/env bash
# DeviceBridge:v1 Linux device uninstaller (/opt/device-bridge/uninstall.sh). Run as root.
set -euo pipefail

readonly MARKER='DeviceBridge:v1'
readonly MARKER_LINE='# DeviceBridge:v1'
# passwd GECOS cannot contain ':', so the account marker uses spaces.
readonly ACCOUNT_MARKER='DeviceBridge v1'
readonly ETC_DIR=/etc/device-bridge
readonly INSTALLED_ENV=/etc/device-bridge/installed.env
readonly OPT_DIR=/opt/device-bridge
readonly STATE_DIR=/var/lib/device-bridge
readonly SYSTEMD_DIR=/etc/systemd/system
readonly SUDOERS_FILE=/etc/sudoers.d/device-bridge
readonly SSHD_UNIT=device-bridge-sshd.service
readonly TUNNEL_UNIT=device-bridge-tunnel.service

readonly RE_ENV_LINE='^[A-Z_]+=[A-Za-z0-9._:+-]*$'
readonly RE_DEVICE_ID='^[a-z][a-z0-9-]{1,31}$'
readonly RE_DEVICE_USER='^wdb[a-f0-9]{10}$'

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
warn() { printf 'warning: %s\n' "$*" >&2; }
info() { printf '%s\n' "$*"; }

usage() {
    printf 'usage: %s [--yes] [--purge-workspaces]\n' "$(basename -- "$0")"
}

refuse_symlink() {
    if [[ -L $1 ]]; then
        die "refusing to touch symlink: $1"
    fi
}

has_marker() {
    [[ -f $1 && ! -L $1 && "$(head -n 1 -- "$1")" == "$MARKER_LINE" ]]
}

validate_env_file() {
    local line
    local -a lines=()
    mapfile -t lines <"$INSTALLED_ENV"
    for line in "${lines[@]}"; do
        [[ $line =~ $RE_ENV_LINE ]] || die 'installed.env is malformed; nothing removed'
    done
}

# Prints the value of KEY (empty when absent or duplicated).
env_get() {
    local key=$1 line count=0 value=''
    local -a lines=()
    mapfile -t lines <"$INSTALLED_ENV"
    for line in "${lines[@]}"; do
        if [[ $line == "$key="* ]]; then
            count=$((count + 1))
            value=${line#"$key="}
        fi
    done
    if (( count == 1 )); then
        printf '%s\n' "$value"
    fi
    return 0
}

remove_units() {
    local unit path
    for unit in "$TUNNEL_UNIT" "$SSHD_UNIT"; do
        path=$SYSTEMD_DIR/$unit
        refuse_symlink "$path"
        if [[ -e $path ]]; then
            if has_marker "$path"; then
                systemctl disable --now "$unit" >/dev/null 2>&1 || warn "could not stop $unit"
                rm -f -- "$path"
            else
                warn "$path lacks the DeviceBridge marker; left in place"
            fi
        fi
    done
    systemctl daemon-reload >/dev/null 2>&1 || true
}

remove_sudoers() {
    refuse_symlink "$SUDOERS_FILE"
    if [[ -e $SUDOERS_FILE ]]; then
        if has_marker "$SUDOERS_FILE"; then
            rm -f -- "$SUDOERS_FILE"
        else
            warn "$SUDOERS_FILE lacks the DeviceBridge marker; left in place"
        fi
    fi
}

main() {
    local assume_yes=0 purge=0 arg answer device_id device_user disabled entry gecos
    for arg in "$@"; do
        case $arg in
            --yes) assume_yes=1 ;;
            --purge-workspaces) purge=1 ;;
            -h|--help) usage; exit 0 ;;
            *) usage >&2; die "unknown argument: $arg" ;;
        esac
    done
    if [[ $(id -u) -ne 0 ]]; then
        die 'uninstall.sh must run as root'
    fi
    if [[ ! -e $INSTALLED_ENV && ! -e $ETC_DIR && ! -e $OPT_DIR ]]; then
        info 'No DeviceBridge installation found; nothing to do.'
        exit 0
    fi
    [[ -e $INSTALLED_ENV ]] || die "installed.env is missing but $ETC_DIR or $OPT_DIR exists; inspect and remove manually"
    refuse_symlink "$INSTALLED_ENV"
    [[ -f $INSTALLED_ENV ]] || die 'installed.env is not a regular file'
    validate_env_file
    [[ $(env_get MANAGED_BY) == "$MARKER" ]] || die 'installed.env ownership marker mismatch; nothing removed'
    device_id=$(env_get DEVICE_ID)
    device_user=$(env_get DEVICE_USER)
    disabled=$(env_get DISABLED_NEW_SYSTEM_SSH)
    [[ $device_id =~ $RE_DEVICE_ID ]] || die 'installed.env: invalid DEVICE_ID; nothing removed'
    [[ $device_user =~ $RE_DEVICE_USER ]] || die 'installed.env: invalid DEVICE_USER; nothing removed'

    if entry=$(getent passwd "$device_user"); then
        gecos=$(printf '%s' "$entry" | cut -d: -f5)
        [[ $gecos == "$ACCOUNT_MARKER $device_id" ]] || die "account $device_user is not owned by this bundle; nothing removed"
    fi
    refuse_symlink "$ETC_DIR"
    refuse_symlink "$OPT_DIR"
    refuse_symlink "$STATE_DIR"

    if (( ! assume_yes )); then
        printf 'Remove DeviceBridge device %s? Type YES to continue: ' "$device_id" >&2
        IFS= read -r answer || answer=''
        if [[ $answer != YES ]]; then
            info 'Aborted; nothing removed.'
            exit 0
        fi
    fi

    remove_units
    remove_sudoers
    if entry=$(getent passwd "$device_user"); then
        # Sessions or jobs started by the controller would make userdel fail.
        if command -v loginctl >/dev/null 2>&1; then
            loginctl terminate-user "$device_user" >/dev/null 2>&1 || true
        fi
        pkill -KILL -u "$device_user" >/dev/null 2>&1 || true
        sleep 1
        userdel "$device_user" || die "could not remove account $device_user; installed.env kept so uninstall can be retried"
    fi
    if (( purge )); then
        if [[ -e $STATE_DIR ]]; then
            rm -rf -- "$STATE_DIR"
        fi
    fi
    if [[ -e $ETC_DIR ]]; then
        rm -rf -- "$ETC_DIR"
    fi
    if [[ -e $OPT_DIR ]]; then
        rm -rf -- "$OPT_DIR"
    fi

    info 'Bridge units, sudoers entry, managed account, keys and installed state were removed.'
    if (( purge )); then
        info 'Workspaces were purged as requested.'
    else
        info 'Workspaces were kept under /var/lib/device-bridge/home (use --purge-workspaces to delete them).'
    fi
    if [[ $disabled == 1 ]]; then
        info 'Note: install disabled the system OpenSSH service. It was left disabled; re-enable it manually if wanted.'
    fi
    info "Ask the controller to revoke the relay grant for $device_id."
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
