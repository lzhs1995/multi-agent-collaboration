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
_CODEX_NAME_RE = re.compile(r"(?:^|[-_])(?:codex|cx)(?:$|[-_0-9])", re.IGNORECASE)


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


def _infer_pane_agent_kind(pane: dict | None, agent_name: str = "") -> str | None:
    if isinstance(pane, dict):
        for key in ("agent", "effective_kind", "kind"):
            raw = str(pane.get(key) or "").strip().lower()
            if raw in {"codex", "claude", "agy", "antigravity", "grok", "shell"}:
                return "agy" if raw == "antigravity" else raw
            if "codex" in raw:
                return "codex"
        sess = pane.get("agent_session")
        if isinstance(sess, dict):
            s_agent = str(sess.get("agent") or "").strip().lower()
            if s_agent in {"codex", "claude", "agy", "antigravity", "grok"}:
                return "agy" if s_agent == "antigravity" else s_agent
        for text_key in ("command", "pane_label", "terminal_title", "agent_name"):
            txt = str(pane.get(text_key) or "").strip()
            if txt and (_CODEX_NAME_RE.search(txt) or "mg cx" in txt.lower() or "codex" in txt.lower()):
                return "codex"
    if agent_name and _CODEX_NAME_RE.search(agent_name.strip()):
        return "codex"
    return None


def _probe_herdr_pane_state(herdr_bin, herdr_session, pane_id, *, agent_name="", runner=subprocess.run):
    """Read-only Herdr pane state & kind lookup returning state in {working, idle, missing, unknown}."""
    if not herdr_session or not (pane_id or agent_name):
        return {"pane_state": "unknown", "agent_kind": _infer_pane_agent_kind(None, agent_name), "reason": "NO_HERDR_COORDINATES"}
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
            "agent_kind": _infer_pane_agent_kind(None, agent_name),
            "reason": f"HERDR_UNAVAILABLE:{exc}",
        }
    if proc.returncode != 0:
        stderr_low = (proc.stderr or "").lower()
        if "not running" in stderr_low or "no such" in stderr_low or "not found" in stderr_low:
            return {
                "pane_state": "missing",
                "agent_kind": _infer_pane_agent_kind(None, agent_name),
                "reason": "HERDR_SESSION_NOT_RUNNING",
            }
        return {
            "pane_state": "unknown",
            "agent_kind": _infer_pane_agent_kind(None, agent_name),
            "reason": f"HERDR_PANE_LIST_EXIT_{proc.returncode}",
        }
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {
            "pane_state": "unknown",
            "agent_kind": _infer_pane_agent_kind(None, agent_name),
            "reason": "HERDR_JSON_INVALID",
        }
    panes = ((payload.get("result") or {}).get("panes")) if isinstance(payload, dict) else None
    if not isinstance(panes, list):
        panes = payload.get("panes") if isinstance(payload, dict) else None
    if not isinstance(panes, list):
        return {
            "pane_state": "unknown",
            "agent_kind": _infer_pane_agent_kind(None, agent_name),
            "reason": "HERDR_PANES_SCHEMA_UNKNOWN",
        }
    for pane in panes:
        if not isinstance(pane, dict):
            continue
        matched = (pane_id and pane.get("pane_id") == pane_id) or (
            not pane_id and agent_name and pane.get("agent_name") == agent_name
        )
        if matched:
            kind = _infer_pane_agent_kind(pane, agent_name)
            status = str(pane.get("agent_status") or pane.get("status") or "idle").strip().lower()
            if status in {"working", "running", "busy", "thinking"}:
                return {"pane_state": "working", "agent_kind": kind, "raw_status": status, "reason": "PANE_WORKING"}
            return {"pane_state": status or "idle", "agent_kind": kind, "raw_status": status, "reason": "PANE_NOT_WORKING"}
    return {
        "pane_state": "missing",
        "agent_kind": _infer_pane_agent_kind(None, agent_name),
        "reason": "PANE_NOT_FOUND_IN_SESSION",
    }


