from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from .config import Settings
from .service import MemoryService
from .snapshot import SnapshotManager

log = logging.getLogger("memorybridge.worker")

RETRY_POLL_INTERVAL_SECONDS = 60.0


@dataclass
class WorkerState:
    last_head_seq: int = -1
    last_raw_count: int = -1
    last_full_reconcile: float = 0.0
    last_retry_check: float = 0.0
    last_snapshot: float = 0.0


async def run_worker_cycle(
    service: MemoryService,
    settings: Settings,
    state: WorkerState,
    *,
    now: float | None = None,
) -> dict[str, object]:
    """Execute one bounded worker tick without full-table polling when idle.

    Fast path (every `worker_interval`, default 5s):
    - Checks O(1) sequence head, raw count, and unindexed count.
    - When `pending == 0` and nothing changed since the last full reconcile, skips
      the full-table scroll and cursor disk writes completely (~0% idle CPU).
    - When new writes arrive (`pending > 0`), indexes them immediately via the
      filtered `only_unindexed=True` path without rescanning already-indexed rows.
    - Runs full consistency reconciliation every `worker_reconcile_interval` (default 30 min)
      so restored or missing derived replicas are still repaired automatically.
    """
    ts = time.time() if now is None else now
    reconcile_interval = max(60, int(settings.worker_reconcile_interval))
    needs_full_reconcile = (
        state.last_full_reconcile <= 0.0
        or (ts - state.last_full_reconcile) >= reconcile_interval
    )

    head_seq = await service._head_seq()
    raw_count = await service.raw_record_count()
    pending = await service.pending_unindexed_count()
    changed = (head_seq != state.last_head_seq) or (raw_count != state.last_raw_count)

    mode = "idle"
    indexed = {"indexed": 0, "failed": 0, "skipped": 0, "search_indexed": 0, "search_failed": 0}
    if needs_full_reconcile:
        mode = "full_reconcile"
        indexed = await service.index_pending(limit=50, only_unindexed=False)
        state.last_full_reconcile = ts
        state.last_head_seq = head_seq
        state.last_raw_count = raw_count
    elif pending > 0:
        mode = "incremental"
        indexed = await service.index_pending(limit=50, only_unindexed=True)
        state.last_head_seq = head_seq
        state.last_raw_count = raw_count
    elif changed:
        mode = "head_change_reconcile"
        indexed = await service.index_pending(limit=50, only_unindexed=False)
        state.last_head_seq = head_seq
        state.last_raw_count = raw_count

    if indexed["failed"] or indexed["search_failed"]:
        log.warning(
            "index batch: mode=%s indexed=%d failed=%d search_failed=%d",
            mode,
            indexed["indexed"],
            indexed["failed"],
            indexed["search_failed"],
        )

    retried = None
    if (
        mode != "idle"
        or state.last_retry_check <= 0.0
        or (ts - state.last_retry_check) >= RETRY_POLL_INTERVAL_SECONDS
    ):
        retried = await service.retry_search_index_failures(limit=settings.search_index_batch_size)
        state.last_retry_check = ts

    return {
        "mode": mode,
        "pending": pending,
        "indexed": indexed,
        "retried": retried,
    }


async def run() -> None:
    settings = Settings()
    service = MemoryService(settings)
    snapshots = SnapshotManager(settings)
    state = WorkerState()
    try:
        await service.ensure()
        while True:
            try:
                await run_worker_cycle(service, settings, state)
            except Exception as exc:
                log.warning("index worker degraded: %s", type(exc).__name__)
            now = time.time()
            if settings.snapshot_interval > 0 and now - state.last_snapshot >= settings.snapshot_interval:
                for collection in settings.effective_snapshot_collections:
                    try:
                        await snapshots.create_archive(collection)
                    except Exception as exc:
                        log.warning("snapshot failed for %s: %s", collection, exc)
                state.last_snapshot = now
            await asyncio.sleep(max(1, settings.worker_interval))
    finally:
        await service.close()
        await snapshots.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run())


if __name__ == "__main__":
    main()
