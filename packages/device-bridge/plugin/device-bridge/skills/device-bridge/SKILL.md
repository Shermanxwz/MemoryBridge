---
name: device-bridge
description: Discover enrolled Windows/Linux computers for remote diagnostics, deployment, or file tasks, then use their existing MemoryBridge credential aliases. Use when the user asks to work on their connected devices.
---

Call `device_bridge_list`, filtering by the device name when known. Match the user's target; clarify only if the returned devices are ambiguous. The directory is registration metadata, not a live connection check.

Use the returned exact `credential_alias` with MemoryBridge `credential_use`, connector `ssh_exec`, and `parameters.command` for the user's authorized task. `device_bridge_usage` provides platform-specific guidance when needed. Windows defaults to cmd.exe; invoke PowerShell explicitly for PowerShell scripts.

Avoid loading the full credential list when the exact alias is already available. Use `credential_list` to reconcile a missing/stale alias or missing connector. If MemoryBridge is unavailable, report that connection is needed; do not ask for private keys or reinstall the device. Verify success from actual command output, and follow the user's existing backup rules for production changes.
