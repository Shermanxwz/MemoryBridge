# DeepSeek Harness (`dsh`) Integration

Captures native `@deepseek-ai/dsh` conversations into MemoryBridge via two complementary paths:

1. **Real-Time Cordis Session Event Hook (`plugin.mjs` / `memorybridge-dsh-hook`)**: Subscribes natively to `ctx.on('session/event')` inside `dsh`, writing human `user/message` (`source.kind === 'user'`) and completed `assistant/message` replies directly to `~/.memorybridge/spool/pending` (`0o600` atomic fsync + rename).
2. **Daily Transcript Summarizer (`memorybridge.daily_summary`)**: Scans `$HOME/.dsh/sessions/**/*.jsonl.zstd` (`session.v4.jsonl.zstd`), deduplicating forked session prefixes (`dsh-file:<id>`) and queuing daily conversation summaries.
