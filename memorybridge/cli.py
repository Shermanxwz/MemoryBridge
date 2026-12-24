from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import sys
from pathlib import Path

from .config import Settings
from .consolidation import run_consolidation
from .deployment import run_deployment_seal
from .grounding import run_reality_grounding
from .models import MemoryPut
from .service import MemoryService
from .snapshot import SnapshotManager
from .spool import LocalSpool, spool_transcript, sync_daemon, sync_once
from .vault import SecretVault, VaultError, initialize_key, parse_acl, parse_connectors


def _print(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="memorybridge")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("spool-put", help="Durably queue one memory locally; never needs network")
    sp.add_argument("--agent", required=True)
    sp.add_argument("--session-id")
    sp.add_argument("--role", default="memory")
    sp.add_argument("--project")
    sp.add_argument("--idempotency-key")
    sp.add_argument("--content")
    sp.add_argument("--stdin", action="store_true")

    sub.add_parser("spool-json", help="Read a MemoryPut-compatible JSON object from stdin")

    st = sub.add_parser("spool-transcript", help="Chunk a transcript into the local crash-safe spool")
    st.add_argument("--agent", required=True)
    st.add_argument("--session-id")
    st.add_argument("--path", required=True)

    ss = sub.add_parser("spool-sync")
    ss.add_argument("--daemon", action="store_true")
    ss.add_argument("--max-items", type=int, default=100)

    sub.add_parser("status")

    vi = sub.add_parser("vault-init", help="Create the owner-only encryption key for the optional credential vault")
    vi.add_argument("--force", action="store_true", help="Replace the existing key; this makes old vault data unreadable")

    vp = sub.add_parser("vault-put", help="Add or rotate one credential locally; never pass its value as an argument")
    vp.add_argument("alias")
    vp.add_argument("--kind", default="generic")
    vp.add_argument("--username")
    vp.add_argument("--connector", action="append", default=[])
    vp.add_argument("--expires-at")
    vp.add_argument("--stdin", action="store_true", help="Read the secret value from stdin instead of an interactive prompt")
    vp.add_argument("--replace", action="store_true")

    vl = sub.add_parser("vault-list", help="List credential metadata without showing values")
    vl.add_argument("--principal", action="append", default=[])

    vr = sub.add_parser("vault-remove", help="Remove one credential locally")
    vr.add_argument("alias")

    sc = sub.add_parser("snapshot-create")
    sc.add_argument("--collection", action="append")

    sv = sub.add_parser("archive-verify")
    sv.add_argument("manifest")

    sr = sub.add_parser("restore-latest")
    sr.add_argument("collection")
    sr.add_argument("--force", action="store_true")

    ix = sub.add_parser("index-once")
    ix.add_argument("--limit", type=int, default=50)

    sb = sub.add_parser("search-index-backfill", help="Idempotently backfill the unified search index")
    sb.add_argument("--source", action="append", help="One configured source collection; may be repeated")
    sb.add_argument("--page-size", type=int, default=128)
    sb.add_argument("--batch-size", type=int)
    sb.add_argument("--max-pages", type=int, help="Bound one run; the next run resumes from its checkpoint")
    sb.add_argument("--reconcile", action="store_true", help="Rescan sources without deleting the derived index")

    sr = sub.add_parser("search-index-retry", help="Retry failed unified search-index records")
    sr.add_argument("--limit", type=int, default=32)
    sr.add_argument("--force", action="store_true", help="Retry now, ignoring the per-record backoff")

    gr = sub.add_parser("ground-reality", help="Import operator-provided observations and refresh Living Truth")
    gr.add_argument("--no-local-files", action="store_true")

    cf = sub.add_parser("consolidate-facts", help="Run zero-external-token autonomous fact consolidation")
    cf.add_argument("--dry-run", action="store_true")
    cf.add_argument("--max-records", type=int, default=60)
    cf.add_argument("--no-local-files", action="store_true")

    sub.add_parser("living-brief", help="Print the current rendered Living Truth Brief")
    lf = sub.add_parser("living-facts", help="List active or superseded Living Truth facts")
    lf.add_argument("--status", default="active", choices=("active", "superseded", "all"))

    ds = sub.add_parser(
        "deployment-seal",
        help="Read-only client/archive seal; optional isolated Qdrant recovery drill",
    )
    ds.add_argument("--archive-dir", type=Path)
    ds.add_argument("--qdrant-url", help="Explicit live Qdrant URL to probe; never inferred for this command")
    ds.add_argument("--qdrant-api-key-env", default="MEMORYBRIDGE_QDRANT_API_KEY")
    ds.add_argument("--mcp-url", help="Explicit MCP URL to probe with memory_status")
    ds.add_argument("--mcp-token-env", default="MEMORYBRIDGE_MCP_TOKEN")
    ds.add_argument("--drill-qdrant-url", help="Dedicated temporary Qdrant URL for snapshot restore/delete drill")
    ds.add_argument("--drill-qdrant-api-key-env", default="MEMORYBRIDGE_QDRANT_API_KEY")
    ds.add_argument("--drill-collection", help="Optional name; must start with __memorybridge_seal_")
    ds.add_argument(
        "--archive-only",
        action="store_true",
        help="Only seal the archive node; skip live probes and recovery drill",
    )
    ds.add_argument(
        "--latest-only",
        action="store_true",
        help="Hash only the latest snapshot, not all retained snapshots",
    )
    ds.add_argument("--expected-backup-hour", type=int, default=3)
    ds.add_argument("--max-age-hours", type=float)
    return p