def _default_herdr_wake(
    ticket,
    *,
    herdr_bin=DEFAULT_HERDR_BIN,
    roster_bin=DEFAULT_ROSTER_BIN,
    broker_root=None,
    runner=subprocess.run,
):
    """Deterministically wake a newly promoted Herdr agent safely.

    - For ``codex`` TUI panes (where the placeholder buffer is unobserved), never
      injects ``herdr agent prompt``; writes an atomic wakeup receipt JSON under
      ``<broker_root>/wakeups/<ticket_id>.json`` instead.
    - For interactive Claude / AGY panes, verifies ``check-draft`` == ``empty``
      first so unsubmitted user drafts are never clobbered.
    """
    prompt_msg = (
        f"[LEASE_GRANTED:{ticket['resource']} TICKET:{ticket['id']} TOKEN:{ticket['token']}] "
        "Shared resource is now assigned to you; resume your queued step."
    )
    herdr_session = (ticket.get("herdr_session") or "").strip()
    pane_id = (ticket.get("pane_id") or "").strip()
    agent_name = (ticket.get("agent_name") or "").strip()
    target = agent_name or pane_id
    if not herdr_session or not target:
        return {
            "woken": False,
            "deferred": False,
            "reason": "NO_HERDR_TARGET_RECORDED",
            "prompt": prompt_msg,
        }

    resolved_herdr = str(herdr_bin or resolve_default_herdr_bin())
    check_pane = pane_id or target

    explicit_kind = str(ticket.get("agent_kind") or "").strip().lower()
    if explicit_kind:
        detected_kind = "agy" if explicit_kind == "antigravity" else explicit_kind
    else:
        pane_info = _probe_herdr_pane_state(
            resolved_herdr, herdr_session, pane_id, agent_name=agent_name, runner=runner
        )
        detected_kind = pane_info.get("agent_kind")

    if detected_kind == "codex":
        root_dir = Path(
            broker_root
            or os.environ.get(
                "MULTI_AGENT_RESOURCE_ROOT",
                Path.home() / ".local/state/multi-agent-collaboration/resources",
            )
        ).expanduser()
        wakeups_dir = root_dir / "wakeups"
        wakeups_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = wakeups_dir / f"{ticket['id']}.json"
        receipt_payload = {
            "schema": "mac-orch-wakeup-receipt-v1",
            "ticket_id": ticket["id"],
            "resource": ticket["resource"],
            "token": ticket["token"],
            "task_id": ticket.get("task_id"),
            "herdr_session": herdr_session,
            "pane_id": check_pane,
            "target": target,
            "agent_kind": "codex",
            "reason": "CODEX_TUI_WAKE_VIA_RECEIPT_ONLY",
            "prompt": prompt_msg,
            "created_at": time.time(),
        }
        tmp_path = wakeups_dir / f".{ticket['id']}.{os.getpid()}.tmp"
        tmp_path.write_text(json.dumps(receipt_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, receipt_path)
        return {
            "woken": False,
            "deferred": True,
            "agent_kind": "codex",
            "reason": "CODEX_TUI_WAKE_VIA_RECEIPT_ONLY",
            "receipt_path": str(receipt_path),
            "session": herdr_session,
            "pane_id": check_pane,
            "target": target,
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
                [*roster_cmd, "check-draft", "--session", herdr_session, "--pane", check_pane],
                capture_output=True,
                text=True,
                timeout=8.0,
                check=False,
            )
            raw_out = (draft_proc.stdout or "").strip()
            if raw_out.startswith("{"):
                try:
                    parsed = json.loads(raw_out)
                    compose_state = str(parsed.get("compose_state") or "unknown").strip().lower()
                except json.JSONDecodeError:
                    compose_state = "unknown"
            elif raw_out.lower() in {"empty", "draft", "unknown"}:
                compose_state = raw_out.lower()
            elif draft_proc.returncode == 0:
                compose_state = "empty"
            elif draft_proc.returncode == 2:
                compose_state = "draft"
            else:
                compose_state = "unknown"
            if draft_proc.returncode != 0 and compose_state == "empty":
                compose_state = "draft" if draft_proc.returncode == 2 else "unknown"
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "woken": False,
                "deferred": True,
                "compose_state": "unknown",
                "reason": f"CHECK_DRAFT_FAILED:{exc}",
                "session": herdr_session,
                "pane_id": check_pane,
                "target": target,
                "prompt": prompt_msg,
            }

    if compose_state != "empty":
        return {
            "woken": False,
            "deferred": True,
            "compose_state": compose_state,
            "reason": f"COMPOSER_NOT_EMPTY:{compose_state}",
            "session": herdr_session,
            "pane_id": check_pane,
            "target": target,
            "prompt": prompt_msg,
        }

    try:
        wake_proc = runner(
            [resolved_herdr, "--session", herdr_session, "agent", "prompt", target, prompt_msg],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "woken": False,
            "deferred": True,
            "compose_state": "empty",
            "reason": f"HERDR_PROMPT_EXEC_ERROR:{exc}",
            "session": herdr_session,
            "pane_id": check_pane,
            "target": target,
            "prompt": prompt_msg,
        }

    ok = wake_proc.returncode == 0
    return {
        "woken": ok,
        "deferred": not ok,
        "compose_state": "empty",
        "reason": "LEASE_GRANTED_PROMPT_SENT" if ok else f"HERDR_PROMPT_EXIT_{wake_proc.returncode}",
        "returncode": wake_proc.returncode,
        "session": herdr_session,
        "pane_id": check_pane,
        "target": target,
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
        preexisting_tickets = (
            self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tickets'").fetchone()
            is not None
        )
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
        if not preexisting_tickets:
            self._ensure_orchestrator_columns()

    def _has_table(self, name: str) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()
            is not None
        )

    def _ensure_orchestrator_columns(self):
        """Idempotently migrate optional v0.6.0 lease/reaper columns onto ``tickets``."""
        ticket_columns = {r[1] for r in self.db.execute("PRAGMA table_info(tickets)")}
        for col_name, col_ddl in (
            ("herdr_session", "TEXT DEFAULT ''"),
            ("pane_id", "TEXT DEFAULT ''"),
            ("agent_name", "TEXT DEFAULT ''"),
            ("holder_pid", "INTEGER DEFAULT NULL"),
            ("heartbeat_at", "REAL DEFAULT NULL"),
            ("ttl_seconds", "REAL DEFAULT 900.0"),
            ("reclaimed_reason", "TEXT DEFAULT NULL"),
            ("released_at", "REAL DEFAULT NULL"),
        ):
            if col_name not in ticket_columns:
                self.db.execute(f"ALTER TABLE tickets ADD COLUMN {col_name} {col_ddl}")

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
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_execution_bindings'").fetchone():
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
        if not self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='word_restricted_tickets'"
        ).fetchone():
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
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_execution_bindings'").fetchone() and self.db.execute(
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
        stata_port=17485,
        rstudio_session="default",
        extra_ports=(),
    ):
        """Idempotently register Stata, RStudio, Word/Zotero, PowerPoint, and optional TCP ports."""
        self._ensure_orchestrator_columns()
        adapters = _load_resource_adapters()
        if adapters is not None:
            specs = adapters.default_resource_Specs(
                broker_root=self.root,
                word_lock_path=word_lock_path,
                stata_port=stata_port,
                rstudio_session=rstudio_session,
            )
        else:
            default_word_lock = Path(word_lock_path).expanduser().resolve() if word_lock_path else (self.root / "word-automation.lock")
            specs = [
                {"name": f"stata-workbench:{int(stata_port)}", "external_locks": [], "release_requirements": {}},
                {"name": f"rstudio-clauder:{rstudio_session}", "external_locks": [], "release_requirements": {}},
                {"name": "word-zotero", "external_locks": [str(default_word_lock)],
                 "release_requirements": {"documents": 0, "windows": 0, "modal": False,
                                          "zotero_current_doc": False, "zotero_current_window": False, "pending": False}},
                {"name": "powerpoint", "external_locks": [], "release_requirements": {}},
            ]
        for port in extra_ports:
            specs.append({"name": f"tcp-port:{int(port)}", "external_locks": [], "release_requirements": {}})

        registered = []
        for spec in specs:
            with self.transaction():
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

    def _ensure_dynamic_resource_if_standard(self, resource):
        if self.db.execute("SELECT 1 FROM resources WHERE name=?", (resource,)).fetchone():
            return
        if (
            resource in {"word-zotero", "powerpoint"}
            or resource.startswith("stata-workbench:")
            or resource.startswith("rstudio-clauder:")
            or resource.startswith("tcp-port:")
        ):
            if resource in {"word-zotero", "powerpoint", "stata-workbench:17485", "rstudio-clauder:default"}:
                self.register_standard_resources()
            else:
                self.configure(resource, [], {})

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
            held_seconds = round(max(0.0, now_ts - float(active["requested"])), 3)
            holder_task_id = active["task_id"]
            holder_pane_id = active["pane_id"] or ""
            holder = {
                "ticket_id": active["id"],
                "holder_task_id": holder_task_id,
                "holder_pane_id": holder_pane_id,
                "herdr_session": active["herdr_session"] or "",
                "agent_name": active["agent_name"] or "",
                "holder_pid": active["holder_pid"],
                "held_seconds": held_seconds,
            }
        else:
            restricted = self._restricted_word_blocking() if resource == "word-zotero" else None
            if restricted is not None:
                holder_task_id = f"restricted:{restricted['id']}"
                holder_pane_id = ""
                held_seconds = 0.0
                holder = {
                    "ticket_id": restricted["id"],
                    "holder_task_id": holder_task_id,
                    "holder_pane_id": "",
                    "herdr_session": "",
                    "agent_name": "",
                    "holder_pid": None,
                    "held_seconds": 0.0,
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
        holder_pid=None,
        ttl_seconds=900.0,
        now=None,
    ):
        """Grant ``ACTIVE`` immediately when free, or enqueue ``WAITING`` with queue position & 0 crash."""
        self._ensure_orchestrator_columns()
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

        self._ensure_dynamic_resource_if_standard(resource)

        with self.transaction():
            if not self.db.execute("SELECT 1 FROM resources WHERE name=?", (resource,)).fetchone():
                raise ValueError("RESOURCE_NOT_CONFIGURED")
            if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='resource_execution_bindings'").fetchone() and self.db.execute(
                "SELECT 1 FROM resource_execution_bindings e JOIN tickets t ON t.id=e.ticket_id WHERE t.resource=? AND t.task_id=?",
                (resource, task_id),
            ).fetchone():
                raise ResourceBusy("ENFORCED_TASK_CANNOT_DOWNGRADE")

            existing = self.db.execute(
                "SELECT * FROM tickets WHERE resource=? AND task_id=? AND workspace_uuid=? AND surface_uuid=? "
                "AND status IN ('WAITING','ACTIVE') LIMIT 1",
                (resource, task_id, ws_uuid, sf_uuid),
            ).fetchone()
            if existing is None and herdr_session and pane_id:
                existing = self.db.execute(
                    "SELECT * FROM tickets WHERE resource=? AND task_id=? AND herdr_session=? AND pane_id=? "
                    "AND status IN ('WAITING','ACTIVE') LIMIT 1",
                    (resource, task_id, herdr_session, pane_id),
                ).fetchone()

            if existing is not None and existing["status"] == "ACTIVE":
                self.db.execute(
                    "UPDATE tickets SET heartbeat_at=?, expires=?, holder_pid=COALESCE(?, holder_pid), ttl_seconds=? WHERE id=?",
                    (ts, ts + ttl, pid_val, ttl, existing["id"]),
                )
                row = self.get(existing["id"])
                return {
                    **row,
                    "granted": True,
                    "queued": False,
                    "position": 0,
                    "holder_task_id": row["task_id"],
                    "holder_pane_id": row["pane_id"] or "",
                    "held_seconds": round(max(0.0, ts - float(row["requested"])), 3),
                    "holder": None,
                }

            ticket_id = existing["id"] if existing is not None else str(uuid.uuid4())
            if existing is None:
                self.db.execute(
                    "INSERT INTO tickets("
                    "id,task_id,workspace_uuid,surface_uuid,resource,status,requested,"
                    "herdr_session,pane_id,agent_name,holder_pid,ttl_seconds"
                    ") VALUES(?,?,?,?,?,'WAITING',?,?,?,?,?,?)",
                    (
                        ticket_id,
                        task_id,
                        ws_uuid,
                        sf_uuid,
                        resource,
                        ts,
                        herdr_session or "",
                        pane_id or "",
                        agent_name or "",
                        pid_val,
                        ttl,
                    ),
                )
            else:
                self.db.execute(
                    "UPDATE tickets SET herdr_session=COALESCE(NULLIF(?,''), herdr_session), "
                    "pane_id=COALESCE(NULLIF(?,''), pane_id), agent_name=COALESCE(NULLIF(?,''), agent_name), "
                    "holder_pid=COALESCE(?, holder_pid), ttl_seconds=? WHERE id=?",
                    (herdr_session or "", pane_id or "", agent_name or "", pid_val, ttl, ticket_id),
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
                            "UPDATE tickets SET status='ACTIVE', token=?, expires=?, heartbeat_at=? WHERE id=?",
                            (token, ts + ttl, ts, ticket_id),
                        )
                    granted_row = self.get(ticket_id)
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
            queued_row = self.get(ticket_id)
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
        """Refresh ``heartbeat_at`` (and extend ``expires`` when set) for an ``ACTIVE`` ticket."""
        self._ensure_orchestrator_columns()
        if self._bound(ticket_id):
            raise ResourceBusy("ENFORCED_API_REQUIRED")
        ts = float(now if now is not None else time.time())
        with self.transaction():
            row = self.get(ticket_id)
            if row["status"] != "ACTIVE":
                raise ResourceBusy("HEARTBEAT_REQUIRES_ACTIVE_TICKET")
            if token is not None and row["token"] != token:
                raise ResourceBusy("LEASE_OWNER_MISMATCH")
            ttl = float(row.get("ttl_seconds") or 900.0)
            new_expires = (ts + ttl) if row.get("expires") is not None else None
            self.db.execute(
                "UPDATE tickets SET heartbeat_at=?, expires=? WHERE id=?",
                (ts, new_expires, ticket_id),
            )
            return self.get(ticket_id)

    def cancel_ticket(self, ticket_id, reason="CANCELLED_BY_OPERATOR", *, now=None):
        """Cancel an orphaned or unwanted ``WAITING`` ticket with audit metadata."""
        self._ensure_orchestrator_columns()
        if self._bound(ticket_id):
            raise ResourceBusy("ENFORCED_API_REQUIRED")
        ts = float(now if now is not None else time.time())
        with self.transaction():
            row = self.get(ticket_id)
            if row["status"] != "WAITING":
                raise ResourceBusy(f"CANCEL_REQUIRES_WAITING_TICKET:{row['status']}")
            proof = {
                "status": "CANCELLED",
                "reason": str(reason or "CANCELLED_BY_OPERATOR"),
                "cancelled_at": ts,
            }
            self.db.execute(
                "UPDATE tickets SET status='CANCELLED', reclaimed_reason=?, released_at=?, release_proof=? WHERE id=?",
                (proof["reason"], ts, json.dumps(proof, ensure_ascii=False), ticket_id),
            )
            return self.get(ticket_id)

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
        """Atomically promote the oldest live ``WAITING`` ticket to ``ACTIVE`` and wake its owner."""
        self._ensure_orchestrator_columns()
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
                    # Enforced tickets require explicit grant_enforced by native caller.
                    return None

                target_dead_reason = None
                if cand.get("holder_pid") is not None and not pid_alive(cand["holder_pid"]):
                    target_dead_reason = f"WAITING_HOLDER_PID_DEAD:{cand['holder_pid']}"

                if target_dead_reason is not None:
                    proof = {
                        "status": "CANCELLED",
                        "reason": target_dead_reason,
                        "cancelled_at": ts,
                    }
                    self.db.execute(
                        "UPDATE tickets SET status='CANCELLED', reclaimed_reason=?, released_at=?, release_proof=? WHERE id=?",
                        (target_dead_reason, ts, json.dumps(proof, ensure_ascii=False), cand["id"]),
                    )
                    cancelled_orphans.append(cand["id"])
                    continue

            # Check Herdr pane liveness outside SQLite write lock before promoting.
            if cand.get("herdr_session") and cand.get("pane_id") and wake_fn is None:
                pane_obs = _probe_herdr_pane_state(
                    herdr_bin, cand["herdr_session"], cand["pane_id"], runner=runner
                )
                if pane_obs["pane_state"] == "missing" and pane_obs["reason"] == "PANE_NOT_FOUND_IN_SESSION":
                    with self.transaction():
                        recheck = self.db.execute("SELECT status FROM tickets WHERE id=?", (cand["id"],)).fetchone()
                        if recheck and recheck["status"] == "WAITING":
                            reason_str = f"WAITING_PANE_MISSING:{cand['herdr_session']}:{cand['pane_id']}"
                            proof = {"status": "CANCELLED", "reason": reason_str, "cancelled_at": ts}
                            self.db.execute(
                                "UPDATE tickets SET status='CANCELLED', reclaimed_reason=?, released_at=?, release_proof=? WHERE id=?",
                                (reason_str, ts, json.dumps(proof, ensure_ascii=False), cand["id"]),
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
                try:
                    with os_lock(self.lock_path(resource)):
                        self._external_free(resource)
                        ttl = float(head["ttl_seconds"] or 900.0)
                        token = str(uuid.uuid4())
                        self.db.execute(
                            "UPDATE tickets SET status='ACTIVE', token=?, expires=?, heartbeat_at=? WHERE id=?",
                            (token, ts + ttl, ts, head["id"]),
                        )
                        promoted = self.get(head["id"])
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
        now=None,
        wake_fn=None,
        herdr_bin=DEFAULT_HERDR_BIN,
        roster_bin=DEFAULT_ROSTER_BIN,
        runner=subprocess.run,
    ):
        """Release an orchestrator ``ACTIVE`` lease and immediately promote + wake the next ``WAITING`` ticket."""
        self._ensure_orchestrator_columns()
        if self._bound(ticket_id):
            raise ResourceBusy("ENFORCED_API_REQUIRED")
        ts = float(now if now is not None else time.time())
        if isinstance(release_proof, str):
            parsed_proof = json.loads(release_proof) if release_proof.strip() else {}
        elif isinstance(release_proof, dict):
            parsed_proof = dict(release_proof)
        else:
            raise ValueError("INVALID_RELEASE_PROOF")

        with self.transaction():
            row = self.get(ticket_id)
            if row["status"] != "ACTIVE":
                raise ResourceBusy(f"TICKET_NOT_ACTIVE:{row['status']}")
            if token is not None and row["token"] != token:
                raise ResourceBusy("LEASE_OWNER_MISMATCH")
            if group_alive(row.get("pgid")):
                raise ResourceBusy("DRAIN_REQUIRED")
            with os_lock(self.lock_path(row["resource"])):
                self._external_free(row["resource"])
                checked = {
                    **parsed_proof,
                    "external_locks_probed_and_released": True,
                    "released_at": ts,
                }
                self.db.execute(
                    "UPDATE tickets SET status='RELEASED', release_proof=?, released_at=? WHERE id=?",
                    (json.dumps(checked, ensure_ascii=False), ts, ticket_id),
                )
            released_row = self.get(ticket_id)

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
        promote_next=True,
        wake_fn=None,
        runner=subprocess.run,
    ):
        """Inspect ``ACTIVE`` tickets, reclaim dead-holder or TTL-stale leases safely, and wake queued waiters."""
        self._ensure_orchestrator_columns()
        ts = float(now if now is not None else time.time())
        registry = self._adapter_registry(adapter_registry)
        active_rows = [
            dict(r)
            for r in self.db.execute("SELECT * FROM tickets WHERE status='ACTIVE' ORDER BY requested ASC").fetchall()
        ]
        reclaimed = []
        promoted = []
        skipped = []

        for row in active_rows:
            tid = row["id"]
            resource = row["resource"]
            forced = force_ticket_id is not None and tid == force_ticket_id
            if self._bound(tid) and not forced:
                skipped.append({"ticket_id": tid, "resource": resource, "reason": "ENFORCED_TICKET_SKIPPED"})
                continue

            reclaim_reason = None
            probe_report = None

            if forced:
                reclaim_reason = "FORCED_TICKET_RECLAIM"
            elif row.get("holder_pid") is not None and not pid_alive(row["holder_pid"]):
                ext_free, ext_reason = self._external_free_nonblocking(resource)
                if ext_free:
                    reclaim_reason = f"DEAD_HOLDER_PID:{row['holder_pid']}"
                else:
                    skipped.append({"ticket_id": tid, "resource": resource, "reason": ext_reason})
                    continue
            elif row.get("pgid") is not None and not group_alive(row["pgid"]):
                ext_free, ext_reason = self._external_free_nonblocking(resource)
                if ext_free:
                    reclaim_reason = f"DEAD_HOLDER_PGID:{row['pgid']}"
                else:
                    skipped.append({"ticket_id": tid, "resource": resource, "reason": ext_reason})
                    continue
            else:
                ttl = float(row["ttl_seconds"] if row.get("ttl_seconds") is not None else 900.0)
                anchor = row["heartbeat_at"] if row.get("heartbeat_at") is not None else row["requested"]
                elapsed = ts - float(anchor)
                if elapsed <= ttl:
                    skipped.append({"ticket_id": tid, "resource": resource, "reason": "WITHIN_TTL"})
                    continue

                if row.get("herdr_session") and row.get("pane_id"):
                    pane_obs = _probe_herdr_pane_state(
                        herdr_bin, row["herdr_session"], row["pane_id"], runner=runner
                    )
                    if pane_obs["pane_state"] == "working":
                        skipped.append({"ticket_id": tid, "resource": resource, "reason": "HERDR_PANE_STILL_WORKING"})
                        continue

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

                is_legacy = (
                    row.get("heartbeat_at") is None
                    and row.get("holder_pid") is None
                    and row.get("pgid") is None
                )
                reclaim_reason = (
                    f"LEGACY_TTL_EXPIRED:{round(elapsed, 1)}s"
                    if is_legacy
                    else f"HEARTBEAT_TTL_EXPIRED:{round(elapsed, 1)}s"
                )

            if reclaim_reason is None:
                continue

            did_reclaim = False
            with self.transaction():
                current = self.db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
                if current is not None and current["status"] == "ACTIVE":
                    proof = {
                        "status": "RECLAIMED_STALE",
                        "reason": reclaim_reason,
                        "reclaimed_at": ts,
                        "forced": forced,
                        "probe": probe_report,
                    }
                    self.db.execute(
                        "UPDATE tickets SET status='RECLAIMED_STALE', reclaimed_reason=?, released_at=?, release_proof=? WHERE id=?",
                        (reclaim_reason, ts, json.dumps(proof, ensure_ascii=False), tid),
                    )
                    reclaimed.append(self.get(tid))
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
        }

    def inspect_locks(self, *, now=None, adapter_registry=None):
        """Return detailed per-resource lock and stale-candidate diagnostics (strictly zero-DDL / zero-write)."""
        ts = float(now if now is not None else time.time())
        has_resources = self._has_table("resources")
        has_tickets = self._has_table("tickets")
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
                ttl_raw = ar.get("ttl_seconds")
                ttl = float(ttl_raw if ttl_raw is not None else 900.0)
                held_sec = round(max(0.0, ts - float(ar["requested"])), 3)
                hb_raw = ar.get("heartbeat_at")
                anchor = hb_raw if hb_raw is not None else ar["requested"]
                idle_sec = round(max(0.0, ts - float(anchor)), 3)
                is_legacy = (
                    hb_raw is None
                    and ar.get("holder_pid") is None
                    and ar.get("pgid") is None
                )
                if ar.get("holder_pid") is not None and not pid_alive(ar["holder_pid"]):
                    stale_flag = True
                    stale_class = "DEAD_PID_CANDIDATE"
                elif ar.get("pgid") is not None and not group_alive(ar["pgid"]):
                    stale_flag = True
                    stale_class = "DEAD_PGID_CANDIDATE"
                elif idle_sec > ttl and ext_free:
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
                    "herdr_session": ar.get("herdr_session") or "",
                    "pane_id": ar.get("pane_id") or "",
                    "agent_name": ar.get("agent_name") or "",
                    "holder_pid": ar.get("holder_pid"),
                    "pgid": ar.get("pgid"),
                    "requested": ar["requested"],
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
                waited_sec = round(max(0.0, ts - float(wr["requested"])), 3)
                w_legacy = (
                    wr.get("heartbeat_at") is None
                    and wr.get("holder_pid") is None
                    and not (wr.get("herdr_session") or "")
                    and not (wr.get("pane_id") or "")
                )
                w_ttl_raw = wr.get("ttl_seconds")
                w_ttl = float(w_ttl_raw if w_ttl_raw is not None else 900.0)
                waiting_summaries.append({
                    "position": idx,
                    "id": wr["id"],
                    "ticket_id": wr["id"],
                    "task_id": wr["task_id"],
                    "workspace_uuid": wr["workspace_uuid"],
                    "surface_uuid": wr["surface_uuid"],
                    "herdr_session": wr.get("herdr_session") or "",
                    "pane_id": wr.get("pane_id") or "",
                    "agent_name": wr.get("agent_name") or "",
                    "holder_pid": wr.get("holder_pid"),
                    "requested": wr["requested"],
                    "waited_seconds": waited_sec,
                    "stale_candidate": bool(
                        (wr.get("holder_pid") is not None and not pid_alive(wr["holder_pid"]))
                        or (w_legacy and waited_sec > w_ttl)
                    ),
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
        promote_next=True,
        force=False,
        now=None,
        wake_fn=None,
        adapter_registry=None,
        herdr_bin=DEFAULT_HERDR_BIN,
        roster_bin=DEFAULT_ROSTER_BIN,
        runner=subprocess.run,
    ):
        """Safely transition an ``ACTIVE`` ticket to ``RECLAIMED_STALE`` (or cancel ``WAITING``) and optionally promote next."""
        self._ensure_orchestrator_columns()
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
        if self._bound(tid) and not force:
            raise ResourceBusy("ENFORCED_TICKET_REQUIRES_FORCE")

        if ticket_dict["status"] == "WAITING":
            cancelled = self.cancel_ticket(tid, reason=reason, now=ts)
            return {"unlocked": cancelled, "promoted": None, "reason": str(reason)}

        if ticket_dict["status"] != "ACTIVE":
            return {"unlocked": ticket_dict, "promoted": None, "reason": f"ALREADY_{ticket_dict['status']}"}

        resource = ticket_dict["resource"]
        probe_report = None
        if not force:
            supplied_token = str(token).strip() if token is not None else None
            if supplied_token == "":
                supplied_token = None
            actual_token = str(ticket_dict.get("token") or "").strip() or None
            token_matched = bool(supplied_token and actual_token and supplied_token == actual_token)

            holder_pid_alive = ticket_dict.get("holder_pid") is not None and pid_alive(ticket_dict["holder_pid"])
            pgid_alive = ticket_dict.get("pgid") is not None and group_alive(ticket_dict["pgid"])
            ttl_raw = ticket_dict.get("ttl_seconds")
            ttl = float(ttl_raw if ttl_raw is not None else 900.0)
            hb_raw = ticket_dict.get("heartbeat_at")
            anchor = hb_raw if hb_raw is not None else ticket_dict["requested"]
            idle_sec = max(0.0, ts - float(anchor))
            expires_raw = ticket_dict.get("expires")
            not_expired = (expires_raw is None) or (float(expires_raw) > ts)

            if (holder_pid_alive or pgid_alive or (not_expired and idle_sec <= ttl)) and not token_matched:
                raise ResourceBusy("ACTIVE_HOLDER_ALIVE_USE_FORCE_OR_TOKEN")
            if supplied_token is not None and not token_matched:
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
            cur = self.db.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
            if cur is not None and cur["status"] == "ACTIVE":
                proof = {
                    "status": "RECLAIMED_STALE",
                    "reason": str(reason or "MANUAL_UNLOCK"),
                    "reclaimed_at": ts,
                    "forced": bool(force),
                    "probe": probe_report,
                }
                self.db.execute(
                    "UPDATE tickets SET status='RECLAIMED_STALE', reclaimed_reason=?, released_at=?, release_proof=? WHERE id=?",
                    (proof["reason"], ts, json.dumps(proof, ensure_ascii=False), tid),
                )
            unlocked_row = self.get(tid)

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
    p.add_argument("--holder-pid", type=int, default=None)
    p.add_argument("--target", help="Ticket ID or resource name for unlock")
    p.add_argument("--reason", default="MANUAL_UNLOCK")
    p.add_argument("--force", action="store_true")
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
            result = b.register_standard_resources()
        elif args.command in ("acquire", "acquire-or-enqueue"):
            result = b.acquire_or_enqueue(
                args.task_id or "",
                args.workspace_uuid or "",
                args.surface_uuid or "",
                args.resource or "",
                herdr_session=args.herdr_session,
                pane_id=args.pane_id,
                agent_name=args.agent_name,
                holder_pid=args.holder_pid,
                ttl_seconds=args.ttl_seconds,
            )
        elif args.command == "heartbeat":
            result = b.heartbeat(args.ticket, token=args.token)
        elif args.command in ("reclaim-stale", "reap"):
            result = b.reclaim_stale_tickets(
                force_ticket_id=args.ticket if args.force and args.ticket else None,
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
                promote_next=not args.no_promote,
                force=args.force,
            )
        elif args.command == "cancel":
            result = b.cancel_ticket(args.ticket or args.target, reason=args.reason)
        elif args.command == "release-and-wake":
            proof_payload = json.loads(Path(args.proof).read_text()) if args.proof else "{}"
            result = b.release_and_wake(args.ticket, token=args.token, release_proof=proof_payload)
        elif args.command == "promote-next":
            result = b.promote_next_waiting(args.resource)
        else:
            result = b.status()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result.get("exit_code", 0) if isinstance(result, dict) else 0
    except (ResourceBusy, ValueError, OSError) as e:
        print(json.dumps({"status": "BLOCKED", "reason": str(e)}))
        return 2
    finally:
        b.db.close()


if __name__ == "__main__":
    raise SystemExit(main())
