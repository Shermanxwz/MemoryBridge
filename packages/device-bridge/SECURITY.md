# Security model

## Reusable Linux and Windows onboarding

The reusable bootstrap command contains a controller-wide installation capability. Anyone holding it can register new devices under its configured permission mode, including passwordless sudo when the administrator explicitly enabled `--admin`. Keep the command private. It is distinct from a per-device credential and never grants access to an existing device's manager key.

The service binds to loopback behind a trusted HTTPS reverse proxy. Use normal certificate verification and disable access logging and caching for the entire bootstrap location, as in `deploy/nginx-bootstrap.conf`. Never publish an installation URL or the root-private controller `bootstrap/config.json` in source control, CI output or a public issue. Use `bootstrap-configure --rotate` to invalidate old commands or `bootstrap-disable` to stop new registrations. Existing device identities must be revoked individually.

The device stores an unfinished installation's random request ID in a root-private directory (Linux) or a directory accessible only to SYSTEM and Administrators (Windows). Retries reuse the identity; revoked or forgotten identities are not silently recreated. A request cannot change platforms or retrieve a package whose administrator mode differs from the current capability. Remove pending state before cloning a machine image to another device. The request ID and the reusable capability together can retrieve that pending device's private installation package. Registration authenticates before key generation and imposes request-size, rate and device-count bounds.

Linux installs missing curl and CA certificates using the system package manager before downloading the bootstrap into a private temporary file. Windows uses Windows PowerShell 5.1 and HTTPS without a third-party downloader, elevates before downloading code into a protected directory, and keeps pending state and temporary device keys under a protected ProgramData directory. It validates archive paths and checks both installation ownership and the matching SYSTEM startup task. Failed attempts remove downloaded keys while retaining the request identity. A Windows ZIP is never prefixed with shell text; unsuccessful vault registration returns an error and can be retried with the same identity.

This is privileged remote management, not an isolation boundary against the operator. Default endpoint access is a dedicated standard account on the device (a locked Windows account, or a locked `wdb<hash>` Linux account); `prepare --admin` is an explicit, separate grant of administrator rights (Windows) or passwordless sudo (Linux). Installing the Windows SYSTEM supervisor requires local UAC approval; installing the Linux units requires root.

## What is and is not trusted

- Trust the relay controller, the original code distribution, and the private delivery channel for device bundles (Windows ZIPs and Linux `*-linux-onboarding.sh` installers). A private GitHub repository is source access control, **not** a safe place to publish endpoint keys.
- The generated SHA-256 manifest catches corruption and copy races. It is **not a digital signature**, does not authenticate a maliciously replaced distribution, and cannot make an untrusted installer safe.
- Per-device bundles contain sensitive tunnel and host private keys. The manager login private key remains on RelayHost. Bundle disclosure can allow impersonation of that device and observation of commands sent to it: revoke the device immediately and issue a new identity.
- The seven-day installation check does not expire SSH credentials on the relay. Server-side revocation is required.
- The relay account has no login shell. Its authorized_keys limits the reverse loopback listener per device; an account-scoped sshd policy enforces remote-only forwarding and denies local forwarding/PTY/agent forwarding/tunnel devices/stream-local forwarding. `init-relay --configure-sshd` explicitly validates, backs up, appends this Match User policy and reloads (not restarts) SSH. Existing root/ubuntu effective policies must remain unchanged. Without that flag, unsafe or missing policy causes refusal, not a silent configuration change.
- The device endpoint listens only on 127.0.0.1 (Windows: its own sshd configuration; Linux: `/etc/device-bridge/sshd_config` run by `device-bridge-sshd.service`), uses its own pinned host key, accepts only its designated account, and disables password authentication and TCP forwarding.
- Windows auto mode reuses a signed, internally consistent system OpenSSH installation or obtains the exact pinned Microsoft standalone x64 Preview package. ZIP size/SHA-256, extracted file hashes and Microsoft Authenticode signatures are checked before use. The public controller mirror only serves those vendor bytes, never device keys or enrollment credentials. A private per-device Program Files runtime permits SYSTEM/Administrators writes and Users read/execute; it never replaces System32 binaries or the system SSH service. Preview status is shown before installation; use system mode to prohibit this fallback. Standalone security updates require maintained version/hash pins. Linux packages and explicit Windows system mode still require the distribution package manager or Windows Update.
- Network routes, proxy settings, sleep policy and unrelated SSH/RDP/firewall settings are not part of this installer.

### One-time enrollment links

`enroll` serves a single device bundle over HTTPS from the controller on a port in 24400–24499, at a random 24-byte token path, for a limited time (60–3600 s, default 1800 s).

