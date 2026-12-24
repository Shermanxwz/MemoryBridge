# Changelog

## Unreleased

- Add an optional, independent Device-Bridge MCP with two read-only device discovery and call-guide tools, plus a short Skill. Device execution continues through existing MemoryBridge credentials; registration does not claim online access.
- Export a bounded, key-free catalog from the controller for an unprivileged discovery service. Require owner-scoped OAuth, the dedicated `devices` scope and resource audience; keep the MCP runtime and its dependencies optional.
- Add authenticated MCP wire and catalog tests to manual Linux CI. Existing Windows/Linux onboarding and Windows validation remain unchanged.

## 0.5.0 (2026-10-29)

- Add a private browser installation page with a Windows download button and complete copyable Linux/Windows commands. Existing entry points remain compatible.
- Linux launchers start with POSIX sh and install missing bash/curl/CA dependencies; administrator installations also supply missing sudo/visudo before account creation.
- Windows auto mode reuses healthy system OpenSSH or installs a pinned, Microsoft-signed standalone x64 Preview package without Windows Update. Explicit system/standalone modes, isolated runtime ownership, helper-process cleanup, and repair rollback retain account privileges and existing identities.
- Cache verified vendor packages on the controller without embedding enrollment tokens in device configurations. Retry pending Windows registrations with current scripts and the original keys, permissions and expiry.
- Keep Windows local-account descriptions within the native 48-character limit while retaining complete device IDs. Repair and uninstall accept exact legacy ownership descriptions; failed-install cleanup also checks the created account SID.
- Report sanitized HTTP/network status for failed Windows registration downloads and distinguish local ZIP write failures without exposing private URLs.
- Read bounded Windows SSH log tails with shared file access, prioritize server authentication logs, and continue diagnostics when one live log is locked.
- Allow the managed Windows account's exact bare and SID-resolved local names, so OpenSSH builds that canonicalize local users do not reject their own account. Verify locality through the local account database, including cloud images whose SAM domain alias differs from the current computer name. Other accounts and wildcard patterns remain excluded.
- Expand failure-path tests and manual GitHub-hosted Windows PowerShell 5.1 validation; real target authentication and long-running stability still require device verification.

## 0.4.0 (2026-10-26)

- Linux's reusable command now works before curl is installed: it elevates when necessary, installs missing curl/CA certificates through the distribution package manager, then executes a complete private download with error propagation and cleanup.
- Add reusable Windows onboarding through native Windows PowerShell or a downloadable double-click `.cmd`, with automatic UAC elevation, private temporary files, persistent retry identity, automatic OpenSSH Client/Server installation, and startup-task completion checks.
- Keep Linux receipts compatible while separating platform identities. Reject cross-platform and cross-permission-mode receipt reuse; return Windows ZIPs only after MemoryBridge registration succeeds.
- Add actual Bash and PowerShell mock execution tests for first-install dependencies, failures, retries, and Windows launch behavior. Windows real-device acceptance remains required.

## 0.3.0 (2026-10-26)

- Reusable private Linux onboarding: new devices register themselves through an authenticated HTTPS entry point, without signing in to the controller or running `prepare`/`enroll` first.
- Keep independent device keys, explicit administrator authorization, revocation and MemoryBridge registration. Persistent device request IDs make failed downloads retryable without allocating another identity; an existing installation is not registered twice.
- Add loopback-only bootstrap service and nginx location examples with credential-bearing access logs disabled, bounded request bodies, registration limits and capability rotation.

## 0.2.2 (2026-10-25)