async def _async_main(args: argparse.Namespace, settings: Settings) -> None:
    if args.cmd == "spool-sync":
        if args.daemon:
            await sync_daemon(settings)
        else:
            _print(await sync_once(settings, max_items=args.max_items))
        return
    if args.cmd == "status":
        service = MemoryService(settings)
        try:
            _print(await service.status())
        finally:
            await service.close()
        return
    if args.cmd == "index-once":
        service = MemoryService(settings)
        try:
            _print(await service.index_pending(limit=args.limit))
        finally:
            await service.close()
        return
    if args.cmd == "search-index-backfill":
        sources = tuple(args.source) if args.source else settings.all_source_collections
        unknown = set(sources) - set(settings.all_source_collections)
        if unknown:
            raise SystemExit(f"source collections are not configured: {', '.join(sorted(unknown))}")
        service = MemoryService(settings)
        try:
            _print(await service.backfill_search_index(
                source_collections=sources,
                page_size=args.page_size,
                batch_size=args.batch_size,
                max_pages=args.max_pages,
                reconcile=args.reconcile,
            ))
        finally:
            await service.close()
        return
    if args.cmd == "search-index-retry":
        service = MemoryService(settings)
        try:
            _print(await service.retry_search_index_failures(limit=args.limit, force=args.force))
        finally:
            await service.close()
        return
    if args.cmd == "ground-reality":
        _print(await run_reality_grounding(settings, sync_local_files=not args.no_local_files))
        return
    if args.cmd == "consolidate-facts":
        _print(await run_consolidation(
            settings,
            max_records=max(1, args.max_records),
            sync_local_files=not args.no_local_files,
            dry_run=args.dry_run,
        ))
        return
    if args.cmd == "living-brief":
        service = MemoryService(settings)
        try:
            _print(await service.get("living-brief"))
        finally:
            await service.close()
        return
    if args.cmd == "living-facts":
        service = MemoryService(settings)
        try:
            st = None if args.status == "all" else args.status
            _print(await service.living_truth.list_facts(status=st, use_cache=False))
        finally:
            await service.close()
        return
    manager = SnapshotManager(settings)
    try:
        if args.cmd == "snapshot-create":
            collections = args.collection or list(settings.effective_snapshot_collections)
            _print([await manager.create_archive(c) for c in collections])
        elif args.cmd == "restore-latest":
            _print(await manager.restore_latest(args.collection, force=args.force))
    finally:
        await manager.close()


