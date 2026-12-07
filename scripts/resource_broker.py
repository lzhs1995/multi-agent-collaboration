#!/usr/bin/env python3
"""Durable cross-workspace resource queue; leases never expire into ownership."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack, nullcontext
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid

_EXECUTION_LOADED_CODE = sys._getframe().f_code
__execution_pin__ = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

DEFAULT_HERDR_BIN = None
DEFAULT_ROSTER_BIN = None
ORCH_SCHEMA_USER_VERSION = 600
LEGACY_TICKET_COLUMNS = (
    "id",
    "task_id",
    "workspace_uuid",
    "surface_uuid",
    "resource",
    "status",
    "requested",
    "token",
    "expires",
    "pgid",
    "release_proof",
    "invocations",
)
AGENT_FORCE_BLOCK_ENV_VARS = (
    "HERDR_ENV",
    "HERDR_PANE_ID",
    "CLAUDECODE",
    "CODEX_SANDBOX",
    "CODEX_CI",
    "ANTIGRAVITY_CLI",
    "MAC_ORCH_SLICE_ID",
    "HERDR_SOCKET_PATH",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "CODEX_SANDBOX_NETWORK_DISABLED",
)
_CODEX_NAME_RE = re.compile(r"(?:^|[-_:\s/|\[])(?:codex|cx)(?:$|[-_0-9:\s/|\]])", re.IGNORECASE)
_CLAUDE_NAME_RE = re.compile(r"(?:^|[-_:\s/|\[])(?:claude|cc)(?:$|[-_0-9:\s/|\]])", re.IGNORECASE)
_AGY_NAME_RE = re.compile(r"(?:^|[-_:\s/|\[])(?:antigravity|agy)(?:$|[-_0-9:\s/|\]])", re.IGNORECASE)


class ResourceBusy(RuntimeError):
    pass


@contextmanager
def os_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise ResourceBusy("OS_LOCK_BUSY: " + str(path)) from e
        try:
            yield f
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def group_alive(pgid):
    if not pgid:
        return False
    try:
        os.killpg(int(pgid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def pid_alive(pid):
    if pid is None:
        return False
    try:
        val = int(pid)
    except (TypeError, ValueError):
        return False
    if val <= 0:
        return False
    try:
        os.kill(val, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def canonical_ticket_row_sha256(row: dict) -> str:
    """Compute exact ``word_restricted_broker.digest`` SHA256 over the 12 ``v0.5.2`` columns."""
    clean = {col: row[col] for col in LEGACY_TICKET_COLUMNS if col in row}
    encoded = json.dumps(
        clean,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _verify_human_force_authorization(
    row: dict,
    *,
    disposition_path=None,
    input_fn=None,
    environ=None,
    stdin=None,
    stdout=None,
) -> dict:
    """Gate ``--force`` mutations behind a typed ``CONFIRM <id8>`` on a real, non-agent terminal.

    A disposition JSON never replaces that confirmation: any process running as the user can write one
    (R3-B2). When supplied it must still match the row, and it is only recorded as evidence.
    This is a speed bump against agents, not a security boundary against code running as the user.
    """
    expected_sha = canonical_ticket_row_sha256(row)
    env = os.environ if environ is None else environ
    for var in AGENT_FORCE_BLOCK_ENV_VARS:
        if str(env.get(var) or "").strip():
            raise ResourceBusy("FORCE_REQUIRES_HUMAN_CONFIRMATION")

    disposition = None
    if disposition_path:
        disp_file = Path(disposition_path).expanduser()
        if not disp_file.is_file() or disp_file.is_symlink():
            raise ResourceBusy("FORCE_REQUIRES_HUMAN_CONFIRMATION")
        try:
            doc = json.loads(disp_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ResourceBusy("FORCE_REQUIRES_HUMAN_CONFIRMATION") from exc
        if (
            not isinstance(doc, dict)
            or doc.get("approved_by_human") is not True
            or doc.get("ticket_id") != row["id"]
            or doc.get("original_row_sha256") != expected_sha
        ):
            raise ResourceBusy("FORCE_REQUIRES_HUMAN_CONFIRMATION")
        disposition = str(disp_file.resolve())

    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    if not (
        hasattr(in_stream, "isatty")
        and in_stream.isatty()
        and hasattr(out_stream, "isatty")
        and out_stream.isatty()
    ):
        raise ResourceBusy("FORCE_REQUIRES_HUMAN_CONFIRMATION")

    expected_phrase = f"CONFIRM {row['id'][:8]}"
    prompt_text = f"Type {expected_phrase} to force-modify ticket: "
    try:
        if input_fn is not None:
            answer = str(input_fn(prompt_text) or "").strip()
        else:
            # Read the controlling terminal, not stdin, so piped input cannot answer for a human.
            with open("/dev/tty", "r+", encoding="utf-8") as tty:
                tty.write(prompt_text)
                tty.flush()
                answer = tty.readline().strip()
    except (EOFError, OSError) as exc:
        raise ResourceBusy("FORCE_REQUIRES_HUMAN_CONFIRMATION") from exc
    if answer != expected_phrase:
        raise ResourceBusy("FORCE_REQUIRES_HUMAN_CONFIRMATION")
    return {
        "force_auth_mode": "interactive_tty_confirm",
        "original_row_sha256": expected_sha,
        **({"disposition_path": disposition} if disposition else {}),
    }


def resolve_default_herdr_bin() -> str:
    """Resolve Herdr CLI preferring guarded ``~/.local/bin/herdr`` wrapper over raw binary."""
    env_bin = (os.environ.get("MAC_ORCH_HERDR_BIN") or os.environ.get("HERDR_BIN") or "").strip()
    if env_bin:
        return env_bin
    guarded = Path.home() / ".local/bin/herdr"
    if guarded.is_file() and os.access(guarded, os.X_OK):
        return str(guarded)
    which_bin = shutil.which("herdr")
    if which_bin:
        return which_bin
    roster_mod = sys.modules.get("herdr_roster")
    if roster_mod is None:
        sibling = Path(__file__).resolve().with_name("herdr_roster.py")
        if sibling.is_file():
            spec = importlib.util.spec_from_file_location("herdr_roster", sibling)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                try:
                    spec.loader.exec_module(mod)
                    roster_mod = mod
                except BaseException:
                    roster_mod = None
    if roster_mod is not None and hasattr(roster_mod, "resolve_herdr_bin"):
        return str(roster_mod.resolve_herdr_bin())
    fallback = "/opt/homebrew/bin/herdr"
    return fallback if (os.path.isfile(fallback) and os.access(fallback, os.X_OK)) else "herdr"


def resolve_default_roster_bin() -> str:
    """Resolve ``herdr-roster`` wrapper dynamically without hardcoded home paths."""
    env_bin = (os.environ.get("MAC_ORCH_ROSTER_BIN") or "").strip()
    if env_bin:
        return env_bin
    local_bin = Path.home() / ".local/bin/herdr-roster"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    which_bin = shutil.which("herdr-roster")
    if which_bin:
        return which_bin
    return ""


def _load_resource_adapters():
    mod = sys.modules.get("orch.resource_adapters")
    if mod is not None:
        return mod
    adapter_path = Path(__file__).resolve().parent / "orch" / "resource_adapters.py"
    if adapter_path.is_file():
        spec = importlib.util.spec_from_file_location("orch.resource_adapters", adapter_path)
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            sys.modules["orch.resource_adapters"] = module
            try:
                spec.loader.exec_module(module)
                return module
            except BaseException:
                sys.modules.pop("orch.resource_adapters", None)
                raise
    return None


def _coerce_uuid(raw, fallback_seed):
    if isinstance(raw, str) and raw.strip():
        try:
            return str(uuid.UUID(raw.strip()))
        except ValueError:
            return str(uuid.uuid5(uuid.NAMESPACE_OID, raw.strip()))
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, str(fallback_seed)))


def _normalize_agent_kind(raw: str | None) -> str:
    val = str(raw or "").strip().lower()
    if val == "antigravity":
        return "agy"
    if val in {"codex", "claude", "agy", "grok", "shell"}:
        return val
    return ""


def _infer_pane_agent_kind(pane: dict | None, agent_row: dict | None = None, agent_name: str = "") -> str | None:
    for rec in (pane, agent_row):
        if not isinstance(rec, dict):
            continue
        for key in ("agent", "effective_kind", "kind"):
            norm = _normalize_agent_kind(rec.get(key))
            if norm:
                return norm
            raw = str(rec.get(key) or "").strip().lower()
            if "codex" in raw:
                return "codex"
        sess = rec.get("agent_session")
        if isinstance(sess, dict):
            norm = _normalize_agent_kind(sess.get("agent"))
            if norm:
                return norm
        # Check BOTH Herdr's native ``label`` key and ``pane_label``.
        for text_key in ("label", "pane_label", "command", "terminal_title", "name", "agent_name"):
            txt = str(rec.get(text_key) or "").strip()
            if not txt:
                continue
            low = txt.lower()
            if "mg cx" in low or "codex" in low or _CODEX_NAME_RE.search(txt):
                return "codex"
            if "mg cc" in low or _CLAUDE_NAME_RE.search(txt):
                return "claude"
            if "agy-home" in low or _AGY_NAME_RE.search(txt):
                return "agy"
    if agent_name:
        stripped = agent_name.strip()
        if _CODEX_NAME_RE.search(stripped):
            return "codex"
    return None


def _probe_herdr_pane_state(herdr_bin, herdr_session, pane_id, *, agent_name="", runner=subprocess.run):
    """Read-only Herdr pane & agent lookup verifying ``pane_id`` <-> ``agent_name`` identity."""
    if not herdr_session or not (pane_id or agent_name):
        return {
            "pane_state": "unknown",
            "agent_kind": _infer_pane_agent_kind(None, None, agent_name),
            "resolved_pane_id": None,
            "target_mismatch": False,
            "reason": "NO_HERDR_COORDINATES",
        }
    binary = herdr_bin or resolve_default_herdr_bin()
    try:
        proc = runner(
            [binary, "--session", herdr_session, "pane", "list"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "pane_state": "unknown",
            "agent_kind": _infer_pane_agent_kind(None, None, agent_name),
            "resolved_pane_id": None,
            "target_mismatch": False,
            "reason": f"HERDR_UNAVAILABLE:{exc}",
        }
    if proc.returncode != 0:
        stderr_low = (proc.stderr or "").lower()
        if "not running" in stderr_low or "no such" in stderr_low or "not found" in stderr_low:
            return {
                "pane_state": "missing",
                "agent_kind": _infer_pane_agent_kind(None, None, agent_name),
                "resolved_pane_id": None,
                "target_mismatch": False,
                "reason": "HERDR_SESSION_NOT_RUNNING",
            }
        return {
            "pane_state": "unknown",
            "agent_kind": _infer_pane_agent_kind(None, None, agent_name),
            "resolved_pane_id": None,
            "target_mismatch": False,
            "reason": f"HERDR_PANE_LIST_EXIT_{proc.returncode}",
        }
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {
            "pane_state": "unknown",
            "agent_kind": _infer_pane_agent_kind(None, None, agent_name),
            "resolved_pane_id": None,
            "target_mismatch": False,
            "reason": "HERDR_JSON_INVALID",
        }
    panes = ((payload.get("result") or {}).get("panes")) if isinstance(payload, dict) else None
    if not isinstance(panes, list):
        panes = payload.get("panes") if isinstance(payload, dict) else None
    if not isinstance(panes, list):
        return {
            "pane_state": "unknown",
            "agent_kind": _infer_pane_agent_kind(None, None, agent_name),
            "resolved_pane_id": None,
            "target_mismatch": False,
            "reason": "HERDR_PANES_SCHEMA_UNKNOWN",
        }

    # Optional read-only ``agent list`` query to cross-check agent_name -> pane_id and agent kind.
    agents_list: list[dict] = []
    try:
        ag_proc = runner(
            [binary, "--session", herdr_session, "agent", "list"],
            capture_output=True,
            text=True,
            timeout=4.0,
            check=False,
        )
        if ag_proc.returncode == 0 and (ag_proc.stdout or "").strip().startswith("{"):
            ag_payload = json.loads(ag_proc.stdout)
            raw_agents = ((ag_payload.get("result") or {}).get("agents")) or ag_payload.get("agents")
            if isinstance(raw_agents, list):
                agents_list = [a for a in raw_agents if isinstance(a, dict)]
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        agents_list = []

    agent_by_pane = {str(a.get("pane_id")): a for a in agents_list if a.get("pane_id")}
    agent_by_name = {}
    for a in agents_list:
        nm = str(a.get("name") or a.get("agent_name") or "").strip()
        if nm:
            agent_by_name[nm] = a
    for p in panes:
        if isinstance(p, dict):
            nm = str(p.get("agent_name") or "").strip()
            if nm and nm not in agent_by_name:
                agent_by_name[nm] = p

    if pane_id and agent_name and agent_name in agent_by_name:
        mapped_pid = str(agent_by_name[agent_name].get("pane_id") or "").strip()
        if mapped_pid and mapped_pid != pane_id:
            return {
                "pane_state": "unknown",
                "agent_kind": _infer_pane_agent_kind(None, agent_by_name[agent_name], agent_name),
                "resolved_pane_id": None,
                "target_mismatch": True,
                "reason": f"TARGET_PANE_AGENT_MISMATCH:{pane_id}!={mapped_pid}",
            }

    target_pane_id = pane_id or (
        str(agent_by_name[agent_name].get("pane_id") or "").strip() if agent_name in agent_by_name else ""
    )

    for pane in panes:
        if not isinstance(pane, dict):
            continue
        if target_pane_id and pane.get("pane_id") == target_pane_id:
            arow = agent_by_pane.get(target_pane_id)
            if pane_id and agent_name and isinstance(arow, dict):
                arow_name = str(arow.get("name") or arow.get("agent_name") or "").strip()
                if arow_name and arow_name != agent_name:
                    return {
                        "pane_state": "unknown",
                        "agent_kind": _infer_pane_agent_kind(pane, arow, agent_name),
                        "resolved_pane_id": None,
                        "target_mismatch": True,
                        "reason": f"TARGET_PANE_AGENT_NAME_MISMATCH:{arow_name}!={agent_name}",
                    }
            p_ag_name = str(pane.get("agent_name") or "").strip()
            if pane_id and agent_name and p_ag_name and p_ag_name != agent_name:
                return {
                    "pane_state": "unknown",
                    "agent_kind": _infer_pane_agent_kind(pane, arow, agent_name),
                    "resolved_pane_id": None,
                    "target_mismatch": True,
                    "reason": f"TARGET_PANE_AGENT_NAME_MISMATCH:{p_ag_name}!={agent_name}",
                }
            kind = _infer_pane_agent_kind(pane, arow, agent_name)
            status = str(
                pane.get("agent_status")
                or (arow or {}).get("agent_status")
                or pane.get("status")
                or "idle"
            ).strip().lower()
            if status in {"working", "running", "busy", "thinking"}:
                return {
                    "pane_state": "working",
                    "agent_kind": kind,
                    "resolved_pane_id": target_pane_id,
                    "target_mismatch": False,
                    "raw_status": status,
                    "reason": "PANE_WORKING",
                }
            return {
                "pane_state": status or "idle",
                "agent_kind": kind,
                "resolved_pane_id": target_pane_id,
                "target_mismatch": False,
                "raw_status": status,
                "reason": "PANE_NOT_WORKING",
            }
    return {
        "pane_state": "missing",
        "agent_kind": _infer_pane_agent_kind(None, agent_by_name.get(agent_name), agent_name),
        "resolved_pane_id": None,
        "target_mismatch": False,
        "reason": "PANE_NOT_FOUND_IN_SESSION",
    }


def _write_wakeup_receipt_0600(broker_root: Path, payload: dict) -> Path:
    wakeups_dir = Path(broker_root) / "wakeups"
    wakeups_dir.mkdir(parents=True, exist_ok=True)
    tid = str(payload["ticket_id"])
    receipt_path = wakeups_dir / f"{tid}.json"
    tmp_path = wakeups_dir / f".{tid}.{os.getpid()}.tmp"
    raw_bytes = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, raw_bytes)
    finally:
        os.close(fd)
    os.replace(tmp_path, receipt_path)
    return receipt_path


def _default_herdr_wake(
    ticket,
    *,
    herdr_bin=DEFAULT_HERDR_BIN,
    roster_bin=DEFAULT_ROSTER_BIN,
    broker_root=None,
    runner=subprocess.run,
):
    """Deterministically wake a newly promoted Herdr agent without exposing tokens in prompts.

    - Writes a ``0600`` receipt JSON under ``<broker_root>/wakeups/<ticket_id>.json``.
    - Wakeup prompt text carries ONLY ``ticket=<id>`` + ``mac-orch claim-wakeup`` instructions
      (NEVER the secret lease token).
    - Treats ``codex`` and unrecognized/``unknown`` agent kinds conservatively via receipt-only
      deferral (zero ``herdr agent prompt``).
    - Verifies ``agent_name`` and ``pane_id`` resolve to the exact same ``pane_id``, requires
      strict JSON ``{"compose_state": "empty"}`` from ``check-draft``, and passes that verified
      ``pane_id`` to both ``check-draft`` and ``agent prompt``.
    """
    tid = str(ticket["id"])
    prompt_msg = (
        f"[LEASE_GRANTED:{ticket['resource']} ticket={tid}] "
        f"Shared resource is now assigned to you; run "
        f"`mac-orch claim-wakeup --ticket {tid}` with your task/workspace/surface owner tuple to claim your token."
    )
    root_dir = Path(
        broker_root
        or os.environ.get(
            "MULTI_AGENT_RESOURCE_ROOT",
            Path.home() / ".local/state/multi-agent-collaboration/resources",
        )
    ).expanduser()

    herdr_session = (ticket.get("herdr_session") or "").strip()
    pane_id = (ticket.get("pane_id") or "").strip()
    agent_name = (ticket.get("agent_name") or "").strip()
    explicit_kind = _normalize_agent_kind(ticket.get("agent_kind"))

    receipt_base = {
        "schema": "mac-orch-wakeup-receipt-v1",
        "ticket_id": tid,
        "resource": ticket["resource"],
        "token": ticket["token"],
        "task_id": ticket.get("task_id"),
        "workspace_uuid": ticket.get("workspace_uuid"),
        "surface_uuid": ticket.get("surface_uuid"),
        "herdr_session": herdr_session,
        "pane_id": pane_id,
        "agent_name": agent_name,
        "prompt": prompt_msg,
        "created_at": time.time(),
    }

    if not herdr_session or not (pane_id or agent_name):
        receipt_path = _write_wakeup_receipt_0600(
            root_dir,
            {**receipt_base, "agent_kind": explicit_kind or "unknown", "reason": "NO_HERDR_TARGET_RECORDED"},
        )
        return {
            "woken": False,
            "deferred": False,
            "delivery_verified": False,
            "reason": "NO_HERDR_TARGET_RECORDED",
            "receipt_path": str(receipt_path),
            "prompt": prompt_msg,
        }

    resolved_herdr = str(herdr_bin or resolve_default_herdr_bin())
    pane_info = _probe_herdr_pane_state(
        resolved_herdr, herdr_session, pane_id, agent_name=agent_name, runner=runner
    )
    if pane_info.get("target_mismatch"):
        receipt_path = _write_wakeup_receipt_0600(
            root_dir,
            {**receipt_base, "agent_kind": pane_info.get("agent_kind") or "unknown", "reason": pane_info["reason"]},
        )
        return {
            "woken": False,
            "deferred": True,
            "delivery_verified": False,
            "reason": pane_info["reason"],
            "receipt_path": str(receipt_path),
            "session": herdr_session,
            "pane_id": pane_id,
            "target": pane_id or agent_name,
            "prompt": prompt_msg,
        }

    detected_kind = explicit_kind or _normalize_agent_kind(pane_info.get("agent_kind"))
    verified_pane = pane_info.get("resolved_pane_id") or pane_id

    if detected_kind == "codex":
        receipt_path = _write_wakeup_receipt_0600(
            root_dir,
            {**receipt_base, "pane_id": verified_pane, "agent_kind": "codex", "reason": "CODEX_TUI_WAKE_VIA_RECEIPT_ONLY"},
        )
        return {
            "woken": False,
            "deferred": True,
            "delivery_verified": False,
            "agent_kind": "codex",
            "reason": "CODEX_TUI_WAKE_VIA_RECEIPT_ONLY",
            "receipt_path": str(receipt_path),
            "session": herdr_session,
            "pane_id": verified_pane,
            "target": verified_pane or agent_name,
            "prompt": prompt_msg,
        }

    if detected_kind not in {"claude", "agy", "grok"} or not verified_pane:
        defer_reason = (
            "UNRESOLVED_PANE_ID_WAKE_VIA_RECEIPT_ONLY"
            if not verified_pane
            else "UNKNOWN_AGENT_KIND_WAKE_VIA_RECEIPT_ONLY"
        )
        receipt_path = _write_wakeup_receipt_0600(
            root_dir,
            {**receipt_base, "pane_id": verified_pane, "agent_kind": detected_kind or "unknown", "reason": defer_reason},
        )
        return {
            "woken": False,
            "deferred": True,
            "delivery_verified": False,
            "agent_kind": detected_kind or "unknown",
            "reason": defer_reason,
            "receipt_path": str(receipt_path),
            "session": herdr_session,
            "pane_id": verified_pane,
            "target": verified_pane or agent_name,
            "prompt": prompt_msg,
        }

    resolved_roster = roster_bin if roster_bin is not None else resolve_default_roster_bin()
    roster_cmd = None
    if resolved_roster and (
        os.path.sep not in str(resolved_roster)
        or (Path(resolved_roster).exists() and os.access(resolved_roster, os.X_OK))
    ):
        roster_cmd = [str(resolved_roster)]
    else:
        sibling_roster = Path(__file__).resolve().with_name("herdr_roster.py")
        if sibling_roster.is_file():
            roster_cmd = [sys.executable, "-B", str(sibling_roster)]
        elif resolved_roster:
            roster_cmd = [str(resolved_roster)]

    compose_state = "unknown"
    if roster_cmd is not None:
        try:
            draft_proc = runner(
                [*roster_cmd, "check-draft", "--session", herdr_session, "--pane", verified_pane],
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            raw_out = (draft_proc.stdout or "").strip()
            # Strict JSON-only parsing: non-JSON output always maps to "unknown" (deferred).
            if raw_out.startswith("{") and raw_out.endswith("}"):
                try:
                    parsed = json.loads(raw_out)
                    if isinstance(parsed, dict):
                        cand_state = str(parsed.get("compose_state") or "unknown").strip().lower()
                        if cand_state in {"empty", "draft", "unknown"}:
                            compose_state = cand_state
                except json.JSONDecodeError:
                    compose_state = "unknown"
            if draft_proc.returncode != 0 and compose_state == "empty":
                compose_state = "draft" if draft_proc.returncode == 2 else "unknown"
        except (OSError, subprocess.TimeoutExpired) as exc:
            receipt_path = _write_wakeup_receipt_0600(
                root_dir,
                {**receipt_base, "pane_id": verified_pane, "agent_kind": detected_kind, "reason": f"CHECK_DRAFT_FAILED:{exc}"},
            )
            return {
                "woken": False,
                "deferred": True,
                "delivery_verified": False,
                "compose_state": "unknown",
                "agent_kind": detected_kind,
                "reason": f"CHECK_DRAFT_FAILED:{exc}",
                "receipt_path": str(receipt_path),
                "session": herdr_session,
                "pane_id": verified_pane,
                "target": verified_pane,
                "prompt": prompt_msg,
            }

    if compose_state != "empty":
        receipt_path = _write_wakeup_receipt_0600(
            root_dir,
            {
                **receipt_base,
                "pane_id": verified_pane,
                "agent_kind": detected_kind,
                "compose_state": compose_state,
                "reason": f"COMPOSER_NOT_EMPTY:{compose_state}",
            },
        )
        return {
            "woken": False,
            "deferred": True,
            "delivery_verified": False,
            "compose_state": compose_state,
            "agent_kind": detected_kind,
            "reason": f"COMPOSER_NOT_EMPTY:{compose_state}",
            "receipt_path": str(receipt_path),
            "session": herdr_session,
            "pane_id": verified_pane,
            "target": verified_pane,
            "prompt": prompt_msg,
        }

    receipt_path = _write_wakeup_receipt_0600(
        root_dir,
        {**receipt_base, "pane_id": verified_pane, "agent_kind": detected_kind, "compose_state": "empty"},
    )
    try:
        wake_proc = runner(
            [resolved_herdr, "--session", herdr_session, "agent", "prompt", verified_pane, prompt_msg],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "woken": False,
            "deferred": True,
            "delivery_verified": False,
            "compose_state": "empty",
            "agent_kind": detected_kind,
            "reason": f"HERDR_PROMPT_EXEC_ERROR:{exc}",
            "receipt_path": str(receipt_path),
            "session": herdr_session,
            "pane_id": verified_pane,
            "target": verified_pane,
            "prompt": prompt_msg,
        }

    ok = wake_proc.returncode == 0
    return {
        "woken": ok,
        "prompt_submitted": ok,
        "delivery_verified": False,
        "deferred": not ok,
        "compose_state": "empty",
        "agent_kind": detected_kind,
        "reason": "LEASE_GRANTED_PROMPT_SUBMITTED" if ok else f"HERDR_PROMPT_EXIT_{wake_proc.returncode}",
        "returncode": wake_proc.returncode,
        "receipt_path": str(receipt_path),
        "session": herdr_session,
        "pane_id": verified_pane,
        "target": verified_pane,
        "prompt": prompt_msg,
    }


class Broker:
    def __init__(self, root=None, *, readonly=False):
        self.root = Path(root or os.environ.get("MULTI_AGENT_RESOURCE_ROOT", Path.home() / ".local/state/multi-agent-collaboration/resources"))
        self.readonly = bool(readonly)
        db_file = self.root / "queue.sqlite3"
        if self.readonly:
            if db_file.is_file():
                uri = db_file.resolve().as_uri() + "?mode=ro"
                self.db = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
                self.db.row_factory = sqlite3.Row
                self.db.execute("PRAGMA query_only=ON")
            else:
                self.db = sqlite3.connect(":memory:", isolation_level=None)
                self.db.row_factory = sqlite3.Row
            return

        self.root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_file, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS resources(name TEXT PRIMARY KEY, external_locks TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS tickets(id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
            workspace_uuid TEXT NOT NULL, surface_uuid TEXT NOT NULL, resource TEXT NOT NULL,
            status TEXT NOT NULL, requested REAL NOT NULL, token TEXT, expires REAL, pgid INTEGER,
            release_proof TEXT);
          CREATE UNIQUE INDEX IF NOT EXISTS one_active_resource ON tickets(resource) WHERE status='ACTIVE';
        """)
        columns = {r[1] for r in self.db.execute("PRAGMA table_info(resources)")}
        if "release_requirements" not in columns:
            self.db.execute("ALTER TABLE resources ADD COLUMN release_requirements TEXT NOT NULL DEFAULT '{}'")
        ticket_columns = {r[1] for r in self.db.execute("PRAGMA table_info(tickets)")}
        if "invocations" not in ticket_columns:
            self.db.execute("ALTER TABLE tickets ADD COLUMN invocations INTEGER NOT NULL DEFAULT 0")

    def _has_table(self, name: str) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
            is not None
        )

    def _ensure_orch_meta_schema_in_tx(self) -> None:
        """Create sidecar ``ticket_orch_meta`` inside ``BEGIN IMMEDIATE`` without touching ``tickets``."""
        if not self.db.in_transaction:
            raise RuntimeError("ORCH_META_MIGRATION_REQUIRES_TRANSACTION")
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS ticket_orch_meta(
              ticket_id TEXT PRIMARY KEY REFERENCES tickets(id),
              herdr_session TEXT NOT NULL DEFAULT '',
              pane_id TEXT NOT NULL DEFAULT '',
              agent_name TEXT NOT NULL DEFAULT '',
              agent_kind TEXT NOT NULL DEFAULT '',
              holder_pid INTEGER DEFAULT NULL,
              granted_at REAL DEFAULT NULL,
              heartbeat_at REAL DEFAULT NULL,
              ttl_seconds REAL NOT NULL DEFAULT 900.0,
              reclaimed_reason TEXT DEFAULT NULL,
              released_at REAL DEFAULT NULL
            )
            """
        )
        self.db.execute(f"PRAGMA user_version = {ORCH_SCHEMA_USER_VERSION}")

    def get_orch_meta(self, ticket_id: str) -> dict | None:
        if not self._has_table("ticket_orch_meta"):
            return None
        row = self.db.execute(
            "SELECT * FROM ticket_orch_meta WHERE ticket_id=?", (ticket_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def _merged_ticket(self, ticket_id: str) -> dict:
        base = self.get(ticket_id)
        meta = self.get_orch_meta(ticket_id)
        if meta is None:
            return {
                **base,
                "herdr_session": "",
                "pane_id": "",
                "agent_name": "",
                "agent_kind": "",
                "holder_pid": None,
                "granted_at": None,
                "heartbeat_at": None,
                "ttl_seconds": None,
                "reclaimed_reason": None,
                "released_at": None,
            }
        merged = dict(base)
        for k, v in meta.items():
            if k != "ticket_id":
                merged[k] = v
        return merged

    def _force_protected_reason(self, ticket_id, resource):
        """Resources whose release needs a terminal receipt stay protected even under a human ``--force``."""
        if str(resource).startswith("nlm-account:"):
            return "NLM_ACCOUNT_REQUIRES_TERMINAL_RELEASE"
        if self._word_owned_lookup(ticket_id) is not None:
            return "WORD_OWNED_TRANSACTION_REQUIRES_ORIGINAL_RELEASE"
        return None

    def _word_owned_lookup(self, ticket_id: str):
        if not self._has_table("word_owned_transactions"):
            return None
        from word_owned_release import lookup
        return lookup(self.db, ticket_id)

    @staticmethod
    def _execution_module():
        broker_source = Path(__file__).read_bytes()
        if (hashlib.sha256(broker_source).hexdigest() != __execution_pin__
                or _EXECUTION_LOADED_CODE != compile(broker_source, __file__, 'exec', dont_inherit=True)):
            raise ResourceBusy('LOADED_BROKER_SOURCE_CHANGED')
        path = Path(__file__).resolve().with_name('resource_execution.py')
        name = 'resource_execution'
        module = sys.modules.get(name)
        if module is not None and Path(getattr(module, '__file__', '')).resolve() != path:
            raise ResourceBusy('FOREIGN_RESOURCE_EXECUTION_MODULE')
        source = path.read_bytes()
        if module is not None and (getattr(module, '__execution_pin__', None) != hashlib.sha256(source).hexdigest()
                or getattr(module, '_EXECUTION_LOADED_CODE', None) != compile(source, str(path), 'exec', dont_inherit=True)):
            raise ResourceBusy('LOADED_EXECUTION_SOURCE_CHANGED')
        if module is None:
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                # Compile source bytes explicitly; an old pyc is not this controller.
                exec(compile(source, str(path), 'exec', dont_inherit=True), module.__dict__)
            except BaseException:
                sys.modules.pop(name, None)
                raise
        return module

    def _execution(self):
        return self._execution_module().Execution(self, os_lock, group_alive)

    @staticmethod
    def validate_execution_contract(contract):
        """Read-only native preflight; does not construct a broker or open its DB."""
        return Broker._execution_module().validate_contract(contract)

    def _bound(self, ticket):
        if not self._has_table("resource_execution_bindings"):
            return False
        return self.db.execute('SELECT 1 FROM resource_execution_bindings WHERE ticket_id=?', (ticket,)).fetchone() is not None

    def request_enforced(self, contract):
        return self._execution().request(contract)

    def grant_enforced(self, ticket, ttl=600):
        if type(ttl) is not int:
            raise ValueError('INVALID_LEASE_TTL')
        execution = self._execution()
        with execution.locked_native(ticket):
            return execution.enrich(self._grant(ticket, ttl, execution=execution))

    def run_enforced(self, ticket, token, *, generation, operation, request_revision, attempt_id, **kwargs):
        return self._execution().run(ticket, token, generation=generation, operation=operation,
                                     request_revision=request_revision, attempt_id=attempt_id, **kwargs)

    def release_enforced(self, ticket, token, proof, *, generation, reconcile=False):
        execution = self._execution()
        with execution.locked_native(ticket):
            return execution.enrich(self._release(ticket, token, proof, reconcile,
                                                  execution=execution, generation=generation))

    def requeue_unsubmitted_enforced(self, ticket, token, *, generation):
        execution = self._execution()
        with execution.locked_native(ticket):
            with self.transaction():
                execution.local_check(ticket)
                row = self.get(ticket)
                binding, _ = execution.binding(ticket)
                if not token or row['token'] != token or type(generation) is not int or binding['generation'] != generation:
                    raise ResourceBusy('ORIGINAL_UNSUBMITTED_LEASE_REQUIRED')
                execution.requeue_unsubmitted(row, binding)
            return execution.enrich(self.get(ticket))

    def withdraw_enforced(self, ticket, *, attempt_id, contract_sha256):
        return self._execution().withdraw(ticket, attempt_id=attempt_id, contract_sha256=contract_sha256)

    @staticmethod
    def validate_word_pdf_contract(contract):
        module = Broker._execution_module()
        module.need(isinstance(contract, dict) and contract.get('schema') == module.WORD_SCHEMA,
                    'WORD_TYPED_CONTRACT_REQUIRED')
        return module.validate_contract(contract)

    def _word_execution(self):
        return self._execution_module().word_module().WordExecution(self, os_lock, group_alive)

    def run_word_pdf_enforced(self, ticket, token, *, generation, operation, request_revision, attempt_id):
        return self._word_execution().run_pdf(ticket, token, generation=generation, operation=operation,
                                              request_revision=request_revision, attempt_id=attempt_id)

    def release_word_pdf_enforced(self, ticket, token, proof, *, generation, reconcile=False):
        execution = self._word_execution()
        with execution.locked_native(ticket):
            return execution.enrich(self._release(ticket, token, proof, reconcile,
                                                  execution=execution, generation=generation))

    def inspect_word_pdf_enforced(self, ticket):
        """Original-attempt readback only; no native calls, replay or recovery."""
        return self._word_execution().inspect(ticket)

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def configure(self, resource, external_locks=(), release_requirements=None):
        paths = [str(Path(p).expanduser().resolve()) for p in external_locks]
        if release_requirements is None:
            release_requirements = ({"documents": 0, "windows": 0, "modal": False,
                                     "zotero_current_doc": False, "zotero_current_window": False, "pending": False}
                                    if resource == "word-zotero" else {})
        with self.transaction():
            existing = self.db.execute("SELECT * FROM resources WHERE name=?", (resource,)).fetchone()
            if existing and (json.loads(existing["external_locks"]) != paths or json.loads(existing["release_requirements"]) != release_requirements):
                raise ResourceBusy("RESOURCE_LOCK_MAPPING_IS_PINNED")
            self.db.execute("INSERT OR IGNORE INTO resources(name,external_locks,release_requirements) VALUES(?,?,?)", (resource, json.dumps(paths), json.dumps(release_requirements)))

    def lock_path(self, resource):
        return self.root / (hashlib.sha256(resource.encode()).hexdigest() + ".lock")

    def _external_free(self, resource):
        row = self.db.execute("SELECT * FROM resources WHERE name=?", (resource,)).fetchone()
        if not row:
            raise ValueError("RESOURCE_NOT_CONFIGURED")
        for path in json.loads(row["external_locks"]):
            with os_lock(path):
                pass

    def _external_free_nonblocking(self, resource):
        """Read-only non-raising check of external OS locks without mutating files or mtimes."""
        if not self._has_table("resources"):
            return True, "RESOURCE_TABLE_ABSENT"
        row = self.db.execute("SELECT * FROM resources WHERE name=?", (resource,)).fetchone()
        if not row:
            return False, "RESOURCE_NOT_CONFIGURED"
        for raw_path in json.loads(row["external_locks"] or "[]"):
            p = Path(raw_path)
            if not p.exists():
                continue
            try:
                with p.open("rb") as f:
                    try:
                        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return False, f"OS_LOCK_BUSY:{p}"
                    finally:
                        try:
                            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                        except OSError:
                            pass
            except OSError as exc:
                return False, f"OS_LOCK_ERROR:{exc}"
        broker_lock = self.lock_path(resource)
        if broker_lock.exists():
            try:
                with broker_lock.open("rb") as f:
                    try:
                        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return False, f"BROKER_LOCK_BUSY:{broker_lock}"
                    finally:
                        try:
                            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                        except OSError:
                            pass
            except OSError as exc:
                return False, f"BROKER_LOCK_ERROR:{exc}"
        return True, "OS_LOCKS_FREE"

    def _restricted_word_blocking(self):
        if not self._has_table("word_restricted_tickets"):
            return None
        return self.db.execute(
            "SELECT id,status FROM word_restricted_tickets WHERE status IN ('ACTIVE','PENDING') LIMIT 1"
        ).fetchone()

    def request(self, resource, task_id, workspace_uuid, surface_uuid, *, word_transaction=None):
        if not task_id.strip():
            raise ValueError("TASK_ID_REQUIRED")
        uuid.UUID(workspace_uuid)
        uuid.UUID(surface_uuid)
        if word_transaction is not None:
            from word_owned_release import validate_contract
            if resource != 'word-zotero':
                raise ValueError('WORD_TRANSACTION_RESOURCE_REQUIRED')
            validate_contract(word_transaction)
        with self.transaction():
            if self._has_table("resource_execution_bindings") and self.db.execute(
                'SELECT 1 FROM resource_execution_bindings e JOIN tickets t ON t.id=e.ticket_id WHERE t.resource=? AND t.task_id=?',
                (resource, task_id)).fetchone():
                raise ResourceBusy('ENFORCED_TASK_CANNOT_DOWNGRADE')
            if not self.db.execute("SELECT name FROM resources WHERE name=?", (resource,)).fetchone():
                raise ValueError("RESOURCE_NOT_CONFIGURED")
            old = self.db.execute("SELECT * FROM tickets WHERE resource=? AND task_id=? AND workspace_uuid=? AND surface_uuid=? AND status IN ('WAITING','ACTIVE')", (resource, task_id, workspace_uuid, surface_uuid)).fetchone()
            if old:
                if word_transaction is not None:
                    raise ResourceBusy('EXISTING_TICKET_CANNOT_OPT_IN')
                return dict(old)
            ticket = str(uuid.uuid4())
            self.db.execute("INSERT INTO tickets(id,task_id,workspace_uuid,surface_uuid,resource,status,requested) VALUES(?,?,?,?,?,'WAITING',?)", (ticket, task_id, workspace_uuid, surface_uuid, resource, time.time()))
            if word_transaction is not None:
                from word_owned_release import register
                register(self.db, ticket, word_transaction)
            return self.get(ticket)

    def get(self, ticket):
        row = self.db.execute("SELECT * FROM tickets WHERE id=?", (ticket,)).fetchone()
        if not row:
            raise ValueError("TICKET_NOT_FOUND")
        return dict(row)

    def grant(self, ticket, ttl=600):
        return self._grant(ticket, ttl)

    def _grant(self, ticket, ttl=600, *, execution=None):
        if not 1 <= ttl <= 86400:
            raise ValueError("INVALID_LEASE_TTL")
        with self.transaction():
            row = self.get(ticket)
            if self._bound(ticket) and execution is None:
                raise ResourceBusy('ENFORCED_API_REQUIRED')
            if execution is not None:
                execution.local_check(ticket)
            active = self.db.execute("SELECT * FROM tickets WHERE resource=? AND status='ACTIVE'", (row["resource"],)).fetchone()
            if active:
                reason = "EXPIRED_LEASE_NEEDS_RECONCILIATION" if active["expires"] <= time.time() else "RESOURCE_LEASE_BUSY"
                raise ResourceBusy(reason)
            # Restricted Word tickets share this database and resource lock.
            # Their table has no resource column: every row is word-zotero.
            # Keep this check in the grant's BEGIN IMMEDIATE transaction; an
            # unresolved restricted operation stays owned even after expiry.
            if row["resource"] == "word-zotero" and self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='word_restricted_tickets'"
            ).fetchone():
                restricted = self.db.execute(
                    "SELECT id,status FROM word_restricted_tickets WHERE status IN ('ACTIVE','PENDING') LIMIT 1"
                ).fetchone()
                if restricted:
                    raise ResourceBusy("RESTRICTED_WORD_UNRESOLVED: " + restricted["id"] + " (" + restricted["status"] + ")")
            first = self.db.execute("SELECT id FROM tickets WHERE resource=? AND status='WAITING' ORDER BY requested,id LIMIT 1", (row["resource"],)).fetchone()
            if not first or first["id"] != ticket:
                raise ResourceBusy("WAIT_YOUR_TURN")
            with nullcontext() if execution is not None else os_lock(self.lock_path(row["resource"])):
                if execution is None:
                    self._external_free(row["resource"])
                self.db.execute("UPDATE tickets SET status='ACTIVE', token=?, expires=? WHERE id=?", (str(uuid.uuid4()), time.time() + ttl, ticket))
                if execution is not None:
                    execution.granted(row)
            return self.get(ticket)

    def require(self, ticket, token, allow_expired=False):
        if self._bound(ticket):
            raise ResourceBusy('ENFORCED_API_REQUIRED')
        return self._require(ticket, token, allow_expired)

    def _require(self, ticket, token, allow_expired=False):
        row = self.get(ticket)
        if row["status"] != "ACTIVE" or not token or row["token"] != token:
            raise ResourceBusy("LEASE_OWNER_MISMATCH")
        if not allow_expired and row["expires"] <= time.time():
            raise ResourceBusy("EXPIRED_LEASE_NEEDS_RECONCILIATION")
        return row

    def withdraw(self, ticket, task_id, workspace_uuid, surface_uuid):
        """Only the exact owner may remove an abandoned waiting ticket."""
        with self.transaction():
            if self._bound(ticket):
                raise ResourceBusy('ENFORCED_API_REQUIRED')
            row = self.get(ticket)
            if row["status"] != "WAITING" or any(row[k] != v for k, v in (
                    ("task_id", task_id), ("workspace_uuid", workspace_uuid), ("surface_uuid", surface_uuid))):
                raise ResourceBusy("WAITING_TICKET_OWNER_REQUIRED")
            self.db.execute("UPDATE tickets SET status='WITHDRAWN' WHERE id=?", (ticket,))
        return self.get(ticket)

    def run(self, ticket, token, command, **kwargs):
        row = self.require(ticket, token)
        if not command or not isinstance(command, list):
            raise ValueError("ARGV_REQUIRED")
        with os_lock(self.lock_path(row["resource"])):
            row = self.require(ticket, token)
            from word_owned_release import lookup
            owned = lookup(self.db, ticket)
            if owned and row['invocations'] != 0:
                raise ResourceBusy('OWNED_TRANSACTION_ALREADY_INVOKED')
            if owned and (kwargs.get('text') is not True or kwargs.get('stdout') != subprocess.PIPE or
                          kwargs.get('stderr') != subprocess.PIPE or kwargs.get('shell')):
                raise ValueError('OWNED_WORKER_CAPTURE_REQUIRED')
            self._external_free(row["resource"])
            if owned:
                # Consume before dispatch. A crash or failed spawn is UNKNOWN,
                # never permission to submit the same native operation again.
                with self.transaction():
                    self.require(ticket, token)
                    changed = self.db.execute("UPDATE tickets SET invocations=1 WHERE id=? AND invocations=0 AND pgid IS NULL",
                                              (ticket,))
                    if changed.rowcount != 1:
                        raise ResourceBusy('OWNED_TRANSACTION_ALREADY_INVOKED')
            proc = subprocess.Popen(command, start_new_session=True, **kwargs)
            if owned:
                self.db.execute("UPDATE tickets SET pgid=? WHERE id=?", (proc.pid, ticket))
            else:
                self.db.execute("UPDATE tickets SET pgid=?,invocations=invocations+1 WHERE id=?", (proc.pid, ticket))
            try:
                stdout, stderr = proc.communicate()
            except BaseException:
                # Preserve the lease and PGID; never kill another application's jobs.
                raise
            empty = not group_alive(proc.pid)
            if empty:
                self.db.execute("UPDATE tickets SET pgid=NULL WHERE id=?", (ticket,))
            result = {"exit_code": proc.returncode, "stdout": stdout, "stderr": stderr,
                      "process_group_empty": empty, "pgid": proc.pid}
            if owned:
                from word_owned_release import record_result
                record_result(self.db, ticket, result)
            return result

    def release(self, ticket, token, proof, reconcile=False):
        return self._release(ticket, token, proof, reconcile)

    def _release(self, ticket, token, proof, reconcile=False, *, execution=None, generation=None):
        with self.transaction():
            if self._bound(ticket) and execution is None:
                raise ResourceBusy('ENFORCED_API_REQUIRED')
            if execution is not None:
                execution.local_check(ticket)
            row = self._require(ticket, token, allow_expired=True)
            if row["expires"] <= time.time() and not reconcile:
                raise ResourceBusy("EXPIRED_LEASE_NEEDS_RECONCILIATION")
            if proof.get("pending") is not False or proof.get("own_processes_empty") is not True or group_alive(row["pgid"]):
                raise ResourceBusy("DRAIN_REQUIRED")
            requirements = json.loads(self.db.execute("SELECT release_requirements FROM resources WHERE name=?", (row["resource"],)).fetchone()[0])
            from word_owned_release import lookup, verify_release
            owned = lookup(self.db, ticket)
            if requirements and not owned:
                observed = proof.get("observed_receipt", {})
                p = Path(observed.get("path", ""))
                if not p.is_absolute() or not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != observed.get("sha256"):
                    raise ResourceBusy("NATIVE_RELEASE_RECEIPT_REQUIRED")
                raw = json.loads(p.read_text())
                if raw.get("task_id") != row["task_id"]:
                    raise ResourceBusy("RELEASE_RECEIPT_TASK_MISMATCH")
                for key, expected in requirements.items():
                    if type(raw.get(key)) is not type(expected) or raw[key] != expected:
                        raise ResourceBusy("NATIVE_RELEASE_CONDITION_FAILED: " + key)
            if row["resource"].startswith("nlm-account:"):
                if proof.get("in_flight_requests") != []:
                    raise ResourceBusy("NLM_REMOTE_DRAIN_REQUIRED")
                no_request = proof.get("no_request_submitted") is True and row["invocations"] == 0
                if not no_request:
                    observed = proof.get("terminal_receipt") or {}
                    p = Path(observed.get("path", ""))
                    if not p.is_absolute() or not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != observed.get("sha256"):
                        raise ResourceBusy("NLM_TERMINAL_RECEIPT_REQUIRED")
                    raw = json.loads(p.read_text())
                    recorded_lease = raw.get("resource_lease") or {}
                    if (raw.get("remote_terminal") is not True or raw.get("process_group_empty") is not True
                            or raw.get("status") not in {"COMPLETE", "FAILED"} or not raw.get("request_id")
                            or recorded_lease.get("id") != ticket or recorded_lease.get("token") != token):
                        raise ResourceBusy("NLM_REMOTE_TERMINAL_NOT_PROVEN")
            with (nullcontext() if execution is not None else os_lock(self.lock_path(row["resource"]))), ExitStack() as held:
                if execution is None:
                    if owned:
                        mapping = self.db.execute('SELECT external_locks FROM resources WHERE name=?',
                                                  (row['resource'],)).fetchone()[0]
                        for lock in sorted(set(json.loads(mapping))):
                            held.enter_context(os_lock(lock))
                    else:
                        self._external_free(row["resource"])
                if execution is not None:
                    execution.check_release(row, proof, generation, reconcile)
                owned_checks = verify_release(row, owned, proof) if owned else {}
                checked = {**proof, "external_locks_probed_and_released": True,
                           "documents_verified": not owned and bool(requirements) and requirements.get("documents") == 0,
                           "released_at": time.time(), "reconciled": reconcile, **owned_checks}
                self.db.execute("UPDATE tickets SET status='RELEASED', release_proof=? WHERE id=?", (json.dumps(checked), ticket))
            return {**self.get(ticket), "release_proof": checked}

    def status(self):
        if not self._has_table("tickets"):
            return []
        return [dict(r) for r in self.db.execute("SELECT * FROM tickets ORDER BY requested")]

    # ------------------------------------------------------------------
    # v0.6.0 Deterministic Orchestrator Lease, Reaper & Auto-Wakeup APIs
    # ------------------------------------------------------------------

    def _adapter_registry(self, adapter_registry=None):
        if adapter_registry is not None:
            return adapter_registry
        adapters = _load_resource_adapters()
        if adapters is None:
            return None
        word_lock_path = None
        if self._has_table("resources"):
            row = self.db.execute("SELECT external_locks FROM resources WHERE name='word-zotero'").fetchone()
            if row and row["external_locks"]:
                locks = json.loads(row["external_locks"])
                if locks:
                    word_lock_path = locks[0]
        return adapters.ResourceAdapterRegistry(word_lock_path=word_lock_path)

    def register_standard_resources(
        self,
        *,
        word_lock_path=None,
        stata_lock_path=None,
        rstudio_lock_path=None,
        stata_port=17485,
        rstudio_session="default",
        extra_ports=(),
    ):
        """Explicitly and idempotently register Stata, RStudio, Word/Zotero, PowerPoint, and optional TCP ports."""
        adapters = _load_resource_adapters()
        if adapters is not None:
            specs = adapters.default_resource_Specs(
                broker_root=self.root,
                word_lock_path=word_lock_path,
                stata_lock_path=stata_lock_path,
                rstudio_lock_path=rstudio_lock_path,
                stata_port=stata_port,
                rstudio_session=rstudio_session,
            )
        else:
            default_word_lock = Path(word_lock_path).expanduser().resolve() if word_lock_path else (self.root / "word-automation.lock")
            s_locks = [str(Path(stata_lock_path).expanduser().resolve())] if stata_lock_path else []
            r_locks = [str(Path(rstudio_lock_path).expanduser().resolve())] if rstudio_lock_path else []
            specs = [
                {"name": f"stata-workbench:{int(stata_port)}", "external_locks": s_locks, "release_requirements": {}},
                {"name": f"rstudio-clauder:{rstudio_session}", "external_locks": r_locks, "release_requirements": {}},
                {"name": "word-zotero", "external_locks": [str(default_word_lock)],
                 "release_requirements": {"documents": 0, "windows": 0, "modal": False,
                                          "zotero_current_doc": False, "zotero_current_window": False, "pending": False}},
                {"name": "powerpoint", "external_locks": [], "release_requirements": {}},
            ]
        for port in extra_ports:
            specs.append({"name": f"tcp-port:{int(port)}", "external_locks": [], "release_requirements": {}})

        registered = []
        with self.transaction():
            self._ensure_orch_meta_schema_in_tx()
            for spec in specs:
                existing = self.db.execute("SELECT * FROM resources WHERE name=?", (spec["name"],)).fetchone()
                if existing is None:
                    paths = [str(Path(p).expanduser().resolve()) for p in spec.get("external_locks", ())]
                    reqs = spec.get("release_requirements", {})
                    self.db.execute(
                        "INSERT INTO resources(name,external_locks,release_requirements) VALUES(?,?,?)",
                        (spec["name"], json.dumps(paths), json.dumps(reqs)),
                    )
                    row = self.db.execute("SELECT * FROM resources WHERE name=?", (spec["name"],)).fetchone()
                    registered.append({**dict(row), "already_present": False})
                else:
                    registered.append({**dict(existing), "already_present": True})
        return registered

    def _queue_position_and_holder(self, resource, ticket_id, now_ts):
        waiting_rows = self.db.execute(
            "SELECT id FROM tickets WHERE resource=? AND status='WAITING' ORDER BY requested ASC, id ASC",
            (resource,),
        ).fetchall()
        position = 0
        for idx, wrow in enumerate(waiting_rows, start=1):
            if wrow["id"] == ticket_id:
                position = idx
                break
        active = self.db.execute(
            "SELECT * FROM tickets WHERE resource=? AND status='ACTIVE' LIMIT 1",
            (resource,),
        ).fetchone()
        if active is not None:
            active_meta = self.get_orch_meta(active["id"]) or {}
            granted_at = active_meta.get("granted_at")
            held_seconds = (
                round(max(0.0, now_ts - float(granted_at)), 3)
                if granted_at is not None
                else None
            )
            holder_task_id = active["task_id"]
            holder_pane_id = active_meta.get("pane_id") or ""
            holder = {
                "ticket_id": active["id"],
                "holder_task_id": holder_task_id,
                "holder_pane_id": holder_pane_id,
                "herdr_session": active_meta.get("herdr_session") or "",
                "agent_name": active_meta.get("agent_name") or "",
                "holder_pid": active_meta.get("holder_pid"),
                "held_seconds": held_seconds,
            }
        else:
            restricted = self._restricted_word_blocking() if resource == "word-zotero" else None
            if restricted is not None:
                holder_task_id = f"restricted:{restricted['id']}"
                holder_pane_id = ""
                held_seconds = None
                holder = {
                    "ticket_id": restricted["id"],
                    "holder_task_id": holder_task_id,
                    "holder_pane_id": "",
                    "herdr_session": "",
                    "agent_name": "",
                    "holder_pid": None,
                    "held_seconds": None,
                }
            else:
                holder_task_id = None
                holder_pane_id = None
                held_seconds = 0.0
                holder = None
        return position, holder_task_id, holder_pane_id, held_seconds, holder

    def acquire_or_enqueue(
        self,
        task_id,
        workspace_uuid="",
        surface_uuid="",
        resource="",
        *,
        herdr_session="",
        pane_id="",
        agent_name="",
        agent_kind="",
        holder_pid=None,
        ttl_seconds=900.0,
        now=None,
    ):
        """Grant ``ACTIVE`` immediately when free, or enqueue ``WAITING`` with queue position & 0 crash.

        Never registers resources implicitly; unconfigured resources raise ``RESOURCE_NOT_CONFIGURED``.
        """
        if not str(task_id or "").strip():
            raise ValueError("TASK_ID_REQUIRED")
        if not str(resource or "").strip():
            raise ValueError("RESOURCE_REQUIRED")
        ttl = float(ttl_seconds if ttl_seconds is not None else 900.0)
        if ttl <= 0:
            raise ValueError("INVALID_LEASE_TTL")
        ts = float(now if now is not None else time.time())
        ws_uuid = _coerce_uuid(workspace_uuid, f"ws:{herdr_session}:{task_id}")
        sf_uuid = _coerce_uuid(surface_uuid, f"sf:{herdr_session}:{pane_id or agent_name or task_id}")
        pid_val = int(holder_pid) if holder_pid is not None else None
        norm_kind = _normalize_agent_kind(agent_kind)

        with self.transaction():
            if not self.db.execute("SELECT 1 FROM resources WHERE name=?", (resource,)).fetchone():
                raise ValueError("RESOURCE_NOT_CONFIGURED")
            if self._has_table("resource_execution_bindings") and self.db.execute(
                "SELECT 1 FROM resource_execution_bindings e JOIN tickets t ON t.id=e.ticket_id WHERE t.resource=? AND t.task_id=?",
                (resource, task_id),
            ).fetchone():
                raise ResourceBusy("ENFORCED_TASK_CANNOT_DOWNGRADE")

            self._ensure_orch_meta_schema_in_tx()

            existing = self.db.execute(
                "SELECT * FROM tickets WHERE resource=? AND task_id=? AND workspace_uuid=? AND surface_uuid=? "
                "AND status IN ('WAITING','ACTIVE') LIMIT 1",
                (resource, task_id, ws_uuid, sf_uuid),
            ).fetchone()
            if existing is None and herdr_session and pane_id:
                existing = self.db.execute(
                    "SELECT t.* FROM tickets t JOIN ticket_orch_meta m ON m.ticket_id=t.id "
                    "WHERE t.resource=? AND t.task_id=? AND m.herdr_session=? AND m.pane_id=? "
                    "AND t.status IN ('WAITING','ACTIVE') LIMIT 1",
                    (resource, task_id, herdr_session, pane_id),
                ).fetchone()

            if existing is not None and existing["status"] == "ACTIVE":
                new_expires = max(float(existing["expires"] or 0.0), ts + ttl)
                self.db.execute(
                    "UPDATE tickets SET expires=? WHERE id=?",
                    (new_expires, existing["id"]),
                )
                self.db.execute(
                    """
                    INSERT INTO ticket_orch_meta(
                      ticket_id,herdr_session,pane_id,agent_name,agent_kind,holder_pid,granted_at,heartbeat_at,ttl_seconds
                    ) VALUES(?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(ticket_id) DO UPDATE SET
                      herdr_session=COALESCE(NULLIF(excluded.herdr_session,''), ticket_orch_meta.herdr_session),
                      pane_id=COALESCE(NULLIF(excluded.pane_id,''), ticket_orch_meta.pane_id),
                      agent_name=COALESCE(NULLIF(excluded.agent_name,''), ticket_orch_meta.agent_name),
                      agent_kind=COALESCE(NULLIF(excluded.agent_kind,''), ticket_orch_meta.agent_kind),
                      holder_pid=COALESCE(excluded.holder_pid, ticket_orch_meta.holder_pid),
                      heartbeat_at=excluded.heartbeat_at,
                      ttl_seconds=excluded.ttl_seconds
                    """,
                    (
                        existing["id"],
                        herdr_session or "",
                        pane_id or "",
                        agent_name or "",
                        norm_kind,
                        pid_val,
                        ts,
                        ts,
                        ttl,
                    ),
                )
                row = self._merged_ticket(existing["id"])
                held_sec = (
                    round(max(0.0, ts - float(row["granted_at"])), 3)
                    if row.get("granted_at") is not None
                    else None
                )
                return {
                    **row,
                    "granted": True,
                    "queued": False,
                    "position": 0,
                    "holder_task_id": row["task_id"],
                    "holder_pane_id": row["pane_id"] or "",
                    "held_seconds": held_sec,
                    "holder": None,
                }

            ticket_id = existing["id"] if existing is not None else str(uuid.uuid4())
            if existing is None:
                self.db.execute(
                    "INSERT INTO tickets(id,task_id,workspace_uuid,surface_uuid,resource,status,requested) "
                    "VALUES(?,?,?,?,?,'WAITING',?)",
                    (ticket_id, task_id, ws_uuid, sf_uuid, resource, ts),
                )
            self.db.execute(
                """
                INSERT INTO ticket_orch_meta(
                  ticket_id,herdr_session,pane_id,agent_name,agent_kind,holder_pid,ttl_seconds
                ) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(ticket_id) DO UPDATE SET
                  herdr_session=COALESCE(NULLIF(excluded.herdr_session,''), ticket_orch_meta.herdr_session),
                  pane_id=COALESCE(NULLIF(excluded.pane_id,''), ticket_orch_meta.pane_id),
                  agent_name=COALESCE(NULLIF(excluded.agent_name,''), ticket_orch_meta.agent_name),
                  agent_kind=COALESCE(NULLIF(excluded.agent_kind,''), ticket_orch_meta.agent_kind),
                  holder_pid=COALESCE(excluded.holder_pid, ticket_orch_meta.holder_pid),
                  ttl_seconds=excluded.ttl_seconds
                """,
                (
                    ticket_id,
                    herdr_session or "",
                    pane_id or "",
                    agent_name or "",
                    norm_kind,
                    pid_val,
                    ttl,
                ),
            )

            active = self.db.execute(
                "SELECT * FROM tickets WHERE resource=? AND status='ACTIVE' LIMIT 1",
                (resource,),
            ).fetchone()
            restricted = self._restricted_word_blocking() if resource == "word-zotero" else None
            first_waiting = self.db.execute(
                "SELECT id FROM tickets WHERE resource=? AND status='WAITING' ORDER BY requested ASC, id ASC LIMIT 1",
                (resource,),
            ).fetchone()

            can_try_grant = (
                active is None
                and restricted is None
                and first_waiting is not None
                and first_waiting["id"] == ticket_id
            )
            if can_try_grant:
                try:
                    with os_lock(self.lock_path(resource)):
                        self._external_free(resource)
                        token = str(uuid.uuid4())
                        self.db.execute(
                            "UPDATE tickets SET status='ACTIVE', token=?, expires=? WHERE id=?",
                            (token, ts + ttl, ticket_id),
                        )
                        self.db.execute(
                            "UPDATE ticket_orch_meta SET granted_at=?, heartbeat_at=? WHERE ticket_id=?",
                            (ts, ts, ticket_id),
                        )
                    granted_row = self._merged_ticket(ticket_id)
                    return {
                        **granted_row,
                        "granted": True,
                        "queued": False,
                        "position": 0,
                        "holder_task_id": granted_row["task_id"],
                        "holder_pane_id": granted_row["pane_id"] or "",
                        "held_seconds": 0.0,
                        "holder": None,
                    }
                except ResourceBusy:
                    # External OS lock is actively held; remain cleanly queued as WAITING with 0 crash.
                    pass

            position, holder_task_id, holder_pane_id, held_seconds, holder = self._queue_position_and_holder(
                resource, ticket_id, ts
            )
            queued_row = self._merged_ticket(ticket_id)
            return {
                **queued_row,
                "granted": False,
                "queued": True,
                "position": position,
                "holder_task_id": holder_task_id,
                "holder_pane_id": holder_pane_id,
                "held_seconds": held_seconds,
                "holder": holder,
            }

    def heartbeat(self, ticket_id, token=None, now=None):
        """Refresh ``heartbeat_at`` and non-decreasingly extend ``expires`` (``token`` is mandatory)."""
        if self._bound(ticket_id):
            raise ResourceBusy("ENFORCED_API_REQUIRED")
        if not token or not str(token).strip():
            raise ResourceBusy("LEASE_OWNER_MISMATCH")
        ts = float(now if now is not None else time.time())
        with self.transaction():
            row = self.get(ticket_id)
            if row["status"] != "ACTIVE":
                raise ResourceBusy("HEARTBEAT_REQUIRES_ACTIVE_TICKET")
            if row["token"] != token:
                raise ResourceBusy("LEASE_OWNER_MISMATCH")
            self._ensure_orch_meta_schema_in_tx()
            meta = self.get_orch_meta(ticket_id)
            ttl = float(meta["ttl_seconds"] if (meta and meta.get("ttl_seconds") is not None) else 900.0)
            prev_exp = float(row["expires"]) if row.get("expires") is not None else 0.0
            new_expires = max(prev_exp, ts + ttl) if row.get("expires") is not None else None
            self.db.execute(
                "UPDATE tickets SET expires=? WHERE id=?",
                (new_expires, ticket_id),
            )
            self.db.execute(
                """
                INSERT INTO ticket_orch_meta(ticket_id, heartbeat_at, ttl_seconds)
                VALUES(?, ?, ?)
                ON CONFLICT(ticket_id) DO UPDATE SET heartbeat_at=excluded.heartbeat_at
                """,
                (ticket_id, ts, ttl),
            )
            return self._merged_ticket(ticket_id)

    def claim_wakeup(self, ticket_id, *, task_id, workspace_uuid, surface_uuid, now=None):
        """Verify exact 3-tuple ticket ownership and return the promoted ``ACTIVE`` lease token."""
        if self._bound(ticket_id):
            raise ResourceBusy("ENFORCED_API_REQUIRED")
        ts = float(now if now is not None else time.time())
        with self.transaction():
            row = self.get(ticket_id)
            if any(
                not v or row[k] != v
                for k, v in (
                    ("task_id", task_id),
                    ("workspace_uuid", workspace_uuid),
                    ("surface_uuid", surface_uuid),
                )
            ):
                raise ResourceBusy("WAKEUP_OWNER_MISMATCH")
            if row["status"] != "ACTIVE" or not row.get("token"):
                raise ResourceBusy(f"TICKET_NOT_ACTIVE:{row['status']}")
            if self._has_table("ticket_orch_meta"):
                self.db.execute(
                    "UPDATE ticket_orch_meta SET heartbeat_at=? WHERE ticket_id=?",
                    (ts, ticket_id),
                )
            merged = self._merged_ticket(ticket_id)

        receipt_path = self.root / "wakeups" / f"{ticket_id}.json"
        if receipt_path.is_file():
            try:
                doc = json.loads(receipt_path.read_text(encoding="utf-8"))
                if isinstance(doc, dict):
                    doc["claimed_at"] = ts
                    _write_wakeup_receipt_0600(self.root, doc)
            except (OSError, json.JSONDecodeError):
                pass
        return {**merged, "claimed": True, "receipt_path": str(receipt_path) if receipt_path.is_file() else None}

    def cancel_ticket(
        self,
        ticket_id,
        reason="CANCELLED_BY_OPERATOR",
        *,
        task_id=None,
        workspace_uuid=None,
        surface_uuid=None,
        force=False,
        disposition_path=None,
        input_fn=None,
        now=None,
    ):
        """Cancel a ``WAITING`` ticket — requires exact 3-tuple owner match or human-confirmed ``--force``."""
        if self._bound(ticket_id) and not force:
            raise ResourceBusy("ENFORCED_API_REQUIRED")
        ts = float(now if now is not None else time.time())
        row_snapshot = self.get(ticket_id)
        if row_snapshot["status"] != "WAITING":
            raise ResourceBusy(f"CANCEL_REQUIRES_WAITING_TICKET:{row_snapshot['status']}")

        force_auth = None
        if force:
            force_auth = _verify_human_force_authorization(
                row_snapshot, disposition_path=disposition_path, input_fn=input_fn
            )
        else:
            if any(
                not v or row_snapshot[k] != v
                for k, v in (
                    ("task_id", task_id),
                    ("workspace_uuid", workspace_uuid),
                    ("surface_uuid", surface_uuid),
                )
            ):
                raise ResourceBusy("WAITING_TICKET_OWNER_REQUIRED")

        with self.transaction():
            self._ensure_orch_meta_schema_in_tx()
            row = self.get(ticket_id)
            if row["status"] != "WAITING":
                raise ResourceBusy(f"CANCEL_REQUIRES_WAITING_TICKET:{row['status']}")
            proof = {
                "status": "CANCELLED",
                "reason": str(reason or "CANCELLED_BY_OPERATOR"),
                "cancelled_at": ts,
                "forced": bool(force),
                **({"force_auth": force_auth} if force_auth else {}),
            }
            self.db.execute(
                "UPDATE tickets SET status='CANCELLED', release_proof=? WHERE id=?",
                (json.dumps(proof, ensure_ascii=False), ticket_id),
            )
            self.db.execute(
                """
                INSERT INTO ticket_orch_meta(ticket_id, reclaimed_reason, released_at)
                VALUES(?, ?, ?)
                ON CONFLICT(ticket_id) DO UPDATE SET
                  reclaimed_reason=excluded.reclaimed_reason,
                  released_at=excluded.released_at
                """,
                (ticket_id, proof["reason"], ts),
            )
            return self._merged_ticket(ticket_id)

    def promote_next_waiting(
        self,
        resource,
        *,
        now=None,
        wake_fn=None,
        herdr_bin=DEFAULT_HERDR_BIN,
        roster_bin=DEFAULT_ROSTER_BIN,
        runner=subprocess.run,
    ):
        """Atomically promote the oldest orchestrator ``WAITING`` ticket and wake its owner.

        Leaves legacy ``v0.5.2`` ``WAITING`` rows untouched as ``WAITING`` when ``wake_fn``
        is ``None`` so their original caller's ``grant(ticket)`` succeeds without ``RESOURCE_LEASE_BUSY``.
        """
        ts = float(now if now is not None else time.time())
        cancelled_orphans = []

        while True:
            with self.transaction():
                active = self.db.execute(
                    "SELECT id FROM tickets WHERE resource=? AND status='ACTIVE' LIMIT 1",
                    (resource,),
                ).fetchone()
                if active is not None:
                    return None
                if resource == "word-zotero" and self._restricted_word_blocking() is not None:
                    return None

                candidate = self.db.execute(
                    "SELECT * FROM tickets WHERE resource=? AND status='WAITING' ORDER BY requested ASC, id ASC LIMIT 1",
                    (resource,),
                ).fetchone()
                if candidate is None:
                    return None
                cand = dict(candidate)
                if self._bound(cand["id"]):
                    return None

                meta = self.get_orch_meta(cand["id"])
                if meta is None and wake_fn is None:
                    # Legacy v0.5.2 waiter: leave WAITING at head so v0.5.2 grant() works cleanly.
                    return None

                target_dead_reason = None
                if meta is not None and meta.get("holder_pid") is not None and not pid_alive(meta["holder_pid"]):
                    target_dead_reason = f"WAITING_HOLDER_PID_DEAD:{meta['holder_pid']}"

                if target_dead_reason is not None:
                    self._ensure_orch_meta_schema_in_tx()
                    proof = {
                        "status": "CANCELLED",
                        "reason": target_dead_reason,
                        "cancelled_at": ts,
                    }
                    self.db.execute(
                        "UPDATE tickets SET status='CANCELLED', release_proof=? WHERE id=?",
                        (json.dumps(proof, ensure_ascii=False), cand["id"]),
                    )
                    self.db.execute(
                        "UPDATE ticket_orch_meta SET reclaimed_reason=?, released_at=? WHERE ticket_id=?",
                        (target_dead_reason, ts, cand["id"]),
                    )
                    cancelled_orphans.append(cand["id"])
                    continue

            if meta is not None and meta.get("herdr_session") and meta.get("pane_id") and wake_fn is None:
                pane_obs = _probe_herdr_pane_state(
                    herdr_bin,
                    meta["herdr_session"],
                    meta["pane_id"],
                    agent_name=meta.get("agent_name") or "",
                    runner=runner,
                )
                if pane_obs["pane_state"] == "missing" and pane_obs["reason"] == "PANE_NOT_FOUND_IN_SESSION":
                    with self.transaction():
                        self._ensure_orch_meta_schema_in_tx()
                        recheck = self.db.execute("SELECT status FROM tickets WHERE id=?", (cand["id"],)).fetchone()
                        if recheck and recheck["status"] == "WAITING":
                            reason_str = f"WAITING_PANE_MISSING:{meta['herdr_session']}:{meta['pane_id']}"
                            proof = {"status": "CANCELLED", "reason": reason_str, "cancelled_at": ts}
                            self.db.execute(
                                "UPDATE tickets SET status='CANCELLED', release_proof=? WHERE id=?",
                                (json.dumps(proof, ensure_ascii=False), cand["id"]),
                            )
                            self.db.execute(
                                "UPDATE ticket_orch_meta SET reclaimed_reason=?, released_at=? WHERE ticket_id=?",
                                (reason_str, ts, cand["id"]),
                            )
                            cancelled_orphans.append(cand["id"])
                            continue

            promoted = None
            with self.transaction():
                active = self.db.execute(
                    "SELECT id FROM tickets WHERE resource=? AND status='ACTIVE' LIMIT 1",
                    (resource,),
                ).fetchone()
                if active is not None:
                    return None
                if resource == "word-zotero" and self._restricted_word_blocking() is not None:
                    return None
                head = self.db.execute(
                    "SELECT * FROM tickets WHERE resource=? AND status='WAITING' ORDER BY requested ASC, id ASC LIMIT 1",
                    (resource,),
                ).fetchone()
                if head is None:
                    return None
                if head["id"] != cand["id"]:
                    continue
                head_meta = self.get_orch_meta(head["id"])
                try:
                    with os_lock(self.lock_path(resource)):
                        self._external_free(resource)
                        ttl = float(
                            head_meta["ttl_seconds"]
                            if (head_meta and head_meta.get("ttl_seconds") is not None)
                            else 900.0
                        )
                        token = str(uuid.uuid4())
                        self._ensure_orch_meta_schema_in_tx()
                        self.db.execute(
                            "UPDATE tickets SET status='ACTIVE', token=?, expires=? WHERE id=?",
                            (token, ts + ttl, head["id"]),
                        )
                        self.db.execute(
                            """
                            INSERT INTO ticket_orch_meta(ticket_id, granted_at, heartbeat_at, ttl_seconds)
                            VALUES(?, ?, ?, ?)
                            ON CONFLICT(ticket_id) DO UPDATE SET
                              granted_at=excluded.granted_at,
                              heartbeat_at=excluded.heartbeat_at
                            """,
                            (head["id"], ts, ts, ttl),
                        )
                        promoted = self._merged_ticket(head["id"])
                except ResourceBusy:
                    return None

            if promoted is not None:
                if wake_fn is not None:
                    raw_wake = wake_fn(dict(promoted))
                    if isinstance(raw_wake, dict):
                        wake_info = raw_wake
                    else:
                        wake_info = {"woken": bool(raw_wake), "deferred": False, "result": raw_wake}
                else:
                    wake_info = _default_herdr_wake(
                        promoted,
                        herdr_bin=herdr_bin,
                        roster_bin=roster_bin,
                        broker_root=self.root,
                        runner=runner,
                    )
                return {**promoted, "wakeup": wake_info, "cancelled_orphans": cancelled_orphans}

    def release_and_wake(
        self,
        ticket_id,
        *,
        token=None,
        release_proof="{}",
        reconcile=False,
        now=None,
        wake_fn=None,
        herdr_bin=DEFAULT_HERDR_BIN,
        roster_bin=DEFAULT_ROSTER_BIN,
        runner=subprocess.run,
    ):
        """Release an ``ACTIVE`` lease via ``v0.5.2`` ``_release`` (mandatory ``token``) and promote next waiter."""
        if self._bound(ticket_id):
            raise ResourceBusy("ENFORCED_API_REQUIRED")
        if not token or not str(token).strip():
            raise ResourceBusy("LEASE_OWNER_MISMATCH")
        ts = float(now if now is not None else time.time())
        if isinstance(release_proof, str):
            parsed_proof = json.loads(release_proof) if release_proof.strip() else {}
        elif isinstance(release_proof, dict):
            parsed_proof = dict(release_proof)
        else:
            raise ValueError("INVALID_RELEASE_PROOF")
        if not isinstance(parsed_proof, dict):
            raise ValueError("INVALID_RELEASE_PROOF")

        row = self.get(ticket_id)
        res_row = self.db.execute(
            "SELECT release_requirements FROM resources WHERE name=?", (row["resource"],)
        ).fetchone()
        requirements = json.loads(res_row[0]) if res_row and res_row[0] else {}
        owned = self._word_owned_lookup(ticket_id)

        # Only fill minimal drain proof when caller passed {} AND resource has no special native/NLM/owned predicates.
        if (
            not parsed_proof
            and not requirements
            and not row["resource"].startswith("nlm-account:")
            and not owned
        ):
            parsed_proof = {"pending": False, "own_processes_empty": True}
        elif "pending" not in parsed_proof and "own_processes_empty" not in parsed_proof and not requirements and not row["resource"].startswith("nlm-account:") and not owned:
            parsed_proof = {"pending": False, "own_processes_empty": True, **parsed_proof}

        released_base = self._release(ticket_id, token, parsed_proof, reconcile=reconcile)
        if self._has_table("ticket_orch_meta") and self.get_orch_meta(ticket_id) is not None:
            with self.transaction():
                self.db.execute(
                    "UPDATE ticket_orch_meta SET released_at=? WHERE ticket_id=?",
                    (ts, ticket_id),
                )
        released_row = {**self._merged_ticket(ticket_id), "release_proof": released_base["release_proof"]}

        promoted = self.promote_next_waiting(
            released_row["resource"],
            now=ts,
            wake_fn=wake_fn,
            herdr_bin=herdr_bin,
            roster_bin=roster_bin,
            runner=runner,
        )
        return {"released": released_row, "promoted": promoted}

    def reclaim_stale_tickets(
        self,
        *,
        now=None,
        herdr_bin=DEFAULT_HERDR_BIN,
        roster_bin=DEFAULT_ROSTER_BIN,
        adapter_registry=None,
        force_ticket_id=None,
        disposition_path=None,
        input_fn=None,
        promote_next=True,
        wake_fn=None,
        runner=subprocess.run,
    ):
        """Inspect ``ACTIVE`` tickets, reclaim verified dead/expired leases safely, and wake queued waiters."""
        ts = float(now if now is not None else time.time())
        registry = self._adapter_registry(adapter_registry)
        active_rows = [
            dict(r)
            for r in self.db.execute("SELECT * FROM tickets WHERE status='ACTIVE' ORDER BY requested ASC").fetchall()
        ]
        reclaimed = []
        promoted = []
        skipped = []
        cancelled_orphans = self._cancel_orphan_orch_waiting(ts) if force_ticket_id is None else []

        for row in active_rows:
            tid = row["id"]
            resource = row["resource"]
            forced = force_ticket_id is not None and tid == force_ticket_id
            force_auth = None

            if forced:
                protected = self._force_protected_reason(tid, resource)
                if protected:
                    raise ResourceBusy(protected)
                force_auth = _verify_human_force_authorization(
                    row, disposition_path=disposition_path, input_fn=input_fn
                )
                reclaim_reason = "FORCED_TICKET_RECLAIM"
                probe_report = None
            else:
                if self._bound(tid):
                    skipped.append({"ticket_id": tid, "resource": resource, "reason": "ENFORCED_TICKET_SKIPPED"})
                    continue
                if resource.startswith("nlm-account:"):
                    skipped.append({"ticket_id": tid, "resource": resource, "reason": "NLM_ACCOUNT_REQUIRES_RECONCILIATION"})
                    continue
                if self._word_owned_lookup(tid) is not None:
                    skipped.append({"ticket_id": tid, "resource": resource, "reason": "WORD_OWNED_TRANSACTION_REQUIRES_RECONCILIATION"})
                    continue
                if group_alive(row.get("pgid")):
                    skipped.append({"ticket_id": tid, "resource": resource, "reason": "PROCESS_GROUP_STILL_ALIVE"})
                    continue

                meta = self.get_orch_meta(tid)
                has_orch_liveness = bool(
                    meta is not None
                    and (
                        meta.get("heartbeat_at") is not None
                        or meta.get("holder_pid") is not None
                        or meta.get("granted_at") is not None
                    )
                )
                dead_holder_pid = (
                    meta is not None
                    and meta.get("holder_pid") is not None
                    and not pid_alive(meta["holder_pid"])
                )

                reclaim_reason = None
                probe_report = None

                if dead_holder_pid:
                    ext_free, ext_reason = self._external_free_nonblocking(resource)
                    if not ext_free:
                        skipped.append({"ticket_id": tid, "resource": resource, "reason": ext_reason})
                        continue
                    if registry is not None:
                        probe_report = registry.probe(resource)
                        probe_reason = str(probe_report.get("reason") or "")
                        if not probe_report.get("safe_to_reclaim", False) and not probe_reason.startswith("SANDBOX_TCP_BLOCKED"):
                            skipped.append({
                                "ticket_id": tid,
                                "resource": resource,
                                "reason": f"RUNTIME_ADAPTER_BUSY:{probe_reason}",
                                "probe": probe_report,
                            })
                            continue
                    reclaim_reason = f"DEAD_HOLDER_PID:{meta['holder_pid']}"
                else:
                    # R1-B1: Unexpired leases (both v0.5.2 legacy and orchestrator) are strictly alive!
                    if row.get("expires") is None or float(row["expires"]) > ts:
                        skipped.append({"ticket_id": tid, "resource": resource, "reason": "UNEXPIRED_LEASE"})
                        continue
                    if meta is not None and meta.get("holder_pid") is not None and pid_alive(meta["holder_pid"]):
                        skipped.append({"ticket_id": tid, "resource": resource, "reason": "HOLDER_PID_ALIVE"})
                        continue

                    if has_orch_liveness:
                        ttl = float(meta["ttl_seconds"] if meta.get("ttl_seconds") is not None else 900.0)
                        anchor = max(
                            float(x)
                            for x in (meta.get("heartbeat_at"), meta.get("granted_at"), row["requested"])
                            if x is not None
                        )
                        elapsed = ts - anchor
                        if elapsed <= ttl:
                            skipped.append({"ticket_id": tid, "resource": resource, "reason": "WITHIN_TTL"})
                            continue
                        if meta.get("herdr_session") and meta.get("pane_id"):
                            pane_obs = _probe_herdr_pane_state(
                                herdr_bin,
                                meta["herdr_session"],
                                meta["pane_id"],
                                agent_name=meta.get("agent_name") or "",
                                runner=runner,
                            )
                            if pane_obs["pane_state"] == "working":
                                skipped.append({"ticket_id": tid, "resource": resource, "reason": "HERDR_PANE_STILL_WORKING"})
                                continue
                    else:
                        elapsed = ts - float(row["expires"])

                    ext_free, ext_reason = self._external_free_nonblocking(resource)
                    if not ext_free:
                        skipped.append({"ticket_id": tid, "resource": resource, "reason": ext_reason})
                        continue

                    if registry is not None:
                        probe_report = registry.probe(resource)
                        if not probe_report.get("safe_to_reclaim", False):
                            skipped.append({
                                "ticket_id": tid,
                                "resource": resource,
                                "reason": f"RUNTIME_ADAPTER_BUSY:{probe_report.get('reason')}",
                                "probe": probe_report,
                            })
                            continue

                    reclaim_reason = (
                        f"HEARTBEAT_TTL_EXPIRED:{round(elapsed, 1)}s"
                        if has_orch_liveness
                        else f"LEGACY_EXPIRED_LEASE:{round(elapsed, 1)}s"
                    )

            if reclaim_reason is None:
                continue

            did_reclaim = False
            with self.transaction():
                self._ensure_orch_meta_schema_in_tx()
                current = self.db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
                if current is not None and current["status"] == "ACTIVE":
                    proof = {
                        "status": "RECLAIMED_STALE",
                        "reason": reclaim_reason,
                        "reclaimed_at": ts,
                        "forced": forced,
                        "probe": probe_report,
                        **({"force_auth": force_auth} if force_auth else {}),
                    }
                    self.db.execute(
                        "UPDATE tickets SET status='RECLAIMED_STALE', release_proof=? WHERE id=?",
                        (json.dumps(proof, ensure_ascii=False), tid),
                    )
                    self.db.execute(
                        """
                        INSERT INTO ticket_orch_meta(ticket_id, reclaimed_reason, released_at)
                        VALUES(?, ?, ?)
                        ON CONFLICT(ticket_id) DO UPDATE SET
                          reclaimed_reason=excluded.reclaimed_reason,
                          released_at=excluded.released_at
                        """,
                        (tid, reclaim_reason, ts),
                    )
                    reclaimed.append(self._merged_ticket(tid))
                    did_reclaim = True

            if did_reclaim and promote_next:
                next_active = self.promote_next_waiting(
                    resource,
                    now=ts,
                    wake_fn=wake_fn,
                    herdr_bin=herdr_bin,
                    roster_bin=roster_bin,
                    runner=runner,
                )
                if next_active is not None:
                    promoted.append(next_active)

        return {
            "checked_at": ts,
            "reclaimed": reclaimed,
            "promoted": promoted,
            "skipped": skipped,
            "cancelled_orphans": cancelled_orphans,
        }

    def _cancel_orphan_orch_waiting(self, ts):
        """Cancel ``WAITING`` tickets that mac-orch queued for a holder process that no longer exists.

        Only rows with a ``ticket_orch_meta.holder_pid`` qualify; v0.5.2 queue rows have no sidecar row
        and are never touched here.
        """
        if not self._has_table("ticket_orch_meta"):
            return []
        rows = self.db.execute(
            """
            SELECT t.id, m.holder_pid FROM tickets t JOIN ticket_orch_meta m ON m.ticket_id = t.id
            WHERE t.status='WAITING' AND m.holder_pid IS NOT NULL ORDER BY t.requested ASC
            """
        ).fetchall()
        cancelled = []
        for tid, holder_pid in rows:
            if self._bound(tid) or pid_alive(holder_pid):
                continue
            reason = f"ORPHAN_ORCH_WAITING_DEAD_HOLDER:{holder_pid}"
            with self.transaction():
                self._ensure_orch_meta_schema_in_tx()
                current = self.db.execute("SELECT status FROM tickets WHERE id=?", (tid,)).fetchone()
                if current is None or current["status"] != "WAITING":
                    continue
                proof = {"status": "CANCELLED", "reason": reason, "cancelled_at": ts, "forced": False}
                self.db.execute(
                    "UPDATE tickets SET status='CANCELLED', release_proof=? WHERE id=?",
                    (json.dumps(proof, ensure_ascii=False), tid),
                )
                self.db.execute(
                    "UPDATE ticket_orch_meta SET reclaimed_reason=?, released_at=? WHERE ticket_id=?",
                    (reason, ts, tid),
                )
            cancelled.append(self._merged_ticket(tid))
        return cancelled

    def inspect_locks(self, *, now=None, adapter_registry=None):
        """Return detailed per-resource lock diagnostics (strictly zero-DDL / zero-write)."""
        ts = float(now if now is not None else time.time())
        has_resources = self._has_table("resources")
        has_tickets = self._has_table("tickets")
        has_meta = self._has_table("ticket_orch_meta")
        if not has_resources and not has_tickets:
            return []

        registry = self._adapter_registry(adapter_registry)
        resource_rows = (
            [dict(r) for r in self.db.execute("SELECT * FROM resources ORDER BY name ASC").fetchall()]
            if has_resources
            else []
        )
        seen_names = {r["name"] for r in resource_rows}
        if has_tickets:
            for orphan in self.db.execute(
                "SELECT DISTINCT resource FROM tickets WHERE status IN ('ACTIVE','WAITING') ORDER BY resource ASC"
            ).fetchall():
                if orphan["resource"] not in seen_names:
                    resource_rows.append({"name": orphan["resource"], "external_locks": "[]", "release_requirements": "{}"})

        def _meta_for(tid: str) -> dict | None:
            if not has_meta:
                return None
            mrow = self.db.execute("SELECT * FROM ticket_orch_meta WHERE ticket_id=?", (tid,)).fetchone()
            return dict(mrow) if mrow is not None else None

        summaries = []
        for res in resource_rows:
            rname = res["name"]
            ext_free, ext_reason = (
                self._external_free_nonblocking(rname) if rname in seen_names else (True, "ORPHAN_RESOURCE_NO_LOCK")
            )
            active_row = (
                self.db.execute(
                    "SELECT * FROM tickets WHERE resource=? AND status='ACTIVE' LIMIT 1",
                    (rname,),
                ).fetchone()
                if has_tickets
                else None
            )
            waiting_rows = (
                [
                    dict(w)
                    for w in self.db.execute(
                        "SELECT * FROM tickets WHERE resource=? AND status='WAITING' ORDER BY requested ASC, id ASC",
                        (rname,),
                    ).fetchall()
                ]
                if has_tickets
                else []
            )
            active_summary = None
            stale_flag = False
            stale_class = None

            if active_row is not None:
                ar = dict(active_row)
                ameta = _meta_for(ar["id"])
                is_legacy = not bool(
                    ameta is not None
                    and (
                        ameta.get("heartbeat_at") is not None
                        or ameta.get("holder_pid") is not None
                        or ameta.get("granted_at") is not None
                    )
                )
                ttl_raw = ameta.get("ttl_seconds") if ameta else None
                ttl = float(ttl_raw if ttl_raw is not None else 900.0)
                granted_at = ameta.get("granted_at") if ameta else None
                hb_raw = ameta.get("heartbeat_at") if ameta else None
                # Legacy ACTIVE tickets without granted_at report held_seconds=None ("unknown"), never ts - requested.
                held_sec = (
                    round(max(0.0, ts - float(granted_at)), 3)
                    if granted_at is not None
                    else None
                )
                anchor = max(
                    float(x)
                    for x in (hb_raw, granted_at, ar["requested"])
                    if x is not None
                )
                idle_sec = round(max(0.0, ts - anchor), 3)

                auto_reclaim_excluded = (
                    self._bound(ar["id"])
                    or rname.startswith("nlm-account:")
                    or (self._word_owned_lookup(ar["id"]) is not None)
                )
                if not auto_reclaim_excluded and not group_alive(ar.get("pgid")):
                    if ameta is not None and ameta.get("holder_pid") is not None and not pid_alive(ameta["holder_pid"]):
                        if ext_free:
                            probe_ok = True
                            if registry is not None:
                                pr = registry.probe(rname)
                                probe_ok = bool(pr.get("safe_to_reclaim", False)) or str(pr.get("reason") or "").startswith("SANDBOX_TCP_BLOCKED")
                            if probe_ok:
                                stale_flag = True
                                stale_class = "DEAD_PID_CANDIDATE"
                    elif ar.get("expires") is not None and float(ar["expires"]) <= ts and ext_free:
                        if is_legacy or idle_sec > ttl:
                            probe_ok = True
                            if registry is not None:
                                probe_ok = bool(registry.probe(rname).get("safe_to_reclaim", False))
                            if probe_ok:
                                stale_flag = True
                                stale_class = "LEGACY_STALE_CANDIDATE" if is_legacy else "TTL_STALE_CANDIDATE"

                active_summary = {
                    "id": ar["id"],
                    "ticket_id": ar["id"],
                    "task_id": ar["task_id"],
                    "workspace_uuid": ar["workspace_uuid"],
                    "surface_uuid": ar["surface_uuid"],
                    "herdr_session": (ameta or {}).get("herdr_session") or "",
                    "pane_id": (ameta or {}).get("pane_id") or "",
                    "agent_name": (ameta or {}).get("agent_name") or "",
                    "agent_kind": (ameta or {}).get("agent_kind") or "",
                    "holder_pid": (ameta or {}).get("holder_pid"),
                    "pgid": ar.get("pgid"),
                    "requested": ar["requested"],
                    "granted_at": granted_at,
                    "heartbeat_at": hb_raw,
                    "expires": ar.get("expires"),
                    "ttl_seconds": ttl,
                    "held_seconds": held_sec,
                    "idle_seconds": idle_sec,
                    "is_legacy_ticket": is_legacy,
                    "stale_candidate": stale_flag,
                    "stale_classification": stale_class,
                }

            waiting_summaries = []
            for idx, wr in enumerate(waiting_rows, start=1):
                wmeta = _meta_for(wr["id"])
                waited_sec = round(max(0.0, ts - float(wr["requested"])), 3)
                # R2-B1: NEVER mark legacy WAITING tickets stale due to waited_seconds > ttl.
                w_stale = bool(
                    wmeta is not None
                    and wmeta.get("holder_pid") is not None
                    and not pid_alive(wmeta["holder_pid"])
                )
                waiting_summaries.append({
                    "position": idx,
                    "id": wr["id"],
                    "ticket_id": wr["id"],
                    "task_id": wr["task_id"],
                    "workspace_uuid": wr["workspace_uuid"],
                    "surface_uuid": wr["surface_uuid"],
                    "herdr_session": (wmeta or {}).get("herdr_session") or "",
                    "pane_id": (wmeta or {}).get("pane_id") or "",
                    "agent_name": (wmeta or {}).get("agent_name") or "",
                    "agent_kind": (wmeta or {}).get("agent_kind") or "",
                    "holder_pid": (wmeta or {}).get("holder_pid"),
                    "requested": wr["requested"],
                    "waited_seconds": waited_sec,
                    "stale_candidate": w_stale,
                })

            summaries.append({
                "resource": rname,
                "external_locks": json.loads(res.get("external_locks") or "[]"),
                "external_locks_free": ext_free,
                "external_lock_status": ext_reason,
                "active": active_summary,
                "waiting_count": len(waiting_summaries),
                "waiting": waiting_summaries,
                "stale_candidate": stale_flag,
                "stale_classification": stale_class,
            })
        return summaries

    def list_locks_snapshot(self, now=None, *, adapter_registry=None):
        """Return structured snapshot of all resources, active holders, and queue depths for ``mac-orch``."""
        ts = float(now if now is not None else time.time())
        items = self.inspect_locks(now=ts, adapter_registry=adapter_registry)
        by_name = {item["resource"]: item for item in items}
        active_count = sum(1 for item in items if item["active"] is not None)
        waiting_count = sum(item["waiting_count"] for item in items)
        stale_count = sum(1 for item in items if item["stale_candidate"])
        return {
            "timestamp": ts,
            "root": str(self.root),
            "active_count": active_count,
            "waiting_count": waiting_count,
            "stale_candidate_count": stale_count,
            "resources": by_name,
            "resource_list": items,
        }

    def unlock(
        self,
        ticket_or_resource,
        reason="MANUAL_UNLOCK",
        *,
        token=None,
        task_id=None,
        workspace_uuid=None,
        surface_uuid=None,
        promote_next=True,
        force=False,
        disposition_path=None,
        input_fn=None,
        now=None,
        wake_fn=None,
        adapter_registry=None,
        herdr_bin=DEFAULT_HERDR_BIN,
        roster_bin=DEFAULT_ROSTER_BIN,
        runner=subprocess.run,
    ):
        """Safely transition an ``ACTIVE`` ticket to ``RECLAIMED_STALE`` (or owner-cancel ``WAITING``)."""
        ts = float(now if now is not None else time.time())
        target_str = str(ticket_or_resource or "").strip()
        if not target_str:
            raise ValueError("TICKET_OR_RESOURCE_REQUIRED")

        row = self.db.execute("SELECT * FROM tickets WHERE id=?", (target_str,)).fetchone()
        if row is None:
            row = self.db.execute(
                "SELECT * FROM tickets WHERE resource=? AND status='ACTIVE' LIMIT 1",
                (target_str,),
            ).fetchone()
        if row is None:
            resource_exists = self.db.execute("SELECT 1 FROM resources WHERE name=?", (target_str,)).fetchone() is not None
            promoted = (
                self.promote_next_waiting(
                    target_str, now=ts, wake_fn=wake_fn, herdr_bin=herdr_bin, roster_bin=roster_bin, runner=runner
                )
                if (promote_next and resource_exists)
                else None
            )
            return {"unlocked": None, "promoted": promoted, "reason": "NO_ACTIVE_TICKET"}

        ticket_dict = dict(row)
        tid = ticket_dict["id"]

        if ticket_dict["status"] == "WAITING":
            cancelled = self.cancel_ticket(
                tid,
                reason=reason,
                task_id=task_id,
                workspace_uuid=workspace_uuid,
                surface_uuid=surface_uuid,
                force=force,
                disposition_path=disposition_path,
                input_fn=input_fn,
                now=ts,
            )
            return {"unlocked": cancelled, "promoted": None, "reason": str(reason)}

        if ticket_dict["status"] != "ACTIVE":
            return {"unlocked": self._merged_ticket(tid), "promoted": None, "reason": f"ALREADY_{ticket_dict['status']}"}

        resource = ticket_dict["resource"]
        probe_report = None
        force_auth = None

        if force:
            protected = self._force_protected_reason(tid, resource)
            if protected:
                raise ResourceBusy(protected)
            force_auth = _verify_human_force_authorization(
                ticket_dict, disposition_path=disposition_path, input_fn=input_fn
            )
        else:
            if self._bound(tid):
                raise ResourceBusy("ENFORCED_TICKET_REQUIRES_FORCE")
            if resource.startswith("nlm-account:"):
                raise ResourceBusy("NLM_ACCOUNT_REQUIRES_TERMINAL_RELEASE")
            if self._word_owned_lookup(tid) is not None:
                raise ResourceBusy("WORD_OWNED_TRANSACTION_REQUIRES_ORIGINAL_RELEASE")
            if group_alive(ticket_dict.get("pgid")):
                raise ResourceBusy("DRAIN_REQUIRED")

            supplied_token = str(token).strip() if token is not None else None
            if supplied_token == "":
                supplied_token = None
            actual_token = str(ticket_dict.get("token") or "").strip() or None
            token_matched = bool(supplied_token and actual_token and supplied_token == actual_token)

            meta = self.get_orch_meta(tid)
            holder_pid_alive = meta is not None and meta.get("holder_pid") is not None and pid_alive(meta["holder_pid"])
            expires_raw = ticket_dict.get("expires")
            is_expired = expires_raw is not None and float(expires_raw) <= ts

            has_orch_liveness = bool(
                meta is not None
                and (
                    meta.get("heartbeat_at") is not None
                    or meta.get("holder_pid") is not None
                    or meta.get("granted_at") is not None
                )
            )
            ttl = float(meta["ttl_seconds"] if (meta and meta.get("ttl_seconds") is not None) else 900.0)
            anchor = max(
                float(x)
                for x in (
                    (meta or {}).get("heartbeat_at"),
                    (meta or {}).get("granted_at"),
                    ticket_dict["requested"],
                )
                if x is not None
            )
            idle_sec = max(0.0, ts - anchor)
            ttl_still_fresh = has_orch_liveness and (idle_sec <= ttl)

            # R1-B1: Non-forced unlock requires exact matching token OR (expires <= ts AND holder dead/idle).
            if not token_matched:
                if not is_expired or holder_pid_alive or ttl_still_fresh:
                    raise ResourceBusy("ACTIVE_HOLDER_ALIVE_USE_FORCE_OR_TOKEN")
                if supplied_token is not None:
                    raise ResourceBusy("LEASE_OWNER_MISMATCH")

            ext_free, ext_reason = self._external_free_nonblocking(resource)
            if not ext_free:
                raise ResourceBusy(f"CANNOT_UNLOCK_OS_LOCK_BUSY:{ext_reason}")
            registry = self._adapter_registry(adapter_registry)
            if registry is not None:
                probe_report = registry.probe(resource)
                if not probe_report.get("safe_to_reclaim", False):
                    raise ResourceBusy(f"CANNOT_UNLOCK_RUNTIME_BUSY:{probe_report.get('reason')}")

        with self.transaction():
            self._ensure_orch_meta_schema_in_tx()
            cur = self.db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
            if cur is not None and cur["status"] == "ACTIVE":
                proof = {
                    "status": "RECLAIMED_STALE",
                    "reason": str(reason or "MANUAL_UNLOCK"),
                    "reclaimed_at": ts,
                    "forced": bool(force),
                    "probe": probe_report,
                    **({"force_auth": force_auth} if force_auth else {}),
                }
                self.db.execute(
                    "UPDATE tickets SET status='RECLAIMED_STALE', release_proof=? WHERE id=?",
                    (json.dumps(proof, ensure_ascii=False), tid),
                )
                self.db.execute(
                    """
                    INSERT INTO ticket_orch_meta(ticket_id, reclaimed_reason, released_at)
                    VALUES(?, ?, ?)
                    ON CONFLICT(ticket_id) DO UPDATE SET
                      reclaimed_reason=excluded.reclaimed_reason,
                      released_at=excluded.released_at
                    """,
                    (tid, proof["reason"], ts),
                )
            unlocked_row = self._merged_ticket(tid)

        promoted = None
        if promote_next:
            promoted = self.promote_next_waiting(
                resource,
                now=ts,
                wake_fn=wake_fn,
                herdr_bin=herdr_bin,
                roster_bin=roster_bin,
                runner=runner,
            )
        return {"unlocked": unlocked_row, "promoted": promoted, "probe": probe_report}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "command",
        choices=[
            "configure",
            "request",
            "grant",
            "status",
            "run",
            "release",
            "withdraw",
            "register-standard",
            "acquire",
            "acquire-or-enqueue",
            "heartbeat",
            "claim-wakeup",
            "reclaim-stale",
            "reap",
            "inspect-locks",
            "locks",
            "unlock",
            "cancel",
            "release-and-wake",
            "promote-next",
        ],
    )
    p.add_argument("--root")
    p.add_argument("--resource")
    p.add_argument("--external-lock", action="append", default=[])
    p.add_argument("--word-lock", default=None)
    p.add_argument("--stata-lock", default=None)
    p.add_argument("--rstudio-lock", default=None)
    p.add_argument("--task-id")
    p.add_argument("--workspace-uuid")
    p.add_argument("--surface-uuid")
    p.add_argument("--ticket")
    p.add_argument("--token")
    p.add_argument("--ttl", type=int, default=600)
    p.add_argument("--ttl-seconds", type=float, default=900.0)
    p.add_argument("--herdr-session", default="")
    p.add_argument("--pane-id", default="")
    p.add_argument("--agent-name", default="")
    p.add_argument("--agent-kind", default="")
    p.add_argument("--holder-pid", type=int, default=None)
    p.add_argument("--target", help="Ticket ID or resource name for unlock")
    p.add_argument("--reason", default="MANUAL_UNLOCK")
    p.add_argument("--force", action="store_true")
    p.add_argument("--disposition-file", default=None)
    p.add_argument("--no-promote", action="store_true")
    p.add_argument("--proof")
    p.add_argument("--reconcile", action="store_true")
    p.add_argument("--word-transaction", help="Opt-in contract JSON for a new pure Word ticket only")
    args, argv = p.parse_known_args()
    if argv and args.command != "run":
        p.error("unexpected arguments: " + " ".join(argv))
    if args.word_transaction and args.command != 'request':
        p.error('--word-transaction is only valid with request')

    readonly_cmds = {"inspect-locks", "locks", "status"}
    b = Broker(args.root, readonly=(args.command in readonly_cmds))
    try:
        if args.command == "configure":
            b.configure(args.resource, args.external_lock)
            result = {"configured": args.resource}
        elif args.command == "request":
            result = b.request(args.resource, args.task_id, args.workspace_uuid, args.surface_uuid,
                               word_transaction=json.loads(Path(args.word_transaction).read_text())
                               if args.word_transaction else None)
        elif args.command == "grant":
            result = b.grant(args.ticket, args.ttl)
        elif args.command == "release":
            result = b.release(args.ticket, args.token, json.loads(Path(args.proof).read_text()), args.reconcile)
        elif args.command == "withdraw":
            result = b.withdraw(args.ticket, args.task_id, args.workspace_uuid, args.surface_uuid)
        elif args.command == "run":
            result = b.run(args.ticket, args.token, argv[1:] if argv[:1] == ["--"] else argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        elif args.command == "register-standard":
            result = b.register_standard_resources(
                word_lock_path=args.word_lock,
                stata_lock_path=args.stata_lock,
                rstudio_lock_path=args.rstudio_lock,
            )
        elif args.command in ("acquire", "acquire-or-enqueue"):
            result = b.acquire_or_enqueue(
                args.task_id or "",
                args.workspace_uuid or "",
                args.surface_uuid or "",
                args.resource or "",
                herdr_session=args.herdr_session,
                pane_id=args.pane_id,
                agent_name=args.agent_name,
                agent_kind=args.agent_kind,
                holder_pid=args.holder_pid,
                ttl_seconds=args.ttl_seconds,
            )
        elif args.command == "heartbeat":
            result = b.heartbeat(args.ticket, token=args.token)
        elif args.command == "claim-wakeup":
            result = b.claim_wakeup(
                args.ticket,
                task_id=args.task_id,
                workspace_uuid=args.workspace_uuid,
                surface_uuid=args.surface_uuid,
            )
        elif args.command in ("reclaim-stale", "reap"):
            result = b.reclaim_stale_tickets(
                force_ticket_id=args.ticket if args.force and args.ticket else None,
                disposition_path=args.disposition_file,
                promote_next=not args.no_promote,
            )
        elif args.command == "inspect-locks":
            result = b.inspect_locks()
        elif args.command == "locks":
            result = b.list_locks_snapshot()
        elif args.command == "unlock":
            target = args.target or args.ticket or args.resource
            result = b.unlock(
                target,
                reason=args.reason,
                token=args.token,
                task_id=args.task_id,
                workspace_uuid=args.workspace_uuid,
                surface_uuid=args.surface_uuid,
                promote_next=not args.no_promote,
                force=args.force,
                disposition_path=args.disposition_file,
            )
        elif args.command == "cancel":
            result = b.cancel_ticket(
                args.ticket or args.target,
                reason=args.reason,
                task_id=args.task_id,
                workspace_uuid=args.workspace_uuid,
                surface_uuid=args.surface_uuid,
                force=args.force,
                disposition_path=args.disposition_file,
            )
        elif args.command == "release-and-wake":
            proof_payload = json.loads(Path(args.proof).read_text()) if args.proof else "{}"
            result = b.release_and_wake(
                args.ticket,
                token=args.token,
                release_proof=proof_payload,
                reconcile=args.reconcile,
            )
        elif args.command == "promote-next":
            result = b.promote_next_waiting(args.resource)
        else:
            result = b.status()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result.get("exit_code", 0) if isinstance(result, dict) else 0
    except (ResourceBusy, ValueError, OSError, sqlite3.OperationalError) as e:
        print(json.dumps({"status": "BLOCKED", "reason": str(e)}))
        return 2
    finally:
        b.db.close()


if __name__ == "__main__":
    raise SystemExit(main())
