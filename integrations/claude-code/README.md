# Claude Code integration

Claude Code capture uses the same design as the [Codex integration](../codex/README.md): the hooks only fsync
records into the local spool and never perform network I/O. The background `memorybridge spool-sync --daemon` service
delivers them to the MemoryBridge server when it is reachable.

1. Install MemoryBridge in a Python environment that the hook wrapper can import (this repository's venv).
2. Install a wrapper that imports the Claude Code hook entry point. Save the script below as
   `/usr/local/libexec/memorybridge-claude-hook`, then `chmod 755` it. Adjust the paths to your install:

   ```python
   #!/opt/memorybridge-venv/bin/python
   import os
   import sys

   # Must run before memorybridge.config is imported: Settings reads MEMORYBRIDGE_SPOOL_DIR at import time.
   # Claude Code may run with a different HOME, so default to the production spool explicitly.
   os.environ.setdefault("MEMORYBRIDGE_SPOOL_DIR", "$HOME/.memorybridge/spool")
   sys.path.insert(0, "/opt/memorybridge")
   from memorybridge.adapters import claude_code_hook_main

   claude_code_hook_main()
   ```

3. Merge `hooks.json.example` into the Claude Code settings file of the runtime (for example
   `~/.claude/settings.json`). Merge only the `hooks` object; do not overwrite unrelated keys or existing hooks.
4. Configure the remote MCP server for Claude Code the same way as other MCP clients, using a bearer token from an
   owner-only file or environment variable. Never paste the token into a shared settings file.

MemoryBridge uses three Claude Code lifecycle hooks, none of which performs network I/O:

- `UserPromptSubmit` fsyncs the submitted prompt into the local spool. Only prompts typed by a person or sent by an
  SDK client are captured (`source` absent, `user` or `sdk`). Automatic prompts (`loop_wakeup`, `schedule_wakeup`,
  `poll_event`, `system`) are skipped.
- `Stop` fsyncs `last_assistant_message` into the local spool.
- `SessionEnd` fsyncs only a small reference to Claude Code's persisted JSONL transcript. The daemon later reads it as
  an idempotent reconciliation/backfill source.

Idempotency keys are `claude-code:{session_id}:{prompt_id}:user|assistant`. Claude Code has no per-turn id other than
the optional `prompt_id`. When it is absent, the SHA-256 of the content is used instead, so replaying the same hook
payload never creates duplicates.

Captured records carry `prompt_id`, `cwd`, `permission_mode`, `hook_event_name`, `agent_id` and `agent_type` (when
present), and `source` in their metadata.

## Explicitly nonpersistent SDK probes

SDK probes that deliberately use `persistSession: false` and send no prompts may set
`MEMORYBRIDGE_TRANSCRIPT_PERSISTENCE=none` in that query's child environment only. Do not export this marker
globally, put it in a service-wide environment, or add it to ordinary chat/session constructors. Clone any shared
environment map before adding the marker, and assign it after spreading inherited variables.

On `SessionEnd`, the adapter skips a transcript reference only when the marker is exactly `none` and the source
is confirmed absent (`FileNotFoundError`). It emits one fixed-size, metadata-only stderr diagnostic without
paths, session IDs, content, or environment values. An existing source or an uncertain filesystem result still
queues normally. An unmarked missing source also queues normally, preserving delayed-flush reconciliation.
`UserPromptSubmit` and `Stop` capture are unchanged, even for marked processes. No existing jobs are deleted or
reclassified; this is a producer-side prevention contract, not permission to discard historical references.

Deploy the adapter first, then mark only audited nonpersistent constructors. Removing either marker restores the
previous queue behavior; removing the adapter change also restores it. Existing running processes are not changed
by replacing source files. Validate in isolated spools with no model calls before any service restart.

## Verify the installation

Test the capture half in an isolated spool, never against the production spool:

```bash
MEMORYBRIDGE_SPOOL_DIR=/tmp/mb-claude-test \
  sh -c 'echo "{\"hook_event_name\":\"Stop\",\"session_id\":\"check\",\"last_assistant_message\":\"ok\"}" | /usr/local/libexec/memorybridge-claude-hook'
ls /tmp/mb-claude-test/pending
rm -rf /tmp/mb-claude-test
```

Then run `memorybridge status` to confirm the authenticated server is reachable.

## Daily summaries

The optional daily summarizer includes `claude-code` in its default source agents and reads Claude Code transcripts
from `/var/lib/claude-official-web/.claude/projects` and `$HOME/.claude/projects`. Override the list with
`MEMORYBRIDGE_SUMMARY_CLAUDE_ROOTS` (comma-separated). Missing roots are ignored. Only user and assistant text is
read; tool calls and results, thinking blocks, sidechain entries and meta entries are skipped.