- **The link is a secret.** Whoever holds it can download the device's private keys and onboard that device until the link is used or expires. Send it only to the device owner over a private channel, never paste it into shared logs, tickets or chat channels, and do not leave it in shell history on shared machines.
- Single use: the server exits after one successful download, and the bundle is removed from the controller's enrollment directory when it stops. A link that has already been used or expired cannot be reused; generate a new one if needed.
- Pinning: the Linux one-liner uses `curl --pinnedpubkey` (SHA-256 of the certificate's SubjectPublicKeyInfo). The Windows one-liner pins the certificate's SHA-256 fingerprint in-process; it is an `-EncodedCommand` that always starts Windows PowerShell 5.1, because PowerShell 7 cannot run the script-block pin callback. Decode the Base64 argument to review it before running. Both are stronger than trusting any CA; `curl -k` is used only to skip CA/hostname checks because the pin is enforced. The certificate is self-signed and valid for one day.
- An enrollment link does not replace revocation. If a link was disclosed, treat that device's keys as exposed and run `revoke`, then issue a new identity.
- Enrollment does not grant more than the bundle itself: the same device keys and the same administrator/standard choice fixed at `prepare` time.

### Device lifecycle

1. `prepare` creates unique keys and records the device on the controller.
2. `enroll` or an offline installer delivers that bundle once.
3. `revoke` disables the device's relay grant immediately and closes its current loopback listener processes. It does not delete files on the device.
4. Run the device-side uninstaller (`uninstall.sh` on Linux, `Uninstall-Windows.cmd` on Windows) to remove the service, account, keys and program.
5. `forget` deletes the controller's state for a **revoked** device so the name can be prepared again; it refuses to run on an active device. A new name-reuse gets new keys.

Do not skip `revoke`: deleting the bundle or the installer does not disconnect an installed device, and forgetting a device is not a substitute for revocation.

### MemoryBridge credential vault

By default `prepare` stores the device's manager private key in the MemoryBridge vault as alias `device-<name>-<platform>` (connector `ssh_exec`, host key pinned, target `127.0.0.1:<reverse port>`). Every principal whose vault ACL covers that alias can run commands on the device with the device account's rights (passwordless sudo / administrator if prepared with `--admin`). Treat vault access as equivalent to device access. `revoke` removes the alias; use `--no-vault` for devices that only the controller should reach.

## Optional discovery MCP

The independent Device-Bridge MCP exposes only `device_bridge_list` and `device_bridge_usage`. They return registration metadata and existing MemoryBridge credential references, never execute commands or return private keys, enrollment URLs or relay ports. Registration is not an online check. Command execution still requires the client's separately authorized MemoryBridge `credential_use` access; the discovery token is never forwarded to MemoryBridge.

The service runs as `device-bridge-mcp`, binds only to loopback behind HTTPS, and reads a bounded, validated catalog exported atomically by the root controller. Its systemd sandbox blocks controller state and credential directories. The export contains device name, platform, exact credential alias, shell and administrator-access flag; it excludes revoked and unregistered devices. Treat this metadata as private. Export failures withdraw a stale snapshot when possible and produce an explicit warning; discovery availability is never a reason to undo revocation.

OAuth introspection must confirm an active token, exact issuer, this MCP's resource audience, `devices` scope, unexpired timestamp and an explicitly allowed owner subject. The tools also check that authorization before reading the catalog. There is no anonymous or static-token fallback. Keep the dedicated introspection secret in a root-only configuration file delivered with systemd `LoadCredential`; only the configured authorization server receives incoming tokens. Public URLs use HTTPS; explicitly configured loopback HTTP is permitted for local introspection.

`deploy/provision-mcp-auth.py` is an adapter for a Keycloak deployment. Before changing production OAuth configuration, verify a native database backup using your backup system. The script adds an optional discovery scope and a separate verifier client; it does not grant existing clients device execution rights or change MemoryBridge's service configuration. The optional short Skill provides routing guidance, not additional authorization or a promise that an AI client will invoke the MCP automatically.

## Operational limitations

Windows updates, OpenSSH version changes, local security policy, antivirus, sleep, network loss, and distribution package changes can affect availability. An authenticated command probe is required before claiming success. All destructive commands still require the operator's task authority; transport availability is not authorization to modify arbitrary data.

Timeouts close the controller-side SSH process but cannot promise termination of all remote descendants. Use explicit scheduled jobs or systemd units for long work. Uninstall preserves workspaces and user profiles by default (Linux: `--purge-workspaces` deletes them); an administrator may need to reassign their permissions after removing the account. Relay revocation cannot prevent access by a party that already separately obtained administrator access on the device.

Report problems privately to the repository owner. Do not include real bundles, enrollment links, keys, vault files, tokens or raw sensitive command output in issues, commits, logs or Actions artifacts.
