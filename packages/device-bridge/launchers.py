"""Copyable installation commands that work before a device has download tools."""
from __future__ import annotations

import shlex
from urllib.parse import urlsplit


CA_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
)
BOOTSTRAP_END = "# DeviceBridge bootstrap end"


def linux_launcher_script() -> str:
    """Return the root launcher; its sole argument is the private HTTPS URL."""
    missing_ca = " && ".join(f"[ ! -s {shlex.quote(path)} ]" for path in CA_BUNDLES)
    script = r"""
set -eu;
umask 077;
if ! command -v bash >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1 || { @MISSING_CA@; }; then
    printf '%s\n' 'DeviceBridge: installing bash, curl and HTTPS certificates.';
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update;
        DEBIAN_FRONTEND=noninteractive apt-get install -y bash curl ca-certificates;
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y bash curl ca-certificates;
    elif command -v yum >/dev/null 2>&1; then
        yum install -y bash curl ca-certificates;
    elif command -v zypper >/dev/null 2>&1; then
        zypper --non-interactive install bash curl ca-certificates;
    elif command -v pacman >/dev/null 2>&1; then
        pacman -S --noconfirm --needed bash curl ca-certificates;
    elif command -v apk >/dev/null 2>&1; then
        apk add --no-cache bash curl ca-certificates;
    else
        printf '%s\n' 'DeviceBridge: install bash, curl and ca-certificates with your package manager, then retry.' >&2;
        exit 1;
    fi;
fi;
if ! command -v bash >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
    printf '%s\n' 'DeviceBridge: bash/curl installation did not complete.' >&2; exit 1;
fi;
device_bridge_download=$(mktemp);
trap 'rm -f -- "$device_bridge_download"' EXIT;
trap 'exit 130' INT TERM HUP;
curl --fail --silent --show-error --proto '=https' --tlsv1.2 --connect-timeout 15 --max-time 180 --output "$device_bridge_download" "$1";
grep -Fxq '@BOOTSTRAP_END@' "$device_bridge_download" || { printf '%s\n' 'DeviceBridge: the installer download is incomplete; retry the same command.' >&2; exit 1; };
bash "$device_bridge_download";
"""
    script = script.replace("@MISSING_CA@", missing_ca).replace("@BOOTSTRAP_END@", BOOTSTRAP_END)
    # Keep a single physical line so terminal pasting cannot execute half a command.
    return " ".join(line.strip() for line in script.splitlines() if line.strip())


def linux_command(url: str) -> str:
    """Download and install as root, prompting through sudo only when needed."""
    if not isinstance(url, str) or any(ord(character) < 32 or ord(character) == 127 for character in url):
        raise ValueError("The Linux installation URL must not contain control characters")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("The Linux installation command requires an HTTPS URL")
    elevate = (
        'if [ "$(id -u)" = 0 ]; then exec "$@"; fi; '
        'command -v sudo >/dev/null 2>&1 || { '
        "printf '%s\\n' 'DeviceBridge: run this command as root or install sudo.' >&2; exit 1; }; "
        'exec sudo -- "$@"'
    )
    # Start with POSIX sh so a minimal device can install bash before using it.
    return shlex.join(["sh", "-c", elevate, "device-bridge", "sh", "-c",
                       linux_launcher_script(), "device-bridge", url])