- Windows `push`/`pull` now send drive-letter paths (`C:/...` or `C:\...`) as `/C:/...`. The controller's OpenSSH `sftp` treated `C:/...` as relative and prefixed the remote home, so the documented examples failed against Win32-OpenSSH. Local controller paths are no longer rewritten.
- Windows `exec` passes `-OutputFormat Text` and silences progress, so warnings and progress no longer reach stderr as `#< CLIXML` (an `-EncodedCommand` host with redirected stderr serializes them otherwise). Warnings now appear in stdout as `WARNING:` lines.
- The Windows one-time enrollment command is now `powershell.exe -EncodedCommand ...`: it always runs in Windows PowerShell 5.1 and works when pasted into cmd.exe, Windows PowerShell or PowerShell 7. PowerShell 7 cannot run the script-block certificate pin callback (no runspace on its TLS thread), so the previous line failed there.
- The Windows scheduled task runs at priority 4 (normal). The default priority 7 is below normal, and the dedicated sshd and every remote command inherited it.
- Windows group membership is added directly and "already a member" is treated as success. `Get-LocalGroupMember` throws on groups with unresolvable members (common after Entra ID or domain join), which failed administrator-mode installs.
- Regression tests: real `sftp` path handling through the isolated SSH fixture, the exact exec wrapper executed by PowerShell, mocked group membership, and the encoded enrollment command's length limit. Windows real-device acceptance is still required.

## 0.2.1 (2026-10-25)

- Windows launchers wait for UAC-elevated children and preserve failure/cancellation exit codes; administrator detection no longer depends on the Windows Server service.
- One-time Windows onboarding checks the installer's exit status before deleting the payload, keeps failed installs for diagnosis, supports non-pausing automation, and restores the caller's previous TLS callback on download failure.
- Debian/Ubuntu first-install policy is atomically created and removed on success, failure or termination; existing/replaced policies are never removed.
- Added isolated apt-policy and mocked PowerShell bootstrap regressions, and fixed the test lint warning. These tests do not replace Windows UAC/OpenSSH real-device acceptance.

## 0.2.0 (2026-10-25)

- Renamed to Device Bridge: CLI `device-bridge` (`windows-bridge` kept as a compatibility alias), Linux marker `DeviceBridge:v1`, controller state directory `/var/lib/device-bridge-controller`.
- Linux device support: `prepare NAME --platform linux [--admin]` generates a private self-extracting installer (`*-linux-onboarding.sh`) that installs a dedicated locked account, a loopback-only sshd on 127.0.0.1:22122, and two systemd units with a reverse tunnel to the relay. Installs `openssh-server` when missing and keeps a newly installed system sshd disabled. Never edits the system sshd configuration, firewall, or existing users.
- Linux `uninstall.sh` (keeps workspaces unless `--purge-workspaces`) and `diagnose.sh` (read-only, no secrets).
- One-time pinned enrollment links: `enroll NAME [--ttl 60-3600]` serves a device bundle once over HTTPS (SPKI-pinned for Linux, certificate-pinned for Windows) at a random token path, then exits or expires.
- Devices are auto-registered in the MemoryBridge credential vault as `ssh_exec` credentials (`device-<name>-<platform>`), so any authorized MCP client can maintain them; `vault-register` / `vault-unregister`, `prepare --no-vault`; `revoke` removes the credential.
- `forget` command deletes controller state for a revoked device so its name can be reused.
- Relay hardening: account-scoped Match policy adds PermitTunnel no, AllowStreamLocalForwarding no, ForceCommand /usr/sbin/nologin, and ClientAlive keepalive.
- Windows fixes: self-elevating `.cmd` launchers, CRLF line endings for launchers, safer logging, repair restarts the scheduled task, and uninstall stops processes owned by the dedicated account.

## 0.1.0

- Per-device offline onboarding ZIPs, unique control/tunnel/host keys and pinned SSH peers.
- Windows native loopback SSH endpoint and SYSTEM startup/reconnect supervisor.
- Standard-account default and explicit administrator option.
- Bounded PowerShell execution, SFTP push/pull, layered diagnostics and revocation.
- Ownership-aware uninstaller preserving workspaces and unrelated services.
- Manual-only validation workflow; no automatic GitHub-hosted CI usage.
- Windows real-device acceptance remains required before calling deployment verified.
