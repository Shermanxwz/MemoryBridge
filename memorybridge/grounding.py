"""Import observations explicitly curated by the deployment operator."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from .config import Settings
from .living_truth import VALID_DOMAINS, LivingTruthStore, contains_secret, normalize_fact_key
from .qdrant import QdrantHTTP

DEFAULT_LIVE_FACTS_PATH = Path(os.environ.get("MEMORYBRIDGE_LIVE_FACTS_PATH", Path.home() / ".agents/LIVE_FACTS.md"))
DEFAULT_AGENTS_MD_PATH = Path(os.environ.get("MEMORYBRIDGE_AGENTS_PATH", Path.home() / ".agents/AGENTS.md"))
DEFAULT_EXTRA_AGENTS_MD_PATHS = ()
DEFAULT_SUMMARY_HINTS = "MemoryBridge、Device-Bridge、Project Alpha、Store A、linux-workstation"
DEFAULT_EXTRACTION_HINTS = "linux-workstation、Project Alpha、Store A、Store B、10~20 units"
DEFAULT_STORE_HINTS = "Store A/Store B"
EXTRACTION_EXAMPLE = (
    "示例1输入：旧服务已停用，Project Alpha 当前运行在 linux-workstation。\n"
    '示例1输出：[{"domain":"infra","fact_key":"infra.project.alpha.host",'
    '"statement":"Project Alpha 当前运行在 linux-workstation。",'
    '"entity_terms":["Project Alpha","linux-workstation"],"supersedes_hint":"",'
    '"evidence_quote":"Project Alpha 当前运行在 linux-workstation","confidence":0.96}]\n'
)


def read_observations(path: Path) -> list[dict[str, str]]:
    """Validate the entire input before making a connection to the store."""
    if path.is_symlink():
        raise ValueError("Use a regular local file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 262144 or info.st_mode & 0o022:
            raise ValueError("Expected a regular observation file writable only by its owner")
        if hasattr(os, "geteuid") and info.st_uid not in {0, os.geteuid()}:
            raise ValueError("Unexpected observation file owner")
        data = handle.read(262145)
        if len(data) > 262144:
            raise ValueError("Input exceeds the observation file limit")
        rows = json.loads(data.decode("utf-8"))
    if not isinstance(rows, list) or len(rows) > 128:
        raise ValueError("Expected at most 128 observations")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"fact_key", "domain", "statement"}:
            raise ValueError("Unexpected observation fields")
        if not all(isinstance(v, str) and v.strip() and not contains_secret(v) for v in row.values()):
            raise ValueError("Unsafe observation")
        key = row["fact_key"]
        if key != normalize_fact_key(key) or key in seen or row["domain"] not in VALID_DOMAINS:
            raise ValueError("Invalid or repeated fact key or domain")
        if len(row["statement"]) > 600:
            raise ValueError("Observation exceeds 600 characters")
        seen.add(key)
    return rows


async def run_reality_grounding(settings: Settings, *, sync_local_files: bool = True) -> dict[str, Any]:
    filename = os.getenv("MEMORYBRIDGE_GROUNDING_FILE", "").strip()
    if not filename:
        return {"ok": True, "enabled": False, "facts_processed": 0}
    rows = read_observations(Path(filename))
    client = QdrantHTTP(settings.qdrant_url, settings.qdrant_api_key)
    try:
        store = LivingTruthStore(settings, client)
        results = [
            await store.upsert_fact(**row, source="local_observation", authority=4)
            for row in rows
        ]
        brief = await store.render_and_store_brief(
            live_facts_path=DEFAULT_LIVE_FACTS_PATH if sync_local_files else None,
            agents_md_path=DEFAULT_AGENTS_MD_PATH if sync_local_files else None,
        )
        return {"ok": all(item.get("ok") for item in results), "enabled": True,
                "facts_processed": len(results), "actions": results, "brief": brief}
    finally:
        await client.close()
