#!/usr/bin/env bash
# DeviceBridge:v1 Linux device installer.
# Run as root from the extracted onboarding bundle (the directory holding device.json).
set -euo pipefail

readonly MARKER='DeviceBridge:v1'
readonly MARKER_LINE='# DeviceBridge:v1'
# passwd GECOS cannot contain ':', so the account marker uses spaces.
readonly ACCOUNT_MARKER='DeviceBridge v1'
readonly ETC_DIR=/etc/device-bridge
readonly KEYS_DIR=/etc/device-bridge/keys
readonly INSTALLED_ENV=/etc/device-bridge/installed.env
readonly OPT_DIR=/opt/device-bridge
readonly STATE_DIR=/var/lib/device-bridge
readonly HOME_DIR=/var/lib/device-bridge/home
readonly WORKSPACE_DIR=/var/lib/device-bridge/home/workspaces
readonly SYSTEMD_DIR=/etc/systemd/system
readonly SUDOERS_FILE=/etc/sudoers.d/device-bridge
readonly SSHD_CONFIG=/etc/device-bridge/sshd_config
readonly SSHD_UNIT=device-bridge-sshd.service
readonly TUNNEL_UNIT=device-bridge-tunnel.service
readonly LOCAL_PORT=22122
readonly -a REQUIRED_FILES=(device.json keys/tunnel.key keys/host.key keys/authorized_keys
    keys/relay_known_hosts install.sh uninstall.sh diagnose.sh)
readonly -a SYSTEM_SSH_UNITS=(ssh.service ssh.socket sshd.service)
# name:type pairs; type is s (string), n (number) or b (boolean).
readonly -a DEVICE_SCHEMA=(SchemaVersion:n Platform:s DeviceId:s RelayHost:s RelayPort:n RelayUser:s
    ReversePort:n LocalPort:n DeviceUser:s AdminAccess:b CreatedUtc:s InstallBeforeUtc:s)

readonly RE_JSON_LINE='^  "([A-Za-z]+)": ("[^"\\]*"|-?[0-9]+|true|false)(,?)$'
readonly RE_MANIFEST_LINE='^    "([^"\\]+)": "([0-9a-f]{64})"(,?)$'
readonly RE_ENV_LINE='^[A-Z_]+=[A-Za-z0-9._:+-]*$'
readonly RE_NAME='^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$'
readonly RE_DEVICE_ID='^[a-z][a-z0-9-]{1,31}$'
readonly RE_RELAY_HOST='^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$'
readonly RE_DEVICE_USER='^wdb[a-f0-9]{10}$'
readonly RE_NUMBER='^[0-9]{1,5}$'
readonly RE_TIMESTAMP='^[0-9][0-9TZ:.+ -]{9,39}$'

BUNDLE_DIR=''
REPAIR=0
FRESH=0
INSTALL_OK=0
CREATED_ETC=0
CREATED_OPT=0
CREATED_STATE_TOP=0
CREATED_ACCOUNT=0
WROTE_SUDOERS=0
DISABLED_NEW_SYSTEM_SSH=0
PREV_CREATED_USER=0
PREV_DISABLED_NEW_SYSTEM_SSH=0
DEVICE_ID=''
DEVICE_USER=''
ADMIN_ACCESS=''
RELAY_HOST=''
RELAY_PORT=''
REVERSE_PORT=''
INSTALL_BEFORE_UTC=''
SSH_BIN=''
APT_POLICY_PATH=''
APT_POLICY_INODE=''
declare -a WROTE_UNITS=()
declare -a TMP_FILES=()
declare -A MANIFEST_HASH=()

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
warn() { printf 'warning: %s\n' "$*" >&2; }
info() { printf '%s\n' "$*"; }

refuse_symlink() {
    if [[ -L $1 ]]; then
        die "refusing to touch symlink: $1"
    fi
}

# True when FILE is a regular, non-symlink file whose first line is the ownership marker.
has_marker() {
    [[ -f $1 && ! -L $1 && "$(head -n 1 -- "$1")" == "$MARKER_LINE" ]]
}

dir_is_empty() {
    [[ -z "$(find "$1" -mindepth 1 -maxdepth 1 -print -quit)" ]]
}

