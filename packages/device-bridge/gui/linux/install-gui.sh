#!/usr/bin/env bash
# DeviceBridgeGui:v1 Linux installer (pinned MIT cua-driver + isolated reverse tunnel).
set -euo pipefail

readonly GUI_MARKER='# DeviceBridgeGui:v1'
readonly BRIDGE_ETC='/etc/device-bridge'
readonly BRIDGE_INSTALLED='/etc/device-bridge/installed.env'
readonly GUI_ETC='/etc/device-bridge-gui'
readonly GUI_OPT='/opt/device-bridge-gui'
readonly CUA_OPT='/opt/device-bridge-cua'
readonly SYSTEMD_DIR='/etc/systemd/system'
readonly GUI_UNIT='device-bridge-gui.service'
readonly TUNNEL_UNIT='device-bridge-gui-tunnel.service'

die() { printf 'error: %s\n' "$*" >&2; exit 1; }

if [[ $(id -u) -ne 0 ]]; then
    die 'install-gui.sh must run as root'
fi
if [[ $# -ne 2 ]]; then
    die 'usage: install-gui.sh <bundle-dir> <cua-driver.tar.gz>'
fi

BUNDLE_DIR=$1
ARCHIVE_PATH=$2

[[ -f $BRIDGE_INSTALLED && ! -L $BRIDGE_INSTALLED ]] || die 'Device-Bridge is not installed'
[[ -d $BUNDLE_DIR && ! -L $BUNDLE_DIR ]] || die 'invalid bundle directory'
[[ -f $ARCHIVE_PATH && ! -L $ARCHIVE_PATH ]] || die 'invalid cua-driver archive'
command -v python3 >/dev/null 2>&1 || die 'python3 is required to verify manifests'
command -v systemctl >/dev/null 2>&1 || die 'systemctl is required'

# Verify bundle manifest, runtime manifest, and archive SHA-256 strictly in Python.
eval "$(python3 - "$BUNDLE_DIR" "$ARCHIVE_PATH" "$BRIDGE_INSTALLED" <<'PY'
import hashlib, json, os, shlex, sys
from pathlib import Path

bundle = Path(sys.argv[1])
archive = Path(sys.argv[2])
installed_env = Path(sys.argv[3])

env_map = {}
for line in installed_env.read_text(encoding="utf-8").splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        env_map[k] = v

manifest = json.loads((bundle / "gui-manifest.json").read_text(encoding="utf-8"))
if manifest.get("SchemaVersion") != 1:
    raise SystemExit("error: invalid gui-manifest.json")
for rel, expected in manifest["Files"].items():
    if rel.startswith("/") or ".." in Path(rel).parts:
        raise SystemExit(f"error: unsafe manifest entry {rel}")
    p = bundle / rel
    if p.is_symlink() or not p.is_file():
        raise SystemExit(f"error: missing {rel}")
    if hashlib.sha256(p.read_bytes()).hexdigest() != expected:
        raise SystemExit(f"error: sha256 mismatch for {rel}")

gui = json.loads((bundle / "gui.json").read_text(encoding="utf-8"))
if gui.get("DeviceId") != env_map.get("DEVICE_ID"):
    raise SystemExit("error: DeviceId does not match installed Device-Bridge identity")

runtime = json.loads((bundle / "cua-driver-runtime.json").read_text(encoding="utf-8"))
if runtime.get("Platform") != "linux" or runtime.get("Architecture") != "x64":
    raise SystemExit("error: invalid linux runtime manifest")
data = archive.read_bytes()
if len(data) != runtime["Size"] or hashlib.sha256(data).hexdigest() != runtime["Sha256"]:
    raise SystemExit("error: cua-driver archive failed pinned size/SHA-256 check")

device_cfg = json.loads((Path("/etc/device-bridge/device.json")).read_text(encoding="utf-8"))
out = {
    "DEVICE_ID": gui["DeviceId"],
    "GUI_PORT": str(gui["GuiPort"]),
    "LOCAL_GUI_PORT": str(gui["LocalGuiPort"]),
    "PERMISSION_MODE": gui["PermissionMode"],
    "INTERACTIVE_USER": gui.get("InteractiveUser") or "",
    "CUA_VERSION": runtime["Version"],
    "RELAY_HOST": device_cfg["RelayHost"],
    "RELAY_PORT": str(device_cfg["RelayPort"]),
    "RELAY_USER": device_cfg["RelayUser"],
}
for k, v in out.items():
    print(f"{k}={shlex.quote(v)}")
PY
)"

# Resolve desktop user if omitted (prefer non-root, non-wdb graphical seat session user).
if [[ -z $INTERACTIVE_USER ]]; then
    if command -v loginctl >/dev/null 2>&1; then
        INTERACTIVE_USER=$(loginctl list-sessions --no-legend 2>/dev/null | awk '$3 != "root" && $3 != "" && $3 !~ /^wdb[a-f0-9]{10}$/ && $4 ~ /^seat/ {print $3; exit}' || true)
        if [[ -z $INTERACTIVE_USER ]]; then
            INTERACTIVE_USER=$(loginctl list-sessions --no-legend 2>/dev/null | awk '$3 != "root" && $3 != "" && $3 !~ /^wdb[a-f0-9]{10}$/ {print $3; exit}' || true)
        fi
    fi
fi
if [[ -z $INTERACTIVE_USER ]]; then
    INTERACTIVE_USER=$(awk -F= '$1=="DEVICE_USER"{print $2}' "$BRIDGE_INSTALLED")
fi
id "$INTERACTIVE_USER" >/dev/null 2>&1 || die "desktop user does not exist: $INTERACTIVE_USER"
DESKTOP_UID=$(id -u "$INTERACTIVE_USER")
DESKTOP_GID=$(id -g "$INTERACTIVE_USER")

systemctl stop "$GUI_UNIT" "$TUNNEL_UNIT" 2>/dev/null || true

VERSION_DIR="$CUA_OPT/$CUA_VERSION"
STAGE_DIR=$(mktemp -d /tmp/device-bridge-cua.XXXXXXXX)
trap 'rm -rf -- "$STAGE_DIR"' EXIT
tar -xzf "$ARCHIVE_PATH" -C "$STAGE_DIR" --no-same-owner --no-same-permissions

python3 - "$STAGE_DIR" "$BUNDLE_DIR/cua-driver-runtime.json" <<'PY'
import hashlib, json, sys
from pathlib import Path
stage = Path(sys.argv[1])
runtime = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
for rel, expected in runtime["Files"].items():
    p = stage / rel
    if p.is_symlink() or not p.is_file():
        raise SystemExit(f"error: missing extracted file {rel}")
    if hashlib.sha256(p.read_bytes()).hexdigest() != expected:
        raise SystemExit(f"error: extracted file sha256 mismatch: {rel}")
PY

install -d -m 0755 -o root -g root "$CUA_OPT" "$GUI_OPT"
rm -rf -- "$VERSION_DIR"
mv -- "$STAGE_DIR" "$VERSION_DIR"
chown -R root:root -- "$VERSION_DIR"
chmod 0755 -- "$VERSION_DIR" "$VERSION_DIR/cua-driver"

install -d -m 0750 -o root -g "$DESKTOP_GID" "$GUI_ETC"
install -m 0640 -o root -g "$DESKTOP_GID" "$BUNDLE_DIR/gui.json" "$GUI_ETC/gui.json"
install -m 0640 -o root -g "$DESKTOP_GID" "$BUNDLE_DIR/token.txt" "$GUI_ETC/token"
install -m 0755 -o root -g root "$BUNDLE_DIR/uninstall-gui.sh" "$GUI_OPT/uninstall-gui.sh"

cat > "$GUI_OPT/run-gui.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
TOKEN=$(tr -d '\r\n' < /etc/device-bridge-gui/token)
export CUA_DRIVER_RS_MCP_HTTP_TOKEN="$TOKEN"
export CUA_DRIVER_RS_TELEMETRY_ENABLED=0
export CUA_TELEMETRY_ENABLED=0
export CUA_TELEMETRY=0
export CUA_DRIVER_RS_PERMISSIONS_GATE=0
MY_UID=$(id -u)
if [[ -z ${XDG_RUNTIME_DIR:-} ]]; then
    export XDG_RUNTIME_DIR="/run/user/${MY_UID}"
fi
if [[ -z ${DBUS_SESSION_BUS_ADDRESS:-} && -S "${XDG_RUNTIME_DIR}/bus" ]]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"
fi
# Discover live DISPLAY / XAUTHORITY / WAYLAND_DISPLAY from this user's own graphical session processes.
eval "$(python3 - "$MY_UID" <<'PY'
import os, shlex, sys
uid = int(sys.argv[1])
found = {}
for pid in os.listdir("/proc"):
    if not pid.isdigit():
        continue
    try:
        st = os.stat(f"/proc/{pid}")
        if st.st_uid != uid:
            continue
        raw = open(f"/proc/{pid}/environ", "rb").read()
    except OSError:
        continue
    env = {}
    for entry in raw.split(b"\x00"):
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            k = k.decode("utf-8", "ignore")
            if k in ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE"):
                env[k] = v.decode("utf-8", "ignore")
    if env.get("WAYLAND_DISPLAY") or env.get("DISPLAY"):
        found.update(env)
        if env.get("XAUTHORITY") or env.get("WAYLAND_DISPLAY"):
            break
for k, v in found.items():
    if v:
        print(f"export {k}={shlex.quote(v)}")
PY
)"
if [[ -z ${DISPLAY:-} ]]; then
    for sock in /tmp/.X11-unix/X*; do
        if [[ -S $sock ]]; then
            export DISPLAY=":${sock##*X}"
            break
        fi
    done
