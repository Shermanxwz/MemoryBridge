// Native @deepseek-ai/dsh Cordis plugin for crash-safe MemoryBridge LocalSpool capture.
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const name = 'memorybridge-dsh-capture';

const USER_REQ_RE = /<USER_REQUEST>\s*([\s\S]*?)\s*<\/USER_REQUEST>/i;
const SYS_REMINDER_RE = /<system-reminder>[\s\S]*?<\/system-reminder>/gi;
const HANDOFF_COMMENT_RE = /<!-- CWEB_HANDOFF_START -->[\s\S]*?<!-- CWEB_HANDOFF_END -->(?:\r?\n)*/g;
const HANDOFF_BRACKET_RE = /\[(?:前序轮次（由 [^\n]*? 在同一工作区执行）摘要：|已压缩的前序[^\n]*?（Compacted Context）：)[\s\S]*?\](?=\n\n|\s*$)/g;
const SETTINGS_SNAP_RE = /Current user-maintained [\w-]+ settings \(revision \d+\)\.\s*(?:This snapshot supersedes earlier settings from this source\.[^\n]*\s*)?(?:No saved content is currently configured in this scope\.[^\n]*\s*)?/g;

export function cleanRelayedUserText(raw) {
  if (typeof raw !== 'string' || !raw) return '';
  const m = USER_REQ_RE.exec(raw);
  let v = m ? m[1] : raw;
  v = v.replace(HANDOFF_COMMENT_RE, '')
       .replace(SYS_REMINDER_RE, '')
       .replace(SETTINGS_SNAP_RE, '')
       .replace(HANDOFF_BRACKET_RE, '');
  return v.replace(/\n{3,}/g, '\n\n').trim();
}

export function writeLocalSpoolMemory({
  spoolDir = process.env.MEMORYBRIDGE_SPOOL_DIR || path.join(os.homedir(), '.memorybridge', 'spool'),
  content,
  sourceAgent = 'dsh',
  sessionId = null,
  role,
  turnId = null,
  model = null,
  cwd = null,
}) {
  try {
    const trimmed = String(content || '').trim();
    if (!trimmed) return false;
    const pendingDir = path.join(spoolDir, 'pending');
    const sentDir = path.join(spoolDir, 'sent');
    if (!fs.existsSync(spoolDir)) return false;
    fs.mkdirSync(pendingDir, { recursive: true, mode: 0o700 });
    const contentDigest = crypto.createHash('sha256').update(trimmed, 'utf8').digest('hex');
    const idempotencyKey = `${sourceAgent}:${sessionId || ''}:${turnId || contentDigest.slice(0, 16)}:${role}:${contentDigest.slice(0, 16)}`;
    const safeId = crypto.createHash('sha256').update(idempotencyKey, 'utf8').digest('hex');
    const target = path.join(pendingDir, `${safeId}.json`);
    if (fs.existsSync(target) || fs.existsSync(path.join(sentDir, `${safeId}.json`))) return false;
    const payload = {
      content: trimmed,
      source_agent: sourceAgent,
      source_device: os.hostname(),
      session_id: sessionId || null,
      project: null,
      role,
      metadata: {
        ...(turnId ? { turn_id: String(turnId) } : {}),
        ...(model ? { model: String(model) } : {}),
        ...(cwd ? { cwd: String(cwd) } : {}),
      },
      idempotency_key: idempotencyKey,
      created_at: new Date().toISOString(),
    };
    const tmp = path.join(pendingDir, `.${safeId}.${crypto.randomUUID()}.tmp`);
    const fd = fs.openSync(tmp, 'wx', 0o600);
    try {
      fs.writeFileSync(fd, JSON.stringify(payload), 'utf8');
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    fs.renameSync(tmp, target);
    return true;
  } catch {
    return false;
  }
}

export function apply(ctx) {
  const turnReplies = new Map();
  ctx.on('session/event', (session, event) => {
    try {
      const sessionId = String(session?.id || '');
      if (!sessionId || !event || typeof event !== 'object') return;
      const data = event.data || {};
      if (event.type === 'user/message') {
        if (data?.source?.kind !== 'user') return;
        const raw = Array.isArray(data.content)
          ? data.content.filter(b => b?.type === 'text' && typeof b.text === 'string').map(b => b.text).join('\n')
          : '';
        const cleaned = cleanRelayedUserText(raw);
        if (!cleaned || cleaned === '/plan' || cleaned === '/plan off' || cleaned.startsWith('上游流响应超时已自动重连')) return;
        writeLocalSpoolMemory({
          content: cleaned,
          sourceAgent: 'dsh',
          sessionId,
          role: 'user',
          turnId: data.id || `seq-${event.seq}`,
        });
      } else if (event.type === 'assistant/message') {
        const blocks = data?.message?.content;
        if (!Array.isArray(blocks)) return;
        const text = blocks.filter(b => b?.type === 'text' && typeof b.text === 'string').map(b => b.text.trim()).filter(Boolean).join('\n\n');
        if (!text) return;
        const key = `${sessionId}:${data.turn ?? 0}`;
        const list = turnReplies.get(key) || [];
        list.push(text);
        turnReplies.set(key, list);
      } else if (event.type === 'turn/end') {
        const key = `${sessionId}:${data.turn ?? 0}`;
        const list = turnReplies.get(key);
        turnReplies.delete(key);
        if (!list || !list.length) return;
        writeLocalSpoolMemory({
          content: list.join('\n\n'),
          sourceAgent: 'dsh',
          sessionId,
          role: 'assistant',
          turnId: `turn-${data.turn ?? event.seq}`,
        });
      }
    } catch {
      // Never disrupt dsh runtime
    }
  });
}
