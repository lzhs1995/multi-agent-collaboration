#!/usr/bin/env python3
"""mac-orch (v0.6.1) — Human-first CLI & single-screen control plane for multi-agent-collaboration.

Subcommands:
  status         Single-screen Unicode wireframe dashboard (disk, gateways, locks, runs)
  top            Live refreshing dashboard (Ctrl-C to exit, optional --sync-cmux)
  locks          Inspect shared resource leases & waiting queues (word-zotero, stata, rstudio, ports)
  acquire        Acquire or enqueue a shared resource lease (0-crash WAITING fallback)
  release        Release an active lease and automatically wake the next queued waiter
  reap           Reclaim dead-holder / TTL-stale leases and promote waiting tickets
  unlock         Safely unlock a stuck ticket or resource and promote next waiter
  init-spec      Generate a clean starter run.json specification template
  up             Validate and execute an isolated multi-slice orchestrated run
  interrupt      Deterministically interrupt a running slice or entire run (0 LLM tokens)
  merge          Trigger deterministic serial MergeQueue for a verified run
  rollback-info  Print exact 1-command rollback paths to v0.5.2
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Sequence
import unicodedata

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from orch import drivers  # noqa: E402
from orch import engine  # noqa: E402
from orch import resource_adapters  # noqa: E402
from orch import workspace_isolator  # noqa: E402
import resource_broker  # noqa: E402


DISK_FLOOR_BYTES = 40_000_000_000  # 40 GB hard floor (decimal bytes per agent-goal-disk)


def resolve_rollback_dir() -> Path:
    raw = (os.environ.get("MAC_ORCH_ROLLBACK_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".local/state/multi-agent-collaboration/rollback-v052-20261205"


ROLLBACK_DIR = resolve_rollback_dir()
ROLLBACK_SCRIPT = ROLLBACK_DIR / "rollback_to_v052.py"
QUEUE_DB_RESTORE_WARNING_ZH = (
    "警告：--restore-queue-db 会用 2026-12-05 15:13 的快照整库覆盖现役 queue.sqlite3，"
    "此后所有票据（含在途租约与排队票）都会丢失；只在人工核对两库差异后使用。"
)
ROLLBACK_README = ROLLBACK_DIR / "README-ROLLBACK.md"

STATION_SHORT_LABELS: dict[str, str] = {
    "linxi": "linxi",
    "chatflowsai-dario": "dario",
    "chatflowsai-boping": "boping",
    "chatflowsai-lzhs": "lzhs",
}


# ---------------------------------------------------------------------------
# CJK-aware display width & Unicode wireframe table renderer
# ---------------------------------------------------------------------------


def display_width(text: str) -> int:
    """Compute monospace terminal column width (CJK Wide/Fullwidth = 2, ASCII = 1)."""
    width = 0
    for ch in str(text or ""):
        if unicodedata.combining(ch):
            continue
        eaw = unicodedata.east_asian_width(ch)
        width += 2 if eaw in ("W", "F") else 1
    return width


def truncate_to_width(text: str, max_cols: int) -> str:
    s = str(text or "").replace("\n", " ").replace("\r", " ").strip()
    if max_cols <= 0:
        return ""
    if display_width(s) <= max_cols:
        return s
    if max_cols == 1:
        return "…"
    out: list[str] = []
    used = 0
    limit = max_cols - 1  # reserve 1 column for '…'
    for ch in s:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if used + w > limit:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def pad_to_width(text: str, target_cols: int) -> str:
    clipped = truncate_to_width(text, target_cols)
    pad = max(0, target_cols - display_width(clipped))
    return clipped + (" " * pad)


def render_unicode_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    max_col_widths: Sequence[int] | None = None,
) -> str:
    """Render a row-separated Unicode wireframe table (`┌─┬─┐ / ├─┼─┤ / └─┴─┘`)."""
    ncols = len(headers)
    norm_rows = [[str(c if c is not None else "-") for c in row[:ncols]] for row in rows]
    for r in norm_rows:
        while len(r) < ncols:
            r.append("-")

    widths: list[int] = []
    for idx in range(ncols):
        cap = max_col_widths[idx] if (max_col_widths and idx < len(max_col_widths)) else 48
        w = display_width(headers[idx])
        for r in norm_rows:
            w = max(w, display_width(truncate_to_width(r[idx], cap)))
        widths.append(min(cap, max(w, display_width(headers[idx]))))

    def hline(left: str, mid: str, right: str) -> str:
        return left + mid.join("─" * (w + 2) for w in widths) + right

    top = hline("┌", "┬", "┐")
    sep = hline("├", "┼", "┤")
    bot = hline("└", "┴", "┘")

    lines = [top]
    header_cells = [f" {pad_to_width(headers[i], widths[i])} " for i in range(ncols)]
    lines.append("│" + "│".join(header_cells) + "│")
    lines.append(sep)

    if not norm_rows:
        empty_msg = "（当前无记录）"
        inner_width = sum(widths) + 3 * (ncols - 1)
        lines.append("│ " + pad_to_width(empty_msg, inner_width) + " │")
        lines.append(bot)
        return "\n".join(lines)

    for r_idx, r in enumerate(norm_rows):
        cells = [f" {pad_to_width(r[i], widths[i])} " for i in range(ncols)]
        lines.append("│" + "│".join(cells) + "│")
        if r_idx + 1 < len(norm_rows):
            lines.append(sep)
    lines.append(bot)
    return "\n".join(lines)


def format_duration_short(seconds: float | int | None) -> str:
    if seconds is None:
        return "-"
    sec = max(0, int(float(seconds)))
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    hours = sec // 3600
    mins = (sec % 3600) // 60
    if hours < 48:
        return f"{hours}h{mins:02d}m"
    days = hours // 24
    rem_h = hours % 24
    return f"{days}d{rem_h:02d}h"


# ---------------------------------------------------------------------------
# Fast (<1s) host, gateway, lock, and run snapshot collector
# ---------------------------------------------------------------------------


def collect_disk_status(target_path: str | Path | None = None) -> dict[str, Any]:
    probe_dir = Path("/System/Volumes/Data")
    if target_path is not None:
        probe_dir = Path(target_path)
    elif not probe_dir.exists():
        probe_dir = Path.home()

    st = os.statvfs(str(probe_dir))
    free_bytes = int(st.f_bavail) * int(st.f_frsize)
    total_bytes = int(st.f_blocks) * int(st.f_frsize)
    free_gb = round(free_bytes / 1_000_000_000.0, 2)
    floor_gb = round(DISK_FLOOR_BYTES / 1_000_000_000.0, 1)
    ok = free_bytes >= DISK_FLOOR_BYTES
    return {
        "mount": str(probe_dir),
        "free_bytes": free_bytes,
        "total_bytes": total_bytes,
        "free_gb": free_gb,
        "floor_bytes": DISK_FLOOR_BYTES,
        "floor_gb": floor_gb,
        "status": "OK" if ok else "LOW_SPACE",
    }


def collect_gateways_parallel(timeout_sec: float = 0.25) -> list[dict[str, Any]]:
    stations = drivers.DEFAULT_MAGPIE_STATIONS

    def _one(item: tuple[str, int]) -> dict[str, Any]:
        res = drivers.probe_magpie_gateways([item], timeout_sec=timeout_sec)[0]
        d = res.to_dict()
        d["short_name"] = STATION_SHORT_LABELS.get(item[0], item[0])
        return d

    with ThreadPoolExecutor(max_workers=len(stations)) as pool:
        return list(pool.map(_one, stations))


def _collect_locks_snapshot(broker_root: Path) -> dict[str, Any]:
    db_file = broker_root / "queue.sqlite3"
    if not db_file.is_file():
        placeholders = [
            {
                "resource": spec["name"],
                "external_locks": spec.get("external_locks", []),
                "external_locks_free": True,
                "external_lock_status": "UNINITIALIZED_IDLE",
                "active": None,
                "waiting_count": 0,
                "waiting": [],
                "stale_candidate": False,
                "stale_classification": None,
            }
            for spec in sorted(
                resource_adapters.default_resource_Specs(broker_root=broker_root),
                key=lambda s: s["name"],
            )
        ]
        return {
            "timestamp": time.time(),
            "root": str(broker_root),
            "active_count": 0,
            "waiting_count": 0,
            "stale_candidate_count": 0,
            "resources": {item["resource"]: item for item in placeholders},
            "resource_list": placeholders,
        }

    broker = resource_broker.Broker(broker_root, readonly=True)
    try:
        # Ensure standard 4 resources appear in the dashboard view without mutating schema or rows.
        existing_names = (
            {r[0] for r in broker.db.execute("SELECT name FROM resources").fetchall()}
            if broker._has_table("resources")
            else set()
        )
        snap = broker.list_locks_snapshot()
    finally:
        broker.db.close()
    existing_map = dict(snap.get("resources") or {})
    resource_list = list(snap.get("resource_list") or [])

    for spec in resource_adapters.default_resource_Specs(broker_root=broker_root):
        name = spec["name"]
        if name not in existing_map and name not in existing_names:
            placeholder = {
                "resource": name,
                "external_locks": spec.get("external_locks", []),
                "external_locks_free": True,
                "external_lock_status": "UNREGISTERED_IDLE",
                "active": None,
                "waiting_count": 0,
                "waiting": [],
                "stale_candidate": False,
                "stale_classification": None,
            }
            existing_map[name] = placeholder
            resource_list.append(placeholder)

    resource_list.sort(key=lambda item: item["resource"])
    snap["resources"] = existing_map
    snap["resource_list"] = resource_list
    return snap


def collect_herdr_sessions_fast(timeout_sec: float = 0.4) -> list[dict[str, Any]]:
    herdr_bin = resource_broker.resolve_default_herdr_bin()
    resolved = herdr_bin if os.path.sep in herdr_bin else (shutil.which(herdr_bin) or "")
    if not resolved or not os.path.isfile(resolved) or not os.access(resolved, os.X_OK):
        return []
    try:
        proc = subprocess.run(
            [resolved, "session", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        raw = json.loads(proc.stdout)
        sessions = (
            raw.get("sessions")
            or (raw.get("result") or {}).get("sessions")
            or (raw if isinstance(raw, list) else [])
        )
        return [dict(s) for s in sessions if isinstance(s, dict)]
    except Exception:
        return []


def collect_full_status(
    *,
    state_dir: str | Path | None = None,
    broker_root: str | Path | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    resolved_state = workspace_isolator.default_state_dir(state_dir)
    resolved_broker = Path(
        broker_root
        or os.environ.get(
            "MULTI_AGENT_RESOURCE_ROOT",
            Path.home() / ".local/state/multi-agent-collaboration/resources",
        )
    ).expanduser()

    disk = collect_disk_status()
    gateways = collect_gateways_parallel(timeout_sec=0.25)
    locks = _collect_locks_snapshot(resolved_broker)
    port_leases = workspace_isolator.list_port_leases(state_dir=resolved_state)

    store = engine.RunStateStore(resolved_state)
    if run_id:
        runs = [store.load(run_id)]
    else:
        runs = store.list_runs(limit=15)

    herdr_sessions = collect_herdr_sessions_fast(timeout_sec=0.35)
    return {
        "schema": "mac-orch-status-v1",
        "generated_at": engine._utc_now(),
        "state_dir": str(resolved_state),
        "broker_root": str(resolved_broker),
        "disk": disk,
        "gateways": gateways,
        "locks": locks,
        "port_leases": {str(k): v for k, v in port_leases.items()},
        "runs": runs,
        "herdr_sessions": herdr_sessions,
    }


def render_status_board(snapshot: dict[str, Any]) -> str:
    sections: list[str] = []

    # 1) System Disk & Magpie Gateways Table
    disk = snapshot["disk"]
    disk_badge = "OK (>=40GB)" if disk["status"] == "OK" else "LOW_SPACE (<40GB!)"
    sys_rows: list[list[str]] = [
        [
            "磁盘空间 (statvfs)",
            disk["mount"],
            disk_badge,
            f"可用 {disk['free_gb']:.2f} GB / 底线 {disk['floor_gb']:.0f} GB",
        ]
    ]
    for gw in snapshot["gateways"]:
        short = gw.get("short_name") or gw["station"]
        addr = f"{short}:{gw['port']}"
        st = gw["status"]
        detail = gw.get("detail") or "-"
        if st == "HEALTHY":
            detail = f"{detail} ({gw['latency_ms']:.0f}ms)"
        sys_rows.append([f"网关 {gw['station']}", addr, st, detail])

    sections.append("【1】系统磁盘底线与本地 Magpie 网关状态")
    sections.append(
        render_unicode_table(
            ["组件", "入口/挂载点", "健康状态", "实测详情"],
            sys_rows,
            max_col_widths=[24, 24, 20, 36],
        )
    )

    # 2) Resource Locks & Port Leases Table
    lock_rows: list[list[str]] = []
    for item in snapshot["locks"].get("resource_list", []):
        rname = item["resource"]
        active = item.get("active")
        wcount = int(item.get("waiting_count") or 0)
        if active is None:
            state_str = "WAITING_ONLY" if wcount > 0 else "IDLE"
            holder_str = "-"
            held_str = "-"
            diag_str = "空闲可立即分配" if item.get("external_locks_free", True) else "外部 OS 锁占用中"
        else:
            is_stale = bool(active.get("stale_candidate"))
            state_str = "STALE_CANDIDATE" if is_stale else "ACTIVE"
            pane_part = active.get("pane_id") or active.get("agent_name") or ""
            sess_part = active.get("herdr_session") or ""
            loc = f"{sess_part}:{pane_part}".strip(":")
            holder_str = f"{loc} ({active['task_id']})" if loc else str(active["task_id"])
            held_raw = active.get("held_seconds")
            held_str = "unknown" if held_raw is None else format_duration_short(held_raw)
            diag_str = (
                f"疑似僵死 ({active.get('stale_classification')})，可执行 mac-orch reap/unlock"
                if is_stale
                else f"正常持有 (ticket={active['id'][:8]})"
            )
        lock_rows.append([rname, state_str, holder_str, held_str, str(wcount), diag_str])

    for port_str, lease in sorted((snapshot.get("port_leases") or {}).items(), key=lambda kv: int(kv[0])):
        lock_rows.append(
            [
                f"port-pool:{port_str}",
                "ACTIVE",
                f"{lease.get('run_id')}:{lease.get('slice_id')}",
                "-",
                "0",
                f"PID={lease.get('pid', '-')}",
            ]
        )

    sections.append("")
    sections.append("【2】共享运行时资源锁队列 (Word / Stata / RStudio / 端口池)")
    sections.append(
        render_unicode_table(
            ["资源名", "锁状态", "当前持有者", "已占用", "排队", "诊断与操作提示"],
            lock_rows,
            max_col_widths=[24, 16, 26, 8, 6, 36],
        )
    )

    # 3) Active Orchestrator Runs & Herdr Sessions Table
    run_rows: list[list[str]] = []
    for rdoc in snapshot.get("runs") or []:
        rid = str(rdoc.get("run_id") or "-")
        slices_map = rdoc.get("slices") or {}
        if not slices_map:
            run_rows.append(
                [
                    rid,
                    "-",
                    str(rdoc.get("stage") or "-"),
                    "-",
                    str(rdoc.get("base_branch") or "-"),
                    str(rdoc.get("blocker_zh") or rdoc.get("status") or "就绪"),
                ]
            )
            continue
        for sid, sdoc in sorted(slices_map.items()):
            pane_disp = (
                f"{sdoc.get('herdr_session')}:{sdoc.get('pane_id')}".strip(":")
                if (sdoc.get("herdr_session") or sdoc.get("pane_id"))
                else str(sdoc.get("driver") or "-")
            )
            port_val = sdoc.get("port")
            wt_disp = f":{port_val} {sdoc.get('branch') or sdoc.get('mode') or ''}".strip() if port_val else str(sdoc.get("branch") or sdoc.get("mode") or "-")
            st = str(sdoc.get("status") or "-")
            blocker = str(sdoc.get("blocker_zh") or "").strip()
            reason_disp = f"{st} · {blocker}" if blocker else st
            run_rows.append(
                [
                    rid,
                    sid,
                    str(sdoc.get("stage") or "-"),
                    pane_disp,
                    wt_disp,
                    reason_disp,
                ]
            )

    for hs in snapshot.get("herdr_sessions") or []:
        sname = str(hs.get("name") or hs.get("session") or "-")
        sstatus = str(hs.get("status") or ("running" if hs.get("running") else "stopped"))
        if sstatus == "running":
            run_rows.append(
                [
                    f"[herdr] {sname}",
                    "-",
                    "live-session",
                    sname,
                    "-",
                    f"Herdr 会话在线 ({hs.get('version') or 'active'})",
                ]
            )

    sections.append("")
    sections.append("【3】编排器运行切片与活跃 Herdr 会话")
    sections.append(
        render_unicode_table(
            ["运行 / 会话 ID", "切片 ID", "当前阶段", "面板 / 驱动", "端口与分支", "状态与中文阻塞原因"],
            run_rows,
            max_col_widths=[22, 14, 14, 18, 22, 34],
        )
    )
    return "\n".join(sections)


def _sync_cmux_sidebar_summary(snapshot: dict[str, Any]) -> bool:
    ws_id = os.environ.get("CMUX_WORKSPACE_ID", "").strip()
    cmux_bin = (os.environ.get("MAC_ORCH_CMUX_BIN") or shutil.which("cmux") or "/opt/homebrew/bin/cmux").strip()
    if not ws_id or not (os.path.isfile(cmux_bin) and os.access(cmux_bin, os.X_OK)):
        return False
    locks = snapshot["locks"]
    runs = snapshot.get("runs") or []
    active_runs = sum(1 for r in runs if r.get("status") in {"running", "merging", "blocked"})
    summary = (
        f"runs:{active_runs} locks:{locks.get('active_count', 0)}A/"
        f"{locks.get('waiting_count', 0)}W disk:{snapshot['disk']['free_gb']:.0f}GB"
    )
    try:
        proc = subprocess.run(
            [cmux_bin, "set-status", "mac-orch", summary],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def cmd_status(args: argparse.Namespace) -> int:
    snap = collect_full_status(
        state_dir=args.state_dir,
        broker_root=args.broker_root,
        run_id=args.run,
    )
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
    else:
        print(render_status_board(snap))
    return 0


def cmd_top(args: argparse.Namespace) -> int:
    interval = max(0.5, float(args.interval))
    max_iters = int(args.iterations) if args.iterations is not None else 0
    if max_iters == 0 and not sys.stdout.isatty():
        max_iters = 1
    count = 0
    try:
        while True:
            snap = collect_full_status(
                state_dir=args.state_dir,
                broker_root=args.broker_root,
                run_id=args.run,
            )
            if args.sync_cmux:
                _sync_cmux_sidebar_summary(snap)
            if sys.stdout.isatty():
                sys.stdout.write("\x1b[2J\x1b[H")
            header = f"mac-orch top · 刷新时间 {snap['generated_at']} · 间隔 {interval:g}s (按 Ctrl-C 退出)"
            print(header)
            print(render_status_board(snap))
            sys.stdout.flush()
            count += 1
            if max_iters > 0 and count >= max_iters:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n已退出 mac-orch top 实时看板。")
    return 0


def cmd_locks(args: argparse.Namespace) -> int:
    broker_root = Path(
        args.broker_root
        or os.environ.get(
            "MULTI_AGENT_RESOURCE_ROOT",
            Path.home() / ".local/state/multi-agent-collaboration/resources",
        )
    ).expanduser()
    snap = _collect_locks_snapshot(broker_root)
    if args.json:
        print(json.dumps(snap, ensure_ascii=False, indent=2))
        return 0

    rows: list[list[str]] = []
    for item in snap.get("resource_list", []):
        active = item.get("active")
        wlist = item.get("waiting") or []
        if active is None:
            st = "WAITING_ONLY" if wlist else "IDLE"
            holder = "-"
            held = "-"
            tid = "-"
            note = "无活动持有者"
        else:
            st = "STALE_CANDIDATE" if active.get("stale_candidate") else "ACTIVE"
            tid = active["id"][:12]
            loc = f"{active.get('herdr_session') or ''}:{active.get('pane_id') or active.get('agent_name') or ''}".strip(":")
            holder = f"{loc} ({active['task_id']})" if loc else str(active["task_id"])
            held_raw = active.get("held_seconds")
            held = "unknown" if held_raw is None else format_duration_short(held_raw)
            note = active.get("stale_classification") or "正常租约"
        wait_desc = (
            f"{len(wlist)} 排队 (队首: {wlist[0]['task_id'][:18]})"
            if wlist
            else "0"
        )
        rows.append([item["resource"], st, tid, holder, held, wait_desc, note])

    print(
        render_unicode_table(
            ["资源名", "状态", "Ticket 前缀", "当前持有者", "已占用", "等待队列", "健康诊断"],
            rows,
            max_col_widths=[24, 16, 14, 26, 8, 26, 24],
        )
    )
    return 0


def cmd_register_resources(args: argparse.Namespace) -> int:
    broker = resource_broker.Broker(args.broker_root)
    try:
        res = broker.register_standard_resources(
            word_lock_path=args.word_lock,
            stata_lock_path=args.stata_lock,
            rstudio_lock_path=args.rstudio_lock,
            stata_port=args.stata_port,
            rstudio_session=args.rstudio_session,
            extra_ports=args.extra_port or [],
        )
    except (resource_broker.ResourceBusy, ValueError) as exc:
        print(json.dumps({"status": "BLOCKED", "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    finally:
        broker.db.close()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_acquire(args: argparse.Namespace) -> int:
    broker = resource_broker.Broker(args.broker_root)
    try:
        res = broker.acquire_or_enqueue(
            args.task_id,
            args.workspace_uuid or "",
            args.surface_uuid or "",
            args.resource,
            herdr_session=args.herdr_session or "",
            pane_id=args.pane_id or "",
            agent_name=args.agent_name or "",
            agent_kind=args.agent_kind or "",
            holder_pid=args.holder_pid,
            ttl_seconds=args.ttl_seconds,
        )
    except (resource_broker.ResourceBusy, ValueError) as exc:
        print(json.dumps({"status": "BLOCKED", "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    finally:
        broker.db.close()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_claim_wakeup(args: argparse.Namespace) -> int:
    broker = resource_broker.Broker(args.broker_root)
    try:
        res = broker.claim_wakeup(
            args.ticket,
            task_id=args.task_id,
            workspace_uuid=args.workspace_uuid,
            surface_uuid=args.surface_uuid,
        )
    except (resource_broker.ResourceBusy, ValueError) as exc:
        print(json.dumps({"status": "BLOCKED", "ticket": args.ticket, "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    finally:
        broker.db.close()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    broker = resource_broker.Broker(args.broker_root)
    try:
        proof: Any = "{}"
        if args.proof:
            p = Path(args.proof)
            proof = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else json.loads(args.proof)
        res = broker.release_and_wake(
            args.ticket,
            token=args.token,
            release_proof=proof,
            reconcile=args.reconcile,
        )
    except (resource_broker.ResourceBusy, ValueError) as exc:
        print(json.dumps({"status": "BLOCKED", "ticket": args.ticket, "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    finally:
        broker.db.close()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_reap(args: argparse.Namespace) -> int:
    broker = resource_broker.Broker(args.broker_root)
    try:
        res = broker.reclaim_stale_tickets(
            force_ticket_id=args.force_ticket,
            disposition_path=args.disposition_file,
            promote_next=not args.no_promote,
        )
    except (resource_broker.ResourceBusy, ValueError) as exc:
        print(json.dumps({"status": "BLOCKED", "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    finally:
        broker.db.close()
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        rows = [
            [
                r["resource"],
                r["id"][:12],
                r["task_id"],
                r.get("reclaimed_reason") or "RECLAIMED_STALE",
            ]
            for r in res.get("reclaimed", [])
        ]
        print(
            render_unicode_table(
                ["已回收资源", "Ticket", "原任务", "回收原因"],
                rows,
                max_col_widths=[24, 14, 30, 36],
            )
        )
        if res.get("promoted"):
            print(f"已自动唤醒队首等待票据：{len(res['promoted'])} 个。")
    return 0


def cmd_unlock(args: argparse.Namespace) -> int:
    broker = resource_broker.Broker(args.broker_root)
    try:
        res = broker.unlock(
            args.target,
            reason=args.reason,
            token=args.token,
            task_id=args.task_id,
            workspace_uuid=args.workspace_uuid,
            surface_uuid=args.surface_uuid,
            promote_next=not args.no_promote,
            force=args.force,
            disposition_path=args.disposition_file,
        )
    except (resource_broker.ResourceBusy, ValueError) as exc:
        err = {"status": "BLOCKED", "target": args.target, "reason": str(exc)}
        print(json.dumps(err, ensure_ascii=False, indent=2))
        return 2
    finally:
        broker.db.close()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    broker = resource_broker.Broker(args.broker_root)
    try:
        res = broker.cancel_ticket(
            args.ticket,
            reason=args.reason,
            task_id=args.task_id,
            workspace_uuid=args.workspace_uuid,
            surface_uuid=args.surface_uuid,
            force=args.force,
            disposition_path=args.disposition_file,
        )
    except (resource_broker.ResourceBusy, ValueError) as exc:
        print(json.dumps({"status": "BLOCKED", "ticket": args.ticket, "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    finally:
        broker.db.close()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_init_spec(args: argparse.Namespace) -> int:
    out_path = Path(args.output).expanduser().resolve()
    if out_path.exists() and not args.force:
        print(
            json.dumps(
                {"status": "ERROR", "reason": f"Output file already exists (pass --force to overwrite): {out_path}"},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    template = engine.starter_spec_template(repo_root=args.repo_root)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(template, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps({"status": "CREATED", "output": str(out_path), "run_id": template["run_id"]}, ensure_ascii=False, indent=2))
    else:
        print(f"已生成编排器启动规格模板：{out_path}")
        print(f"1. 预览干跑：mac-orch up --spec {out_path} --dry-run")
        print(f"2. 正式执行：mac-orch up --spec {out_path}")
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    spec_path = Path(args.spec).expanduser().resolve()
    if not spec_path.is_file():
        print(json.dumps({"status": "ERROR", "reason": f"Spec file not found: {spec_path}"}, ensure_ascii=False), file=sys.stderr)
        return 2
    raw_spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if args.skip_disk_gate and not workspace_isolator.disk_gate_missing_allowed():
        print(
            json.dumps(
                {
                    "status": "ERROR",
                    "reason": "SKIP_DISK_GATE_TEST_ONLY",
                    "detail": f"--skip-disk-gate requires {workspace_isolator.ALLOW_MISSING_DISK_GATE_ENV}=1 (isolated tests only)",
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2
    eng = engine.OrchestratorEngine(
        state_dir=args.state_dir,
        broker_root=args.broker_root,
        enforce_disk_gate=not args.skip_disk_gate,
    )
    result = eng.run_up(
        raw_spec,
        dry_run=args.dry_run,
        auto_merge=False if args.no_merge else None,
    )
    if args.json or args.dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"运行 {result.get('run_id')} 当前状态：{result.get('status')} (stage={result.get('stage')})")
        if result.get("blocker_zh"):
            print(f"阻塞/失败详情：{result['blocker_zh']}")
        print(f"状态文件：{eng.store.state_path(result['run_id'])}")
    status = str(result.get("status") or "")
    return 0 if status in {"DRY_RUN_OK", "done", "ready_to_merge"} else 1


def cmd_resume(args: argparse.Namespace) -> int:
    raw_spec = None
    if args.spec:
        spec_path = Path(args.spec).expanduser().resolve()
        if not spec_path.is_file():
            print(json.dumps({"status": "ERROR", "reason": f"Spec file not found: {spec_path}"}, ensure_ascii=False), file=sys.stderr)
            return 2
        raw_spec = json.loads(spec_path.read_text(encoding="utf-8"))
    eng = engine.OrchestratorEngine(state_dir=args.state_dir, broker_root=args.broker_root)
    result = eng.resume_run(
        args.run,
        slice_id=args.slice,
        spec=raw_spec,
        auto_merge=False if args.no_merge else None,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"运行 {result.get('run_id')} 续做后状态：{result.get('status')} (stage={result.get('stage')})")
        if result.get("blocker_zh"):
            print(f"阻塞/失败详情：{result['blocker_zh']}")
        print(f"状态文件：{eng.store.state_path(args.run)}")
    return 0 if str(result.get("status") or "") in {"done", "ready_to_merge"} else 1


def cmd_interrupt(args: argparse.Namespace) -> int:
    eng = engine.OrchestratorEngine(state_dir=args.state_dir, broker_root=args.broker_root)
    res = eng.interrupt_run(args.run, slice_id=args.slice)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    eng = engine.OrchestratorEngine(state_dir=args.state_dir, broker_root=args.broker_root)
    res = eng.merge_run(args.run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("status") == "done" else 1


def cmd_rollback_info(args: argparse.Namespace) -> int:
    rb_dir = resolve_rollback_dir()
    rb_script = rb_dir / "rollback_to_v052.py"
    rb_readme = rb_dir / "README-ROLLBACK.md"
    info = {
        "target_version": "v0.5.2 (f7c8a84a63b1)",
        "rollback_dir": str(rb_dir),
        "rollback_script": str(rb_script),
        "readme_path": str(rb_readme),
        "script_present": rb_script.is_file(),
        "commands": {
            "check_only": f"{rb_script} --check",
            "apply_one_command": f"{rb_script} --apply",
        },
        "not_recommended": {
            "apply_with_queue_db": f"{rb_script} --apply --restore-queue-db",
            "warning_zh": QUEUE_DB_RESTORE_WARNING_ZH,
        },
    }
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    rows = [
        ["1. 只读核验快照与差异", "校验 v0.5.2 快照 SHA256", "rollback_to_v052.py --check"],
        ["2. 一键原子回滚 v0.5.2", "恢复全部入口/配置/软链", "rollback_to_v052.py --apply"],
    ]
    print("【mac-orch -> v0.5.2 脱离黑箱一键回滚入口】")
    print(render_unicode_table(["步骤", "作用", "参数摘要"], rows, max_col_widths=[26, 28, 48]))
    print("\n直接复制执行的完整绝对路径命令：")
    print(f"  1. {rb_script} --check")
    print(f"  2. {rb_script} --apply")
    print(f"\n不推荐：{rb_script} --apply --restore-queue-db")
    print(f"  {QUEUE_DB_RESTORE_WARNING_ZH}")
    print(f"回滚说明文档：{rb_readme}（该脚本在仓库之外，未随本 PR 审查）")
    return 0


# ---------------------------------------------------------------------------
# Argument parser & CLI entrypoint
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mac-orch",
        description="Deterministic multi-agent orchestrator & single-screen human control plane (v0.6.1).",
    )
    p.add_argument("--state-dir", default=None, help="Override MAC_ORCH_STATE_DIR")
    p.add_argument("--broker-root", default=None, help="Override MULTI_AGENT_RESOURCE_ROOT")

    sub = p.add_subparsers(dest="subcommand", required=True)

    p_status = sub.add_parser("status", help="Print single-screen Unicode wireframe status board")
    p_status.add_argument("--run", default=None, help="Filter to a specific run_id")
    p_status.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_status.set_defaults(func=cmd_status)

    p_top = sub.add_parser("top", help="Live refreshing dashboard (Ctrl-C to exit)")
    p_top.add_argument("--interval", type=float, default=3.0, help="Refresh interval in seconds (default: 3)")
    p_top.add_argument("--iterations", type=int, default=None, help="Stop after N refreshes (optional)")
    p_top.add_argument("--run", default=None, help="Filter to a specific run_id")
    p_top.add_argument("--sync-cmux", action="store_true", help="Sync compact summary to cmux sidebar status")
    p_top.set_defaults(func=cmd_top)

    p_locks = sub.add_parser("locks", help="Inspect shared resource leases and waiting queues")
    p_locks.add_argument("--json", action="store_true", help="Emit JSON snapshot")
    p_locks.set_defaults(func=cmd_locks)

    for reg_name in ("register-resources", "register-standard"):
        p_reg = sub.add_parser(reg_name, help="Explicitly register standard shared resources in queue.sqlite3")
        p_reg.add_argument("--word-lock", default=None, help="Optional word-automation.lock path override")
        p_reg.add_argument("--stata-lock", default=None, help="Optional external OS lock path for Stata")
        p_reg.add_argument("--rstudio-lock", default=None, help="Optional external OS lock path for RStudio")
        p_reg.add_argument("--stata-port", type=int, default=17485)
        p_reg.add_argument("--rstudio-session", default="default")
        p_reg.add_argument("--extra-port", type=int, action="append", default=[])
        p_reg.set_defaults(func=cmd_register_resources)

    p_acq = sub.add_parser("acquire", help="Acquire or enqueue a shared resource lease (requires explicit registration)")
    p_acq.add_argument("--resource", required=True, help="Resource name (e.g. stata-workbench:17485)")
    p_acq.add_argument("--task-id", required=True, help="Caller task or run:slice identifier")
    p_acq.add_argument("--workspace-uuid", default="")
    p_acq.add_argument("--surface-uuid", default="")
    p_acq.add_argument("--herdr-session", default="")
    p_acq.add_argument("--pane-id", default="")
    p_acq.add_argument("--agent-name", default="")
    p_acq.add_argument("--agent-kind", default="")
    p_acq.add_argument("--holder-pid", type=int, default=None)
    p_acq.add_argument("--ttl-seconds", type=float, default=900.0)
    p_acq.set_defaults(func=cmd_acquire)

    p_claim = sub.add_parser("claim-wakeup", help="Claim lease token for a promoted ticket using 3-tuple owner identity")
    p_claim.add_argument("--ticket", required=True, help="Promoted ticket UUID")
    p_claim.add_argument("--task-id", required=True, help="Exact owner task_id")
    p_claim.add_argument("--workspace-uuid", required=True, help="Exact owner workspace_uuid")
    p_claim.add_argument("--surface-uuid", required=True, help="Exact owner surface_uuid")
    p_claim.set_defaults(func=cmd_claim_wakeup)

    p_rel = sub.add_parser("release", help="Release an active ticket (mandatory --token) and wake next waiter")
    p_rel.add_argument("--ticket", required=True, help="Ticket UUID to release")
    p_rel.add_argument("--token", required=True, help="Mandatory lease token for ticket owner")
    p_rel.add_argument("--proof", default=None, help="Optional JSON string or path to release proof")
    p_rel.add_argument("--reconcile", action="store_true", help="Reconcile an expired lease")
    p_rel.set_defaults(func=cmd_release)

    p_reap = sub.add_parser("reap", help="Reclaim verified dead-holder or expired stale tickets")
    p_reap.add_argument("--force-ticket", default=None, help="Force reclaim a specific ticket UUID (human-only)")
    p_reap.add_argument("--disposition-file", default=None, help="Human-approved signed disposition JSON for --force-ticket")
    p_reap.add_argument("--no-promote", action="store_true", help="Do not auto-promote next waiting ticket")
    p_reap.add_argument("--json", action="store_true", help="Emit JSON report")
    p_reap.set_defaults(func=cmd_reap)

    p_unlock = sub.add_parser("unlock", help="Unlock own ticket (--token / 3-tuple) or expired stale lease")
    p_unlock.add_argument("target", help="Ticket UUID or resource name (e.g. word-zotero)")
    p_unlock.add_argument("--token", default=None, help="Matching lease token to unlock active ticket without --force")
    p_unlock.add_argument("--task-id", default=None, help="Owner task_id (required when cancelling WAITING ticket)")
    p_unlock.add_argument("--workspace-uuid", default=None, help="Owner workspace_uuid (required when cancelling WAITING ticket)")
    p_unlock.add_argument("--surface-uuid", default=None, help="Owner surface_uuid (required when cancelling WAITING ticket)")
    p_unlock.add_argument("--force", action="store_true", help="Human-only override requiring interactive TTY or --disposition-file")
    p_unlock.add_argument("--disposition-file", default=None, help="Human-approved signed disposition JSON for --force")
    p_unlock.add_argument("--reason", default="HUMAN_CLI_UNLOCK", help="Audit reason recorded in release_proof")
    p_unlock.add_argument("--no-promote", action="store_true", help="Do not promote next waiting ticket")
    p_unlock.set_defaults(func=cmd_unlock)

    p_cancel = sub.add_parser("cancel", help="Cancel own WAITING ticket (requires exact 3-tuple owner match)")
    p_cancel.add_argument("--ticket", required=True, help="Waiting ticket UUID")
    p_cancel.add_argument("--task-id", default=None)
    p_cancel.add_argument("--workspace-uuid", default=None)
    p_cancel.add_argument("--surface-uuid", default=None)
    p_cancel.add_argument("--force", action="store_true", help="Human-only override requiring interactive TTY or --disposition-file")
    p_cancel.add_argument("--disposition-file", default=None, help="Human-approved signed disposition JSON for --force")
    p_cancel.add_argument("--reason", default="CANCELLED_BY_OWNER")
    p_cancel.set_defaults(func=cmd_cancel)

    p_init = sub.add_parser("init-spec", help="Generate a starter run.json specification")
    p_init.add_argument("--output", required=True, help="Output path for starter run.json")
    p_init.add_argument("--repo-root", default=None, help="Target repository root (default: cwd)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_init.add_argument("--json", action="store_true", help="Emit JSON confirmation")
    p_init.set_defaults(func=cmd_init_spec)

    p_up = sub.add_parser("up", help="Run deterministic multi-slice orchestration from run.json")
    p_up.add_argument("--spec", required=True, help="Path to run.json specification")
    p_up.add_argument("--dry-run", action="store_true", help="Validate contract and print execution plan only")
    p_up.add_argument("--no-merge", action="store_true", help="Stop at ready_to_merge before serial MergeQueue")
    p_up.add_argument("--skip-disk-gate", action="store_true", help="Skip 40GB disk gate (for isolated unit tests)")
    p_up.add_argument("--json", action="store_true", help="Emit JSON run state")
    p_up.set_defaults(func=cmd_up)

    p_int = sub.add_parser("interrupt", help="Deterministically interrupt a run or specific slice")
    p_int.add_argument("--run", required=True, help="Target run_id")
    p_int.add_argument("--slice", default=None, help="Optional slice_id (default: interrupt entire run)")
    p_int.set_defaults(func=cmd_interrupt)

    p_res = sub.add_parser(
        "resume",
        help="Re-run unfinished slices of a run in their own worktrees (manual; done/ready_to_merge slices are kept)",
    )
    p_res.add_argument("--run", required=True, help="Target run_id")
    p_res.add_argument("--slice", default=None, help="Optional slice_id (default: every unfinished slice)")
    p_res.add_argument("--spec", default=None, help="Original run.json (only for runs started before v0.6.1)")
    p_res.add_argument("--no-merge", action="store_true", help="Stop at ready_to_merge before serial MergeQueue")
    p_res.add_argument("--json", action="store_true", help="Emit JSON run state")
    p_res.set_defaults(func=cmd_resume)

    p_merge = sub.add_parser("merge", help="Run serial MergeQueue for a verified run")
    p_merge.add_argument("--run", required=True, help="Target run_id")
    p_merge.set_defaults(func=cmd_merge)

    p_rb = sub.add_parser("rollback-info", help="Show exact 1-command rollback instructions to v0.5.2")
    p_rb.add_argument("--json", action="store_true", help="Emit JSON rollback info")
    p_rb.set_defaults(func=cmd_rollback_info)

    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (engine.EngineError, drivers.DriverError, workspace_isolator.WorkspaceIsolationError) as exc:
        print(
            json.dumps(
                {"status": "ERROR", "code": getattr(exc, "code", type(exc).__name__), "message": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