fi
if [[ -z ${XAUTHORITY:-} ]]; then
    for cand in "${XDG_RUNTIME_DIR}/gdm/Xauthority" "${HOME}/.Xauthority"; do
        if [[ -r $cand ]]; then
            export XAUTHORITY="$cand"
            break
        fi
    done
fi
if [[ -z ${WAYLAND_DISPLAY:-} && -S "${XDG_RUNTIME_DIR}/wayland-0" ]]; then
    export WAYLAND_DISPLAY=wayland-0
fi
EXTRA_ARGS=(--no-overlay --permission-mode "$CUA_DRIVER_PERMISSION_MODE")
if [[ $CUA_DRIVER_PERMISSION_MODE == "unrestricted" ]]; then
    export CUA_DRIVER_DANGEROUSLY_BYPASS_APPROVALS=1
    EXTRA_ARGS+=(--dangerously-bypass-approvals)
else
    export CUA_DRIVER_DISABLE_UNRESTRICTED=1
fi
exec "$CUA_DRIVER_BIN" serve "${EXTRA_ARGS[@]}"
EOF
chmod 0755 "$GUI_OPT/run-gui.sh"
chown root:root "$GUI_OPT/run-gui.sh"

SSH_BIN=$(command -v ssh)

cat > "$SYSTEMD_DIR/$GUI_UNIT" <<EOF
$GUI_MARKER
[Unit]
Description=Device-Bridge GUI (pinned MIT cua-driver daemon)
After=network-online.target

