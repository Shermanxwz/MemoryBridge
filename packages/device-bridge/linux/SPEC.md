# Linux device side — specification (for implementers)

The relay controller (`bridge.py prepare NAME --platform linux`) builds a private
self-extracting installer. When run as root on the new Linux device, it extracts
this directory to a temporary dir and runs `install.sh` from there:

```
DeviceBridge/
  install.sh  uninstall.sh  diagnose.sh   (this directory's scripts)
  device.json
  keys/tunnel.key         # private: reverse-tunnel identity (to RelayHost)
  keys/host.key           # private: SSH host key of the dedicated device sshd
  keys/authorized_keys    # public: the controller's per-device login key
  keys/relay_known_hosts  # "wdb-relay ssh-ed25519 AAAA..." (RelayHost host key pin)
  manifest.json           # {"SchemaVersion":1,"Files":{"relative/path":"sha256hex",...}}
```

`device.json`:
```json
{"SchemaVersion": 1, "Platform": "linux", "DeviceId": "lab-1",
 "RelayHost": "192.0.2.20", "RelayPort": 22, "RelayUser": "wdb-relay",
 "ReversePort": 23001, "LocalPort": 22122, "DeviceUser": "wdb0123456789",
 "AdminAccess": false, "CreatedUtc": "...", "InstallBeforeUtc": "..."}
```

## Hard rules
- bash, `set -euo pipefail`, must pass `shellcheck -x` cleanly (v0.11). No other
  language runtimes on the device: only coreutils, `sha256sum`, `systemctl`,
  OpenSSH (`sshd`, `ssh`, `ssh-keygen`), `useradd`/`userdel`, `visudo`, `getent`, `ss`
  (iproute2) — and `python3`/`jq` are NOT available; parse device.json with a
  tiny, strict `json_get key` helper (grep/sed on this flat, controller-generated
  file is acceptable; validate every value with a regex afterwards).
- Never modify: the system `sshd_config`, the system `ssh.service`/`ssh.socket`
  state (except the case below), existing users, existing authorized_keys,
  firewall, routes, proxies, sleep settings, PAM.
- Everything the project owns carries the marker `DeviceBridge:v1`. Uninstall
  only removes things carrying the marker. Never `rm -rf` a path that is a
  symlink; refuse symlinks for every managed path.
- Do not print private keys. Errors go to stderr with a clear one-line reason.
- Requires root and systemd (`/run/systemd/system` exists); otherwise exit 1
  with a clear message.

## install.sh (run from the extracted bundle dir; idempotent repair allowed)
1. Root + systemd checks. Bundle dir = dir of the script. If `device.json` is
   missing: "This is source code, not a device onboarding bundle" → exit 1.
2. Validate device.json: SchemaVersion 1, Platform linux, DeviceId
   `^[a-z][a-z0-9-]{1,31}$`, RelayHost `^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$`,
   RelayUser exactly `wdb-relay`, DeviceUser `^wdb[a-f0-9]{10}$`, AdminAccess
   `true|false`, LocalPort exactly 22122, RelayPort 1-65535, ReversePort 1024-65535.
3. Verify manifest: every entry name must not start with `/`, contain `..`
   components, backslashes or `:`; hash must be 64 hex; file must exist, not be a
   symlink, and match `sha256sum`. Required entries: device.json, the 4 keys,
   install.sh, uninstall.sh, diagnose.sh.
4. Existing install (`/etc/device-bridge/installed.env` present): must have
   `MANAGED_BY=DeviceBridge:v1`, same DeviceId, same DeviceUser, same
   AdminAccess, and identical sha256 for installed keys/tunnel.key and
   keys/host.key — otherwise refuse ("different identity; uninstall first").
   Fresh install: refuse if now > InstallBeforeUtc (`date -d` parse) — "older
   than seven days; generate a new device bundle"; refuse if 127.0.0.1:22122 is
   already listening (`ss -ltnH 'sport = :22122'`).
5. OpenSSH: need `/usr/sbin/sshd` and `ssh`. If sshd is missing, install the
   server package with the distro manager (apt-get `openssh-server`,
   dnf/yum `openssh-server`, zypper `openssh`, pacman `openssh`, apk
   `openssh-server`). If the system ssh service did NOT exist before and the
   package install created/enabled it, run `systemctl disable --now` on
   `ssh.service ssh.socket sshd.service` (whichever exist) so no new public port
   is opened; record `DISABLED_NEW_SYSTEM_SSH=1` in installed.env. If it
   existed before, leave it exactly as it was.
6. Account: `DeviceUser`. If it exists and the install is fresh, refuse unless
   its GECOS is exactly `DeviceBridge v1 <DeviceId>` (GECOS cannot hold `:`). Create with
   `useradd --system --create-home --home-dir /var/lib/device-bridge/home
   --shell /bin/bash --comment "DeviceBridge v1 <DeviceId>" <user>` and lock the
   password (`passwd -l` or `usermod -L`). Home 0700 owned by the user.
   Workspace dir `/var/lib/device-bridge/home/workspaces` (owned by user).