# Loopback listener check: iproute2 `ss` when present, otherwise bash's /dev/tcp.
port_listening() { # PORT
    if command -v ss >/dev/null 2>&1; then
        [[ $(ss -ltnH "sport = :$1") == *"127.0.0.1:$1"* ]]
    else
        (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
    fi
}

unit_exists() {
    systemctl cat "$1" >/dev/null 2>&1
}

in_range() { # VALUE MIN MAX
    [[ $1 =~ $RE_NUMBER ]] && (( 10#$1 >= $2 && 10#$1 <= $3 ))
}

# ---- flat JSON (device.json): one member per line, indent=2 ----------------

# Prints "key<TAB>type<TAB>value" for each member; fails on any unexpected line.
json_pairs() {
    local file=$1 i n line raw type value
    local -a lines=()
    mapfile -t lines <"$file" || return 1
    n=${#lines[@]}
    (( n >= 3 )) || return 1
    [[ ${lines[0]} == '{' && ${lines[n - 1]} == '}' ]] || return 1
    for (( i = 1; i < n - 1; i++ )); do
        line=${lines[i]}
        [[ $line =~ $RE_JSON_LINE ]] || return 1
        if (( i < n - 2 )); then
            [[ ${BASH_REMATCH[3]} == , ]] || return 1
        else
            [[ -z ${BASH_REMATCH[3]} ]] || return 1
        fi
        raw=${BASH_REMATCH[2]}
        if [[ $raw == \"*\" ]]; then
            type=s
            value=${raw:1:${#raw}-2}
        elif [[ $raw == true || $raw == false ]]; then
            type=b
            value=$raw
        else
            type=n
            value=$raw
        fi
        printf '%s\t%s\t%s\n' "${BASH_REMATCH[1]}" "$type" "$value"
    done
}

# json_field KEY FILE TYPE -> prints the value; fails unless KEY occurs once with TYPE.
json_field() {
    local key=$1 file=$2 want=$3 pairs k t v count=0 result=''
    pairs=$(json_pairs "$file") || return 1
    while IFS=$'\t' read -r k t v; do
        if [[ $k == "$key" ]]; then
            count=$((count + 1))
            result=$v
            [[ $t == "$want" ]] || return 1
        fi
    done <<<"$pairs"
    (( count == 1 )) || return 1
    printf '%s\n' "$result"
}

json_get() { # KEY FILE -> string/number/bool value (type-agnostic convenience wrapper)
    local key=$1 file=$2 pairs k t v count=0 result=''
    pairs=$(json_pairs "$file") || return 1
    while IFS=$'\t' read -r k t v; do
        if [[ $k == "$key" ]]; then
            count=$((count + 1))
            result=$v
        fi
    done <<<"$pairs"
    (( count == 1 )) || return 1
    printf '%s\n' "$result"
}

device_field() { # KEY TYPE; only call after validate_device_json succeeded
    json_field "$1" "$BUNDLE_DIR/device.json" "$2"
}

validate_device_json() {
    local file=$1 pairs k t v entry key want seen=' ' known
    pairs=$(json_pairs "$file") || die 'device.json is not a flat, controller-generated object'
    while IFS=$'\t' read -r k t v; do
        known=0
        for entry in "${DEVICE_SCHEMA[@]}"; do
            [[ ${entry%%:*} == "$k" ]] && known=1
        done
        (( known )) || die "device.json: unexpected key '$k'"
        [[ $seen != *" $k "* ]] || die "device.json: duplicate key '$k'"
        seen+="$k "
    done <<<"$pairs"
    for entry in "${DEVICE_SCHEMA[@]}"; do
        key=${entry%%:*}
        want=${entry##*:}
        [[ $seen == *" $key "* ]] || die "device.json: missing key '$key'"
        json_field "$key" "$file" "$want" >/dev/null || die "device.json: bad type or duplicate for '$key'"
    done
}

load_device_config() {
    local file=$BUNDLE_DIR/device.json
    refuse_symlink "$file"
    validate_device_json "$file"
    [[ $(device_field SchemaVersion n) == 1 ]] || die 'device.json: unsupported SchemaVersion'
    [[ $(device_field Platform s) == linux ]] || die 'device.json: Platform is not linux'
    DEVICE_ID=$(device_field DeviceId s)
    [[ $DEVICE_ID =~ $RE_DEVICE_ID ]] || die 'device.json: invalid DeviceId'
    RELAY_HOST=$(device_field RelayHost s)
    [[ $RELAY_HOST =~ $RE_RELAY_HOST ]] || die 'device.json: invalid RelayHost'
    [[ $(device_field RelayUser s) == wdb-relay ]] || die 'device.json: unexpected RelayUser'
    RELAY_PORT=$(device_field RelayPort n)
    in_range "$RELAY_PORT" 1 65535 || die 'device.json: RelayPort out of range'
    REVERSE_PORT=$(device_field ReversePort n)
    in_range "$REVERSE_PORT" 1024 65535 || die 'device.json: ReversePort out of range'
    [[ $(device_field LocalPort n) == "$LOCAL_PORT" ]] || die "device.json: LocalPort must be $LOCAL_PORT"
    DEVICE_USER=$(device_field DeviceUser s)
    [[ $DEVICE_USER =~ $RE_DEVICE_USER ]] || die 'device.json: invalid DeviceUser'
    ADMIN_ACCESS=$(device_field AdminAccess b)
    [[ $ADMIN_ACCESS == true || $ADMIN_ACCESS == false ]] || die 'device.json: invalid AdminAccess'
    [[ $(device_field CreatedUtc s) =~ $RE_TIMESTAMP ]] || die 'device.json: invalid CreatedUtc'
    INSTALL_BEFORE_UTC=$(device_field InstallBeforeUtc s)
    [[ $INSTALL_BEFORE_UTC =~ $RE_TIMESTAMP ]] || die 'device.json: invalid InstallBeforeUtc'
}

# ---- manifest.json: controller-generated, one entry per line ---------------

verify_manifest() {
    local manifest=$BUNDLE_DIR/manifest.json i n last line name hash comma req path actual part
    local -a lines=() parts=()
    refuse_symlink "$manifest"
    [[ -f $manifest ]] || die 'manifest.json is missing'
    mapfile -t lines <"$manifest"
    n=${#lines[@]}
    (( n >= 6 )) || die 'manifest.json is malformed'
    [[ ${lines[0]} == '{' ]] || die 'manifest.json: unexpected line 1'
    [[ ${lines[1]} == '  "SchemaVersion": 1,' ]] || die 'manifest.json: unsupported SchemaVersion'
    [[ ${lines[2]} == '  "Files": {' ]] || die 'manifest.json: unexpected Files header'
    [[ ${lines[n - 2]} == '  }' && ${lines[n - 1]} == '}' ]] || die 'manifest.json: unexpected footer'
    last=$((n - 3))
    for (( i = 3; i <= last; i++ )); do
        line=${lines[i]}
        [[ $line =~ $RE_MANIFEST_LINE ]] || die "manifest.json: unexpected line $((i + 1))"
        name=${BASH_REMATCH[1]}
        hash=${BASH_REMATCH[2]}
        comma=${BASH_REMATCH[3]}
        if (( i < last )); then
            [[ $comma == , ]] || die 'manifest.json: missing comma'
        else
            [[ -z $comma ]] || die 'manifest.json: trailing comma'
        fi
        [[ $name =~ $RE_NAME ]] || die 'manifest.json: unsafe entry name'
        [[ -z ${MANIFEST_HASH[$name]+x} ]] || die "manifest.json: duplicate entry $name"
        MANIFEST_HASH[$name]=$hash
    done
    for req in "${REQUIRED_FILES[@]}"; do
        [[ -n ${MANIFEST_HASH[$req]+x} ]] || die "manifest.json: missing required entry $req"
    done
    for name in "${!MANIFEST_HASH[@]}"; do
        IFS=/ read -r -a parts <<<"$name"
        path=$BUNDLE_DIR
        for part in "${parts[@]}"; do
            path+="/$part"
            refuse_symlink "$path"
        done
        [[ -f $path ]] || die "package entry is missing: $name"
        read -r actual _ < <(sha256sum -- "$path")
        [[ $actual == "${MANIFEST_HASH[$name]}" ]] || die "package verification failed: $name"
    done
}

# ---- installed.env ---------------------------------------------------------

validate_env_file() {
    local file=$1 line
    local -a lines=()
    mapfile -t lines <"$file"
    for line in "${lines[@]}"; do
        [[ $line =~ $RE_ENV_LINE ]] || die 'installed.env is malformed'
    done
}

# Prints the value of KEY (empty when absent or duplicated; callers compare against expectations).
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

# ---- preflight -------------------------------------------------------------

check_common_targets() {
    local unit path
    refuse_symlink "$ETC_DIR"
    refuse_symlink "$KEYS_DIR"
    refuse_symlink "$OPT_DIR"
    refuse_symlink "$STATE_DIR"
    refuse_symlink "$HOME_DIR"
    refuse_symlink "$WORKSPACE_DIR"
    refuse_symlink "$SUDOERS_FILE"
    for unit in "$SSHD_UNIT" "$TUNNEL_UNIT"; do
        path=$SYSTEMD_DIR/$unit
        refuse_symlink "$path"
        if [[ -e $path ]] && ! has_marker "$path"; then
            die "$path exists and is not DeviceBridge-owned"
        fi
    done
    if [[ -e $SUDOERS_FILE ]] && ! has_marker "$SUDOERS_FILE"; then
        if [[ $ADMIN_ACCESS == true ]]; then
            die "$SUDOERS_FILE exists and is not DeviceBridge-owned"
        fi
        warn "$SUDOERS_FILE exists and is not DeviceBridge-owned; leaving it alone"
    fi
}

check_fresh_install() {
    local entry gecos
    if [[ -e $ETC_DIR ]] && ! dir_is_empty "$ETC_DIR"; then
        die "$ETC_DIR exists without installed.env (partial install?); run uninstall.sh or remove it first"
    fi
    if [[ -e $OPT_DIR ]] && ! dir_is_empty "$OPT_DIR"; then
        die "$OPT_DIR exists and is not empty; run uninstall.sh or remove it first"
    fi
    if [[ -e $STATE_DIR ]] && [[ ! -d $STATE_DIR ]]; then
        die "$STATE_DIR exists and is not a directory"
    fi
    if entry=$(getent passwd "$DEVICE_USER"); then
        gecos=$(printf '%s' "$entry" | cut -d: -f5)
        [[ $gecos == "$ACCOUNT_MARKER $DEVICE_ID" ]] \
            || die "account $DEVICE_USER exists and is not owned by this bundle; refusing to modify it"
    fi
    if port_listening "$LOCAL_PORT"; then
        die "127.0.0.1:$LOCAL_PORT is already listening; no existing service was stopped"
    fi
    local before now
    before=$(date -u -d "$INSTALL_BEFORE_UTC" +%s 2>/dev/null) || die 'InstallBeforeUtc is not a parseable timestamp'
    now=$(date -u +%s)
    if (( now > before )); then
        die 'This onboarding bundle is older than seven days; generate a new device bundle'
    fi
}

check_existing_install() {
    local name rel installed_sha
    refuse_symlink "$INSTALLED_ENV"
    [[ -f $INSTALLED_ENV ]] || die 'installed.env is not a regular file'
    validate_env_file "$INSTALLED_ENV"
    [[ $(env_get MANAGED_BY) == "$MARKER" ]] || die 'installed.env ownership marker mismatch'
    [[ $(env_get DEVICE_ID) == "$DEVICE_ID" ]] \
        || die 'a different device identity is installed; uninstall it before changing identity'
    [[ $(env_get DEVICE_USER) == "$DEVICE_USER" ]] \
        || die 'the installed managed account differs; uninstall first'
    [[ $(env_get ADMIN_ACCESS) == "$ADMIN_ACCESS" ]] \
        || die 'AdminAccess differs from the installed identity; uninstall first'
    for name in tunnel.key host.key; do
        rel=keys/$name
        refuse_symlink "$KEYS_DIR/$name"
        [[ -f $KEYS_DIR/$name ]] || die "installed key is missing: $name"
        read -r installed_sha _ < <(sha256sum -- "$KEYS_DIR/$name")
        [[ $installed_sha == "${MANIFEST_HASH[$rel]}" ]] \
            || die 'identity key changed; refusing a silent re-pair. Uninstall first.'
    done
    if [[ $(env_get CREATED_USER) == 1 ]]; then
        PREV_CREATED_USER=1
    fi
    if [[ $(env_get DISABLED_NEW_SYSTEM_SSH) == 1 ]]; then
        PREV_DISABLED_NEW_SYSTEM_SSH=1
    fi
    REPAIR=1
}

preflight() {
    check_common_targets
    if [[ -e $INSTALLED_ENV ]]; then
        check_existing_install
    else
        check_fresh_install
    fi
}

require_commands() {
    local cmd
    for cmd in sha256sum systemctl getent useradd usermod install mktemp date head cut find stat ln; do
        command -v "$cmd" >/dev/null 2>&1 || die "required command not found: $cmd"
    done
}

# ---- filesystem / account / ssh steps --------------------------------------

ensure_dir() { # PATH MODE
    refuse_symlink "$1"
    mkdir -p -- "$1"
    chown root:root -- "$1"
    chmod "$2" -- "$1"
}

ensure_dirs() {
    ensure_dir "$ETC_DIR" 0711
    ensure_dir "$KEYS_DIR" 0711
    ensure_dir "$OPT_DIR" 0755
}

# Writes stdin to DEST via a temp file in the same directory, then renames over it.
atomic_write_text() { # DEST MODE
    local dest=$1 mode=$2 tmp
    refuse_symlink "$dest"
    tmp=$(mktemp -- "$(dirname -- "$dest")/.dbtmp.XXXXXX")
    TMP_FILES+=("$tmp")
    cat >"$tmp"
    chown root:root -- "$tmp"
    chmod "$mode" -- "$tmp"
    mv -f -- "$tmp" "$dest"
}

cleanup_apt_policy() {
    [[ -n $APT_POLICY_PATH ]] || return 0
    # Never remove a pre-existing or concurrently replaced system policy. The
    # ownership marker follows the shebang, so has_marker() is not applicable.
    if [[ -f $APT_POLICY_PATH && ! -L $APT_POLICY_PATH ]] \
        && [[ $(stat -c '%d:%i' -- "$APT_POLICY_PATH") == "$APT_POLICY_INODE" ]] \
        && [[ $(<"$APT_POLICY_PATH") == "$(printf '#!/bin/sh\n%s\nexit 101' "$MARKER_LINE")" ]]; then
        rm -f -- "$APT_POLICY_PATH" || return 1
    elif [[ -e $APT_POLICY_PATH || -L $APT_POLICY_PATH ]]; then
        warn 'Temporary apt policy was replaced or modified; leaving the new file untouched.'
    fi
    APT_POLICY_PATH=''
    APT_POLICY_INODE=''
}

apt_install_openssh() { # Optional path is for isolated regression fixtures only.
    local policy=${1:-/usr/sbin/policy-rc.d} tmp rc=0
    # Keep Debian maintainer scripts from starting a public sshd during the install window.
    if [[ ! -e $policy && ! -L $policy ]]; then
        tmp=$(mktemp -- "$(dirname -- "$policy")/.device-bridge-policy.XXXXXXXX")
        TMP_FILES+=("$tmp")
        printf '#!/bin/sh\n%s\nexit 101\n' "$MARKER_LINE" >"$tmp"
        chmod 0755 -- "$tmp"
        APT_POLICY_PATH=$policy
        APT_POLICY_INODE=$(stat -c '%d:%i' -- "$tmp")
        # Atomic, no-overwrite publication; an EXIT/signal trap can safely clean
        # the reserved inode even if interrupted immediately after this link.
        ln -- "$tmp" "$policy" || die 'apt policy changed concurrently; refusing to replace it'
    fi
    export DEBIAN_FRONTEND=noninteractive
    if ! apt-get install -y --no-install-recommends openssh-server openssh-client; then
        apt-get update && apt-get install -y --no-install-recommends openssh-server openssh-client || rc=1
    fi
    cleanup_apt_policy || die 'could not remove our temporary apt policy'
    (( rc == 0 )) || die 'apt-get install openssh-server failed'
}

install_openssh_package() {
    if command -v apt-get >/dev/null 2>&1; then
        apt_install_openssh /usr/sbin/policy-rc.d
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y openssh-server openssh-clients || die 'dnf install openssh-server failed'
    elif command -v yum >/dev/null 2>&1; then
        yum install -y openssh-server openssh-clients || die 'yum install openssh-server failed'
    elif command -v zypper >/dev/null 2>&1; then
        zypper --non-interactive install openssh || die 'zypper install openssh failed'
    elif command -v pacman >/dev/null 2>&1; then
        pacman -S --noconfirm --needed openssh || die 'pacman install openssh failed'
    elif command -v apk >/dev/null 2>&1; then
        apk add openssh-server openssh-client || die 'apk add openssh-server failed'
    else
        die 'no supported package manager found (apt-get, dnf, yum, zypper, pacman, apk)'
    fi
}

install_admin_dependencies() {
    [[ $ADMIN_ACCESS == true ]] || return 0
    if command -v sudo >/dev/null 2>&1 && command -v visudo >/dev/null 2>&1; then
        return 0
    fi
    info 'Installing sudo for the authorized administrator access...'
    if command -v apt-get >/dev/null 2>&1; then
        if ! DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends sudo; then
            if ! apt-get update || ! DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends sudo; then
                die 'apt-get install sudo failed'
            fi
        fi
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y sudo || die 'dnf install sudo failed'
    elif command -v yum >/dev/null 2>&1; then
        yum install -y sudo || die 'yum install sudo failed'
    elif command -v zypper >/dev/null 2>&1; then
        zypper --non-interactive install sudo || die 'zypper install sudo failed'
    elif command -v pacman >/dev/null 2>&1; then
        pacman -S --noconfirm --needed sudo || die 'pacman install sudo failed'
    elif command -v apk >/dev/null 2>&1; then
        apk add --no-cache sudo || die 'apk add sudo failed'
    else
        die 'administrator access requires sudo; install sudo with your package manager and retry'
    fi
    if ! command -v sudo >/dev/null 2>&1 || ! command -v visudo >/dev/null 2>&1; then
        die 'sudo/visudo is still missing after package install'
    fi
}

install_openssh() {
    local unit had_units=0
    for unit in "${SYSTEM_SSH_UNITS[@]}"; do
        if unit_exists "$unit"; then
            had_units=1
        fi
    done
    if [[ -x /usr/sbin/sshd ]] && command -v ssh >/dev/null 2>&1; then
        return 0
    fi
    info 'Installing the OpenSSH server package...'
    install_openssh_package
    [[ -x /usr/sbin/sshd ]] || die '/usr/sbin/sshd is still missing after package install'
    command -v ssh >/dev/null 2>&1 || die 'ssh client is still missing after package install'
    if (( had_units == 0 )); then
        # The package created the system ssh service; keep it off so no new public port opens.
        for unit in "${SYSTEM_SSH_UNITS[@]}"; do
            if unit_exists "$unit"; then
                systemctl disable --now "$unit" || die "could not disable system unit $unit"
                DISABLED_NEW_SYSTEM_SSH=1
            fi
        done
    fi
}

ensure_account() {
    local expected="$ACCOUNT_MARKER $DEVICE_ID" entry gecos uid gid kept_home=0
    if entry=$(getent passwd "$DEVICE_USER"); then
        gecos=$(printf '%s' "$entry" | cut -d: -f5)
        [[ $gecos == "$expected" ]] || die "account $DEVICE_USER is not owned by this bundle"
    else
        if [[ ! -e $STATE_DIR ]]; then
            CREATED_STATE_TOP=1
        fi
        ensure_dir "$STATE_DIR" 0755
        if [[ -d $HOME_DIR ]]; then kept_home=1; fi
        useradd --system --create-home --home-dir "$HOME_DIR" --shell /bin/bash \
            --comment "$expected" "$DEVICE_USER" || die "useradd $DEVICE_USER failed"
        CREATED_ACCOUNT=1
    fi
    usermod -L "$DEVICE_USER"
    uid=$(id -u "$DEVICE_USER")
    gid=$(id -g "$DEVICE_USER")
    ensure_dir "$STATE_DIR" 0755
    refuse_symlink "$HOME_DIR"
    mkdir -p -- "$HOME_DIR"
    if (( kept_home )); then
        # Workspaces kept by an earlier uninstall belong to this device's re-created account.
        chown -R -P "$uid:$gid" -- "$HOME_DIR"
    fi
    chown "$uid:$gid" -- "$HOME_DIR"
    chmod 0700 -- "$HOME_DIR"
    refuse_symlink "$WORKSPACE_DIR"
    mkdir -p -- "$WORKSPACE_DIR"
    chown "$uid:$gid" -- "$WORKSPACE_DIR"
    chmod 0700 -- "$WORKSPACE_DIR"
}

apply_admin_access() {
    local tmp="$ETC_DIR/sudoers.tmp"
    if [[ $ADMIN_ACCESS == true ]]; then
        warn 'This bundle authorizes administrator-level (passwordless sudo) commands on this device.'
        printf '%s\n%s ALL=(ALL:ALL) NOPASSWD: ALL\n' "$MARKER_LINE" "$DEVICE_USER" >"$tmp"
        TMP_FILES+=("$tmp")
        visudo -cf "$tmp" >/dev/null || die 'generated sudoers file failed visudo validation'
        refuse_symlink "$SUDOERS_FILE"
        install -m 0440 -o root -g root -- "$tmp" "$SUDOERS_FILE"
        WROTE_SUDOERS=1
        rm -f -- "$tmp"
    elif [[ -e $SUDOERS_FILE ]] && has_marker "$SUDOERS_FILE"; then
        rm -f -- "$SUDOERS_FILE"
    fi
}

place_file() { # SRC DEST MODE
    refuse_symlink "$2"
    install -m "$3" -o root -g root -- "$1" "$2"
}

install_files() {
    local read_hash expected
    place_file "$BUNDLE_DIR/keys/tunnel.key" "$KEYS_DIR/tunnel.key" 0600
    place_file "$BUNDLE_DIR/keys/host.key" "$KEYS_DIR/host.key" 0600
    place_file "$BUNDLE_DIR/keys/authorized_keys" "$KEYS_DIR/authorized_keys" 0644
    place_file "$BUNDLE_DIR/keys/relay_known_hosts" "$KEYS_DIR/relay_known_hosts" 0644
    place_file "$BUNDLE_DIR/device.json" "$ETC_DIR/device.json" 0644
    place_file "$BUNDLE_DIR/manifest.json" "$ETC_DIR/manifest.json" 0644
    place_file "$BUNDLE_DIR/install.sh" "$OPT_DIR/install.sh" 0755
    place_file "$BUNDLE_DIR/uninstall.sh" "$OPT_DIR/uninstall.sh" 0755
    place_file "$BUNDLE_DIR/diagnose.sh" "$OPT_DIR/diagnose.sh" 0755
    for expected in tunnel.key host.key; do
        read -r read_hash _ < <(sha256sum -- "$KEYS_DIR/$expected")
        [[ $read_hash == "${MANIFEST_HASH[keys/$expected]}" ]] || die "copied key failed verification: $expected"
    done
}

write_sshd_config() {
    install -d -m 0755 -o root -g root /run/sshd
    atomic_write_text "$SSHD_CONFIG" 0644 <<EOF
# DeviceBridge:v1 dedicated loopback sshd
Port $LOCAL_PORT
ListenAddress 127.0.0.1
HostKey $KEYS_DIR/host.key
AuthorizedKeysFile $KEYS_DIR/authorized_keys
PidFile /run/device-bridge-sshd.pid
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AllowUsers $DEVICE_USER
AllowTcpForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
UsePAM yes
PrintMotd no
Subsystem sftp internal-sftp
EOF
    /usr/sbin/sshd -t -f "$SSHD_CONFIG" || die 'generated sshd configuration failed sshd -t'
}

write_unit() { # NAME (unit text on stdin)
    local dest=$SYSTEMD_DIR/$1
    atomic_write_text "$dest" 0644
    WROTE_UNITS+=("$1")
}

write_units() {
    SSH_BIN=$(command -v ssh)
    [[ $SSH_BIN == /* ]] || die 'ssh client path is not absolute'
    write_unit "$SSHD_UNIT" <<EOF
# DeviceBridge:v1
[Unit]
Description=DeviceBridge dedicated loopback sshd
After=network.target

[Service]
Type=simple
ExecStartPre=/bin/mkdir -p /run/sshd
ExecStartPre=/usr/sbin/sshd -t -f $SSHD_CONFIG
ExecStart=/usr/sbin/sshd -D -e -f $SSHD_CONFIG
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
    write_unit "$TUNNEL_UNIT" <<EOF
# DeviceBridge:v1
[Unit]
Description=DeviceBridge reverse tunnel to relay
After=network-online.target $SSHD_UNIT
Wants=network-online.target
Requires=$SSHD_UNIT
StartLimitIntervalSec=0

[Service]
Type=simple
ExecStart=$SSH_BIN -NT -F /dev/null -i $KEYS_DIR/tunnel.key -p $RELAY_PORT -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o HostKeyAlias=wdb-relay -o UserKnownHostsFile=$KEYS_DIR/relay_known_hosts -o GlobalKnownHostsFile=/dev/null -o ExitOnForwardFailure=yes -o ConnectTimeout=15 -o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o ForwardAgent=no -R 127.0.0.1:$REVERSE_PORT:127.0.0.1:$LOCAL_PORT wdb-relay@$RELAY_HOST
Restart=always
RestartSec=10
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes

[Install]
WantedBy=multi-user.target
EOF
}

wait_for_local_listener() {
    local i
    for (( i = 0; i < 20; i++ )); do
        if port_listening "$LOCAL_PORT"; then
            return 0
        fi
        sleep 0.5
    done
    return 1
}

start_services() {
    systemctl daemon-reload
    systemctl enable --now "$SSHD_UNIT"
    if (( REPAIR )); then
        systemctl restart "$SSHD_UNIT"
    fi
    wait_for_local_listener || die "dedicated sshd is not listening on 127.0.0.1:$LOCAL_PORT (see journalctl -u $SSHD_UNIT)"
    systemctl enable --now "$TUNNEL_UNIT"
    if (( REPAIR )); then
        systemctl restart "$TUNNEL_UNIT"
    fi
}

write_installed_env() {
    local created=0 disabled=0
    if (( CREATED_ACCOUNT || PREV_CREATED_USER )); then
        created=1
    fi
    if (( DISABLED_NEW_SYSTEM_SSH || PREV_DISABLED_NEW_SYSTEM_SSH )); then
        disabled=1
    fi
    atomic_write_text "$INSTALLED_ENV" 0600 <<EOF
MANAGED_BY=$MARKER
DEVICE_ID=$DEVICE_ID
DEVICE_USER=$DEVICE_USER
ADMIN_ACCESS=$ADMIN_ACCESS
INSTALLED_UTC=$(date -u +%Y-%m-%dT%H:%M:%SZ)
DISABLED_NEW_SYSTEM_SSH=$disabled
CREATED_USER=$created
EOF
}

# ---- rollback --------------------------------------------------------------

rollback_fresh() {
    local unit
    printf 'error: fresh install failed; rolling back what this run created\n' >&2
    for unit in "${WROTE_UNITS[@]+"${WROTE_UNITS[@]}"}"; do
        systemctl disable --now "$unit" >/dev/null 2>&1 || true
        rm -f -- "$SYSTEMD_DIR/$unit"
    done
    if (( ${#WROTE_UNITS[@]} > 0 )); then
        systemctl daemon-reload >/dev/null 2>&1 || true
    fi
    if (( WROTE_SUDOERS )); then
        rm -f -- "$SUDOERS_FILE"
    fi
    if (( CREATED_ACCOUNT )); then
        userdel "$DEVICE_USER" >/dev/null 2>&1 || warn "could not remove account $DEVICE_USER"
        rmdir -- "$WORKSPACE_DIR" 2>/dev/null || true
        rmdir -- "$HOME_DIR" 2>/dev/null || true
    fi
    if (( CREATED_STATE_TOP )); then
        rmdir -- "$STATE_DIR" 2>/dev/null || true
    fi
    if (( CREATED_ETC )) && [[ ! -L $ETC_DIR ]]; then
        rm -rf -- "$ETC_DIR"
    fi
    if (( CREATED_OPT )) && [[ ! -L $OPT_DIR ]]; then
        rm -rf -- "$OPT_DIR"
    fi
    printf 'Left in place: OpenSSH packages, /run/sshd' >&2
    if (( DISABLED_NEW_SYSTEM_SSH )); then
        printf '; system SSH units disabled by this run (still disabled)' >&2
    fi
    if [[ -d $STATE_DIR ]]; then
        printf '; %s (if it still has files)' "$STATE_DIR" >&2
    fi
    printf '\n' >&2
}

on_exit() {
    local rc=$?
    set +e
    if ! cleanup_apt_policy; then
        warn 'Could not remove our temporary apt policy; manual review is required.'
        if (( rc == 0 )); then rc=1; fi
    fi
    local f
    for f in "${TMP_FILES[@]+"${TMP_FILES[@]}"}"; do
        rm -f -- "$f"
    done
    if (( rc != 0 && FRESH == 1 && INSTALL_OK == 0 )); then
        rollback_fresh
    fi
    exit "$rc"
}

print_success() {
    info "Installed device: $DEVICE_ID"
    info 'Bridge services are enabled and started. This is NOT an end-to-end success claim.'
    info "Ask the controller to run: device-bridge status $DEVICE_ID"
    if (( DISABLED_NEW_SYSTEM_SSH || PREV_DISABLED_NEW_SYSTEM_SSH )); then
        info 'Note: the system OpenSSH service was disabled so no new public port is open; it stays disabled.'
    fi
    info 'Delete the onboarding installer file now; it contains device private keys.'
}

require_root_and_systemd() {
    if [[ $(id -u) -ne 0 ]]; then
        die 'install.sh must run as root'
    fi
    if [[ ! -d /run/systemd/system ]]; then
        die 'systemd is required (/run/systemd/system not found)'
    fi
}

main() {
    (( $# == 0 )) || die 'install.sh takes no arguments'
    require_root_and_systemd
    export PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin
    BUNDLE_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
    if [[ ! -f $BUNDLE_DIR/device.json ]]; then
        die 'This is source code, not a device onboarding bundle. Ask the relay controller to prepare a private per-device bundle first.'
    fi
    trap on_exit EXIT
    trap 'exit 130' INT TERM HUP
    require_commands
    load_device_config
    verify_manifest
    preflight
    install_admin_dependencies
    if (( REPAIR == 0 )); then
        FRESH=1
        if [[ ! -e $ETC_DIR ]] || dir_is_empty "$ETC_DIR"; then CREATED_ETC=1; fi
        if [[ ! -e $OPT_DIR ]] || dir_is_empty "$OPT_DIR"; then CREATED_OPT=1; fi
    fi
    ensure_dirs
    install_openssh
    ensure_account
    apply_admin_access
    install_files
    write_sshd_config
    write_units
    start_services
    write_installed_env
    INSTALL_OK=1
    print_success
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
