#!/usr/bin/env python3
"""Safe transactional schema downgrade from v0.6.0 ``ticket_orch_meta`` sidecar to v0.5.2.

Exports ``ticket_orch_meta`` rows to ``<root>/downgrade-backup-<ts>.json`` (0600),
drops ``ticket_orch_meta`` + resets ``PRAGMA user_version = 0`` inside ``BEGIN IMMEDIATE``,
and verifies that all 12 ``tickets`` columns and per-row canonical SHA256 digests remain
byte-for-byte identical.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Sequence

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from resource_broker import LEGACY_TICKET_COLUMNS, canonical_ticket_row_sha256  # noqa: E402


class DowngradeError(RuntimeError):
    pass


def _resolve_root(raw_root: str | None) -> Path:
    if raw_root:
        return Path(raw_root).expanduser()
    env_root = (os.environ.get("MULTI_AGENT_RESOURCE_ROOT") or "").strip()
    if env_root:
        return Path(env_root).expanduser()
    return Path.home() / ".local/state/multi-agent-collaboration/resources"


def _write_backup_0600(target_path: Path, payload: dict[str, Any]) -> None:
    tmp_path = target_path.parent / f".{target_path.name}.{os.getpid()}.tmp"
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, raw)
    finally:
        os.close(fd)
    os.replace(tmp_path, target_path)


def _collect_ticket_digests(db: sqlite3.Connection) -> tuple[list[str], dict[str, str]]:
    has_tickets = (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tickets'"
        ).fetchone()
        is not None
    )
    if not has_tickets:
        return [], {}
    cols = [r[1] for r in db.execute("PRAGMA table_info(tickets)").fetchall()]
    if cols != list(LEGACY_TICKET_COLUMNS):
        raise DowngradeError(
            f"UNEXPECTED_TICKETS_COLUMNS: expected 12 v0.5.2 columns {list(LEGACY_TICKET_COLUMNS)}, got {cols}"
        )
    digests: dict[str, str] = {}
    for row in db.execute("SELECT * FROM tickets ORDER BY id ASC").fetchall():
        d = dict(row)
        digests[d["id"]] = canonical_ticket_row_sha256(d)
    return cols, digests


def run_downgrade(root: str | Path | None = None, *, apply: bool = False) -> dict[str, Any]:
    resolved_root = _resolve_root(str(root) if root is not None else None)
    db_path = resolved_root / "queue.sqlite3"
    if not db_path.is_file():
        return {
            "status": "NO_DATABASE",
            "mode": "apply" if apply else "dry_run",
            "db_path": str(db_path),
            "meta_table_present": False,
            "meta_rows_exported": 0,
            "user_version_before": 0,
            "user_version_after": 0,
            "tickets_row_count": 0,
            "tickets_digests_verified": True,
            "backup_path": None,
        }

    if not apply:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            user_ver = int(db.execute("PRAGMA user_version").fetchone()[0])
            cols, digests = _collect_ticket_digests(db)
            has_meta = (
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ticket_orch_meta'"
                ).fetchone()
                is not None
            )
            meta_count = (
                int(db.execute("SELECT count(*) FROM ticket_orch_meta").fetchone()[0])
                if has_meta
                else 0
            )
            return {
                "status": "DRY_RUN_OK",
                "mode": "dry_run",
                "db_path": str(db_path),
                "meta_table_present": has_meta,
                "meta_rows_count": meta_count,
                "user_version_before": user_ver,
                "user_version_target": 0,
                "tickets_columns": cols,
                "tickets_row_count": len(digests),
                "tickets_digests_verified": True,
                "backup_path": None,
            }
        finally:
            db.close()

    ts_ms = int(time.time() * 1000)
    backup_path = resolved_root / f"downgrade-backup-{ts_ms}.json"
    db = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        try:
            user_ver_before = int(db.execute("PRAGMA user_version").fetchone()[0])
            cols_before, digests_before = _collect_ticket_digests(db)
            has_meta = (
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ticket_orch_meta'"
                ).fetchone()
                is not None
            )
            meta_rows = (
                [dict(r) for r in db.execute("SELECT * FROM ticket_orch_meta ORDER BY ticket_id ASC").fetchall()]
                if has_meta
                else []
            )
            backup_doc = {
                "schema": "mac-orch-db-downgrade-backup-v1",
                "exported_at": time.time(),
                "db_path": str(db_path),
                "user_version_before": user_ver_before,
                "meta_table_was_present": has_meta,
                "ticket_orch_meta_rows": meta_rows,
                "tickets_row_count": len(digests_before),
                "tickets_combined_sha256": hashlib.sha256(
                    json.dumps(digests_before, sort_keys=True).encode("utf-8")
                ).hexdigest(),
            }
            _write_backup_0600(backup_path, backup_doc)

            db.execute("DROP TABLE IF EXISTS ticket_orch_meta")
            db.execute("PRAGMA user_version = 0")
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

        # Post-commit verification of exact 12-col schema & per-row digests
        user_ver_after = int(db.execute("PRAGMA user_version").fetchone()[0])
        meta_still_there = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ticket_orch_meta'"
            ).fetchone()
            is not None
        )
        cols_after, digests_after = _collect_ticket_digests(db)
        if user_ver_after != 0 or meta_still_there:
            raise DowngradeError("POST_DOWNGRADE_SCHEMA_STATE_INVALID")
        if cols_after != list(LEGACY_TICKET_COLUMNS) or digests_after != digests_before:
            raise DowngradeError("POST_DOWNGRADE_TICKETS_DIGEST_MISMATCH")

        return {
            "status": "DOWNGRADED_TO_V052",
            "mode": "apply",
            "db_path": str(db_path),
            "meta_table_was_present": has_meta,
            "meta_rows_exported": len(meta_rows),
            "user_version_before": user_ver_before,
            "user_version_after": user_ver_after,
            "tickets_columns": cols_after,
            "tickets_row_count": len(digests_after),
            "tickets_digests_verified": True,
            "backup_path": str(backup_path),
        }
    finally:
        db.close()


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", default=None, help="Broker resource directory containing queue.sqlite3")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Inspect read-only without modifying queue.sqlite3 (default)")
    mode.add_argument("--apply", action="store_true", help="Export ticket_orch_meta backup and drop sidecar table in BEGIN IMMEDIATE")
    args = p.parse_args(argv)
    try:
        res = run_downgrade(args.root, apply=bool(args.apply))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    except (DowngradeError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"status": "ERROR", "reason": str(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