7. Admin: if AdminAccess true, write `/etc/device-bridge/sudoers.tmp` with
   `# DeviceBridge:v1\n<user> ALL=(ALL:ALL) NOPASSWD: ALL\n`, `visudo -cf` it,
   install it as `/etc/sudoers.d/device-bridge` mode 0440. If false, make sure
   that file does not exist (remove only if it contains the marker).
8. Files: `/etc/device-bridge` and `/etc/device-bridge/keys` root:root 0711
   (sshd reads AuthorizedKeysFile as the target user, so it needs traverse), copy keys: tunnel.key/host.key 0600 root,
   relay_known_hosts 0644, authorized_keys 0644 root:root (sshd StrictModes
   requires root-owned, not group/world-writable path), device.json,
   manifest.json. Scripts copied to `/opt/device-bridge/` (root 0755) incl.
   uninstall.sh, diagnose.sh.
9. Dedicated sshd config `/etc/device-bridge/sshd_config` (generated):
   ```
   # DeviceBridge:v1 dedicated loopback sshd
   Port 22122
   ListenAddress 127.0.0.1
   HostKey /etc/device-bridge/keys/host.key
   AuthorizedKeysFile /etc/device-bridge/keys/authorized_keys
   PidFile /run/device-bridge-sshd.pid
   PubkeyAuthentication yes
   PasswordAuthentication no
   KbdInteractiveAuthentication no
   PermitRootLogin no
   AllowUsers <user>
   AllowTcpForwarding no
   AllowAgentForwarding no
   X11Forwarding no
   PermitTunnel no
   UsePAM yes
   PrintMotd no
   Subsystem sftp internal-sftp
   ```
   Validate with `/usr/sbin/sshd -t -f /etc/device-bridge/sshd_config`
   (create `/run/sshd` 0755 first if missing — privsep dir).
10. systemd units (marker comment on line 1), written to `/etc/systemd/system/`:
   - `device-bridge-sshd.service`: `ExecStartPre=/usr/sbin/sshd -t -f …`,
     `ExecStart=/usr/sbin/sshd -D -e -f /etc/device-bridge/sshd_config`,
     `RuntimeDirectory=sshd` is NOT allowed (it would conflict with the system
     sshd); use `ExecStartPre=/bin/mkdir -p /run/sshd` instead.
     `Restart=always`, `RestartSec=5`, `After=network.target`.
   - `device-bridge-tunnel.service`: `After=network-online.target
     device-bridge-sshd.service`, `Wants=network-online.target`,
     `Requires=device-bridge-sshd.service`, `Restart=always`, `RestartSec=10`,
     `StartLimitIntervalSec=0` in [Unit]. ExecStart:
     `/usr/bin/ssh -NT -F /dev/null -i /etc/device-bridge/keys/tunnel.key -p <RelayPort>
     -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes
     -o HostKeyAlias=wdb-relay -o UserKnownHostsFile=/etc/device-bridge/keys/relay_known_hosts
     -o GlobalKnownHostsFile=/dev/null -o ExitOnForwardFailure=yes -o ConnectTimeout=15
     -o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o ForwardAgent=no
     -R 127.0.0.1:<ReversePort>:127.0.0.1:22122 wdb-relay@<RelayHost>`
     (use the real `command -v ssh` path). Hardening: `NoNewPrivileges=yes`,
     `PrivateTmp=yes`, `ProtectSystem=strict`, `ProtectHome=yes`.
   `systemctl daemon-reload`, `enable --now` both (restart them on repair).
11. Write `/etc/device-bridge/installed.env` (0600) with
   `MANAGED_BY=DeviceBridge:v1`, DEVICE_ID, DEVICE_USER, ADMIN_ACCESS,
   INSTALLED_UTC, DISABLED_NEW_SYSTEM_SSH, CREATED_USER=1 if created.
12. Print: installed device id; "This is not an end-to-end success claim; ask the
   controller to run: device-bridge status <id>"; and remind to delete the
   installer file (it contains keys). Exit 0.
13. On failure of a FRESH install: roll back only what this run created (units,
   sudoers file, account if created by this run, /etc/device-bridge,
   /opt/device-bridge), never touch pre-existing things. Print what remains.

## uninstall.sh (`/opt/device-bridge/uninstall.sh`, root)
- Require typing `YES` unless `--yes` is passed.
- Read installed.env (marker must match). Stop + disable both units, remove
  them (only if line 1 has the marker), daemon-reload. Remove
  /etc/sudoers.d/device-bridge if it contains the marker. `userdel` the account
  only if its GECOS is `DeviceBridge v1 <id>` — but KEEP its home directory
  (`/var/lib/device-bridge/home`, workspaces stay) unless `--purge-workspaces`.
  If `DISABLED_NEW_SYSTEM_SSH=1`, leave the system ssh disabled (do not
  re-enable) but print a note. Remove /etc/device-bridge and /opt/device-bridge.
  Do not uninstall the OpenSSH package.

## diagnose.sh (root)
Print, without secrets: installed.env (minus nothing secret — it has no
secrets), `systemctl is-active/is-enabled` of both units, whether
127.0.0.1:22122 listens, last 30 journal lines of each unit
(`journalctl -u … -n 30 --no-pager`), fingerprints (`ssh-keygen -lf`) of the
public part of the host key and of the relay pin. Exit 0.

## Out of scope
Desktop control, wake-on-LAN, non-systemd inits.