[Service]
Type=simple
User=$INTERACTIVE_USER
Group=$DESKTOP_GID
Environment=CUA_DRIVER_BIN=$VERSION_DIR/cua-driver
Environment=CUA_DRIVER_RS_MCP_HTTP_PORT=$LOCAL_GUI_PORT
Environment=CUA_DRIVER_PERMISSION_MODE=$PERMISSION_MODE
Environment=XDG_RUNTIME_DIR=/run/user/$DESKTOP_UID
ExecStart=$GUI_OPT/run-gui.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat > "$SYSTEMD_DIR/$TUNNEL_UNIT" <<EOF
$GUI_MARKER
[Unit]
Description=Device-Bridge isolated GUI reverse tunnel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
ExecStart=$SSH_BIN -NT -F /dev/null -i $BRIDGE_ETC/keys/tunnel.key -p $RELAY_PORT \
  -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o HostKeyAlias=wdb-relay \
  -o UserKnownHostsFile=$BRIDGE_ETC/keys/relay_known_hosts -o GlobalKnownHostsFile=/dev/null \
  -o ExitOnForwardFailure=yes -o ConnectTimeout=15 -o ServerAliveInterval=20 -o ServerAliveCountMax=3 \
  -o ForwardAgent=no -R 127.0.0.1:${GUI_PORT}:127.0.0.1:${LOCAL_GUI_PORT} ${RELAY_USER}@${RELAY_HOST}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

chmod 0644 "$SYSTEMD_DIR/$GUI_UNIT" "$SYSTEMD_DIR/$TUNNEL_UNIT"
systemctl daemon-reload
systemctl enable --now "$GUI_UNIT" "$TUNNEL_UNIT"

printf 'Installed Device-Bridge GUI (%s) for %s user=%s gui_port=%s local_port=%s\n' \
    "$CUA_VERSION" "$DEVICE_ID" "$INTERACTIVE_USER" "$GUI_PORT" "$LOCAL_GUI_PORT"