def _open_vault(settings: Settings) -> SecretVault:
    return SecretVault(
        db_path=settings.vault_db_path,
        key_path=settings.vault_key_file,
        acl=parse_acl(settings.vault_acl),
        connectors=parse_connectors(settings.vault_connectors),
        connector_timeout=settings.vault_connector_timeout,
        audit_retention_days=settings.vault_audit_retention_days,
    )


def main() -> None:
    args = build_parser().parse_args()
    settings = Settings()
    if args.cmd == "vault-init":
        _print(initialize_key(settings.vault_key_file, force=args.force))
        return
    if args.cmd in {"vault-put", "vault-list", "vault-remove"}:
        try:
            if args.cmd == "vault-put":
                value = sys.stdin.read() if args.stdin else getpass.getpass("Credential value (hidden): ")
                if args.stdin:
                    value = value.rstrip("\n")
                vault = _open_vault(settings)
                try:
                    _print(
                        vault.put(
                            alias=args.alias,
                            value=value,
                            kind=args.kind,
                            username=args.username,
                            connectors=tuple(args.connector),
                            expires_at=args.expires_at,
                            replace=args.replace,
                        )
                    )
                finally:
                    vault.close()
            elif args.cmd == "vault-list":
                vault = _open_vault(settings)
                try:
                    principals = tuple(args.principal) or tuple(parse_acl(settings.vault_acl))
                    _print(vault.list_metadata(principals))
                finally:
                    vault.close()
            else:
                vault = _open_vault(settings)
                try:
                    _print(vault.remove(args.alias))
                finally:
                    vault.close()
        except VaultError as exc:
            raise SystemExit(str(exc)) from exc
        return
    if args.cmd == "spool-put":
        content = sys.stdin.read() if args.stdin else args.content
        if not content:
            raise SystemExit("content is required (--content or --stdin)")
        item = MemoryPut(
            content=content,
            source_agent=args.agent,
            session_id=args.session_id,
            role=args.role,
            project=args.project,
            idempotency_key=args.idempotency_key,
        )
        path = LocalSpool(settings.spool_dir).put(item)
        _print({"queued": True, "path": str(path)})
        return
    if args.cmd == "spool-json":
        item = MemoryPut.model_validate(json.load(sys.stdin))
        path = LocalSpool(settings.spool_dir).put(item)
        _print({"queued": True, "path": str(path)})
        return
    if args.cmd == "spool-transcript":
        count = spool_transcript(
            settings, agent=args.agent, path=Path(args.path), session_id=args.session_id
        )
        _print({"queued_chunks": count})
        return
    if args.cmd == "archive-verify":
        manager = SnapshotManager(settings)
        _print(manager.verify_manifest(Path(args.manifest)))
        return
    if args.cmd == "deployment-seal":
        qdrant_url = args.qdrant_url or os.getenv("MEMORYBRIDGE_QDRANT_URL")
        mcp_url = args.mcp_url or os.getenv("MEMORYBRIDGE_MCP_URL")
        result = asyncio.run(
            run_deployment_seal(
                settings,
                archive_dir=args.archive_dir,
                qdrant_url=qdrant_url,
                qdrant_api_key=os.getenv(args.qdrant_api_key_env, ""),
                mcp_url=mcp_url,
                mcp_token=os.getenv(args.mcp_token_env, ""),
                drill_qdrant_url=args.drill_qdrant_url,
                drill_qdrant_api_key=os.getenv(args.drill_qdrant_api_key_env, ""),
                drill_collection=args.drill_collection,
                archive_only=args.archive_only,
                expected_hour=args.expected_backup_hour,
                max_age_hours=args.max_age_hours,
                verify_all=not args.latest_only,
            )
        )
        _print(result)
        if not result["deployment_sealed"]:
            raise SystemExit(2)
        return
    asyncio.run(_async_main(args, settings))


if __name__ == "__main__":
    main()
