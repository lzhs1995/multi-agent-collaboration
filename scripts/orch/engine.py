#!/usr/bin/env python3
"""Deterministic hybrid workflow state machine for mac-orch v0.6.1.

Orchestrates multi-slice runs through deterministic stages:
    contract -> implement -> verify -> blind_review -> merge -> done
with terminal halt states:
    blocked | failed | interrupted

Persists run state atomically at:
    <MAC_ORCH_STATE_DIR>/runs/<run_id>/STATE.json
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import fcntl
import hashlib
import inspect
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from orch import drivers  # noqa: E402
from orch import resource_adapters  # noqa: E402
from orch import workspace_isolator  # noqa: E402


WORKFLOW_STAGES: tuple[str, ...] = (
    "contract",
    "implement",
    "verify",
    "blind_review",
    "merge",
    "done",
)
TERMINAL_HALT_STATES: frozenset[str] = frozenset({"blocked", "failed", "interrupted"})
TERMINAL_SLICE_STAGES: frozenset[str] = TERMINAL_HALT_STATES | {"done"}
ACTIVE_SLICE_STATUSES: frozenset[str] = frozenset({"running", "verifying", "reviewing", "merging"})
DRIVER_REGISTRY: dict[str, Callable[..., drivers.HarnessDriver]] = {
    "herdr": drivers.HerdrNativeDriver,
    "claude_stream_json": drivers.ClaudeStreamJsonDriver,
    "codex_rpc": drivers.CodexControlDriver,
    "acp": drivers.OptionalAcpStdioDriver,
    "local_cmd": drivers.LocalCommandDriver,
}
DEFAULT_MAX_PARALLEL = 3
# One turn unless a spec asks for more; extra turns only send a failed gate back to the agent.
DEFAULT_MAX_TURNS = 1
DEFAULT_MAX_DURATION_SECONDS = 1800.0
DEFAULT_GATE_TIMEOUT_SECONDS = 300.0
DEFAULT_NAMESPACE_UUID = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")


class EngineError(RuntimeError):
    """Deterministic orchestrator state-machine error."""

    def __init__(self, code: str, message: str, **details: Any):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details


def _changed_paths_outside(
    worktree_path: Path, writable_paths: Sequence[str], managed: Sequence[str]
) -> list[str]:
    """Return changed or untracked paths that fall outside `writable_paths` (orchestrator files excluded)."""
    proc = subprocess.run(
        [
            "git", "-C", str(worktree_path), "-c", "core.excludesFile=/dev/null",
            "status", "--porcelain", "-z", "--untracked-files=all",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    entries = proc.stdout.split("\0")
    paths: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        paths.append(path)
        if "R" in code or "C" in code:
            paths.append(entries[i])  # rename/copy source path follows as its own field
            i += 1

    def _under(path: str, roots: Sequence[str]) -> bool:
        for root in roots:
            r = str(root).strip().strip("/")
            if r in ("", ".") or path == r or path.startswith(r + "/"):
                return True
        return False

    allowed: list[str] = []
    for p in writable_paths:
        try:
            allowed.append(str(Path(p).relative_to(worktree_path)) if Path(p).is_absolute() else str(p))
        except ValueError:
            continue  # absolute path outside the worktree cannot cover a worktree file
    return sorted({p for p in paths if p and not _under(p, managed) and not _under(p, allowed)})


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)  # STATE.json holds ACTIVE ticket tokens (R3-A9)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _deterministic_uuid(seed: str) -> str:
    return str(uuid.uuid5(DEFAULT_NAMESPACE_UUID, seed))


def _filter_supported_kwargs(fn: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return kwargs
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return kwargs
    allowed = {
        name
        for name, param in sig.parameters.items()
        if param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return {k: v for k, v in kwargs.items() if k in allowed}


def starter_spec_template(repo_root: str | Path | None = None) -> dict[str, Any]:
    """Return a clean starter `run.json` specification for humans and agents."""
    root_str = str(Path(repo_root or os.getcwd()).resolve())
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return {
        "schema": "mac-orch-run-spec-v1",
        "run_id": f"run-{ts}",
        "goal": "Describe the user goal in 1-2 sentences (passed verbatim to optional blind_review).",
        "repo_root": root_str,
        "base_branch": "main",
        "isolation_mode": "git_worktree",
        "max_parallel": DEFAULT_MAX_PARALLEL,
        "readonly_contracts": [
            "schemas/",
        ],
        "shared_readonly_links": {},
        "default_gate_cmd": f"{sys.executable} -B -m unittest discover -s scripts -p 'test_*.py'",
        "blind_review": False,
        "auto_merge": True,
        "slices": [
            {
                "slice_id": "slice-a",
                "driver": "herdr",
                "agent_kind": "codex",
                "herdr_session": "orch-work",
                "station": "chatflowsai-lzhs",
                "model": "gpt-5.4",
                "reasoning_effort": "high",
                "sandbox_mode": "workspace-write",
                "writable_paths": ["scripts/module_a.py", "scripts/test_module_a.py"],
                "resources": [],
                "initial_prompt": "Implement module_a.py and unit tests within writable_paths, then commit on your slice branch.",
                "gate_cmd": f"{sys.executable} -B scripts/test_module_a.py",
                "max_turns": DEFAULT_MAX_TURNS,
                "max_duration_seconds": DEFAULT_MAX_DURATION_SECONDS,
            }
        ],
    }


class RunStateStore:
    """Thread- and process-safe atomic store for `runs/<run_id>/STATE.json`."""

    def __init__(self, state_dir: str | os.PathLike[str] | None = None):
        self.state_dir = workspace_isolator.default_state_dir(state_dir)
        self.runs_dir = self.state_dir / "runs"
        self._mem_lock = threading.RLock()

    def run_dir(self, run_id: str) -> Path:
        workspace_isolator._validate_identifier(run_id, "run_id")
        return self.runs_dir / run_id

    def state_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "STATE.json"

    def lock_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "STATE.lock"

    def save(self, run_id: str, state: Mapping[str, Any]) -> Path:
        rdir = self.run_dir(run_id)
        rdir.mkdir(parents=True, exist_ok=True)
        lpath = self.lock_path(run_id)
        spath = self.state_path(run_id)
        payload = dict(state)
        payload["updated_at"] = _utc_now()
        with self._mem_lock:
            with lpath.open("a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                _atomic_write_json(spath, payload)
        return spath

    def mutate(self, run_id: str, fn: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        rdir = self.run_dir(run_id)
        rdir.mkdir(parents=True, exist_ok=True)
        lpath = self.lock_path(run_id)
        spath = self.state_path(run_id)
        with self._mem_lock:
            with lpath.open("a+", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                current = json.loads(spath.read_text(encoding="utf-8")) if spath.is_file() else {}
                fn(current)
                current["updated_at"] = _utc_now()
                _atomic_write_json(spath, current)
                return current

    def load(self, run_id: str) -> dict[str, Any]:
        spath = self.state_path(run_id)
        if not spath.is_file():
            raise EngineError("RUN_NOT_FOUND", f"No orchestrator run state at {spath}", run_id=run_id)
        return json.loads(spath.read_text(encoding="utf-8"))

    def list_runs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        if not self.runs_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for spath in self.runs_dir.glob("*/STATE.json"):
            try:
                doc = json.loads(spath.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and doc.get("run_id"):
                    items.append(doc)
            except (OSError, json.JSONDecodeError):
                continue
        items.sort(key=lambda d: str(d.get("updated_at") or d.get("created_at") or ""), reverse=True)
        return items[:limit]


class OrchestratorEngine:
    """Deterministic stage engine integrating isolator, resource broker, drivers, and merge queue."""

    def __init__(
        self,
        *,
        state_dir: str | os.PathLike[str] | None = None,
        broker_root: str | os.PathLike[str] | None = None,
        driver_factory: Callable[[dict[str, Any]], drivers.HarnessDriver] | None = None,
        enforce_disk_gate: bool = True,
        merge_queue_factory: Callable[[Path], Any] | None = None,
    ):
        self.state_dir = workspace_isolator.default_state_dir(state_dir)
        self.store = RunStateStore(self.state_dir)
        self.broker_root = Path(
            broker_root
            or os.environ.get(
                "MULTI_AGENT_RESOURCE_ROOT",
                Path.home() / ".local/state/multi-agent-collaboration/resources",
            )
        ).expanduser()
        self.driver_factory = driver_factory or drivers.select_driver
        self.enforce_disk_gate = enforce_disk_gate
        self.isolator = workspace_isolator.WorkspaceIsolator(
            self.state_dir, enforce_disk_gate=enforce_disk_gate
        )
        self.merge_queue_factory = merge_queue_factory
        self._active_drivers: dict[str, drivers.HarnessDriver] = {}
        self._lock = threading.RLock()

    def _open_broker(self) -> Any:
        """Open Resource Broker without implicitly registering resources or mutating schema."""
        import resource_broker

        return resource_broker.Broker(self.broker_root)

    def _open_merge_queue(self) -> Any:
        if self.merge_queue_factory is not None:
            return self.merge_queue_factory(self.state_dir)
        from orch import merge_queue

        mq_cls = merge_queue.MergeQueue
        kwargs = _filter_supported_kwargs(
            mq_cls.__init__,
            {
                "state_dir": self.state_dir,
                "enforce_disk_gate": self.enforce_disk_gate,
                "disk_gate_bin": self.isolator.disk_gate_bin,
            },
        )
        if "state_dir" in kwargs:
            return mq_cls(**kwargs)
        return mq_cls(self.state_dir)

    @staticmethod
    def _resolve_base_branch(repo_root: Path, requested_base: str | None, isolation_mode: str) -> str:
        if requested_base and requested_base.strip():
            return requested_base.strip()
        if isolation_mode != "git_worktree":
            return ""
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "symbolic-ref", "--quiet", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
        rev = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if rev.returncode != 0:
            raise EngineError("GIT_BASE_UNRESOLVED", f"Cannot determine git HEAD in {repo_root}")
        return rev.stdout.strip()

    @staticmethod
    def _compute_contract_pins(repo_root: Path, readonly_contracts: Sequence[str]) -> dict[str, str]:
        pins: dict[str, str] = {}
        for item in readonly_contracts:
            cand = Path(item)
            resolved = cand.resolve() if cand.is_absolute() else (repo_root / cand).resolve()
            if resolved.is_file():
                rel_key = (
                    str(resolved.relative_to(repo_root.resolve()))
                    if resolved.is_relative_to(repo_root.resolve())
                    else str(resolved)
                )
                pins[rel_key] = _sha256_file(resolved)
            elif resolved.is_dir():
                for child in sorted(resolved.rglob("*")):
                    if child.is_file() and not child.is_symlink():
                        rel_key = (
                            str(child.relative_to(repo_root.resolve()))
                            if child.is_relative_to(repo_root.resolve())
                            else str(child)
                        )
                        pins[rel_key] = _sha256_file(child)
        return pins

    @staticmethod
    def _verify_contract_pins(
        repo_root: Path,
        worktree_path: Path,
        contract_pins: Mapping[str, str],
    ) -> list[str]:
        violations: list[str] = []
        for rel_or_abs, expected_sha in contract_pins.items():
            p = Path(rel_or_abs)
            for root_label, root_dir in (("repo", repo_root), ("worktree", worktree_path)):
                target = p if p.is_absolute() else (root_dir / p)
                if not target.is_file():
                    violations.append(f"{root_label}:{rel_or_abs}:MISSING")
                    continue
                actual_sha = _sha256_file(target)
                if actual_sha != expected_sha:
                    violations.append(f"{root_label}:{rel_or_abs}:SHA_MISMATCH")
        return violations

    def validate_and_plan(self, spec: Mapping[str, Any]) -> dict[str, Any]:
        """Validate `run.json` spec and build normalized execution plan without side effects."""
        if not isinstance(spec, Mapping):
            raise EngineError("INVALID_SPEC", "Run spec must be a JSON object.")
        run_id = str(spec.get("run_id") or "").strip()
        workspace_isolator._validate_identifier(run_id, "run_id")

        repo_raw = str(spec.get("repo_root") or "").strip()
        if not repo_raw:
            raise EngineError("REPO_ROOT_REQUIRED", "Run spec requires 'repo_root'.")
        repo_root = Path(repo_raw).expanduser().resolve()
        if not repo_root.is_dir():
            raise EngineError("REPO_ROOT_NOT_FOUND", f"repo_root does not exist: {repo_root}")

        default_mode = str(spec.get("isolation_mode") or "git_worktree")
        if default_mode not in {"git_worktree", "shared_dir_whitelist"}:
            raise EngineError("INVALID_ISOLATION_MODE", f"Unsupported isolation_mode: {default_mode}")

        base_branch = self._resolve_base_branch(repo_root, spec.get("base_branch"), default_mode)
        max_parallel = max(1, int(spec.get("max_parallel") or DEFAULT_MAX_PARALLEL))
        readonly_contracts = [str(p) for p in (spec.get("readonly_contracts") or [])]
        shared_links = {
            str(k): str(v) for k, v in (spec.get("shared_readonly_links") or {}).items()
        }
        default_gate_cmd = spec.get("default_gate_cmd")

        raw_slices = spec.get("slices")
        if not isinstance(raw_slices, list) or not raw_slices:
            raise EngineError("SLICES_REQUIRED", "Run spec requires a non-empty 'slices' list.")

        seen_ids: set[str] = set()
        normalized_slices: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_slices):
            if not isinstance(item, Mapping):
                raise EngineError("INVALID_SLICE_ENTRY", f"Slice #{idx} must be an object.")
            sid = str(item.get("slice_id") or "").strip()
            workspace_isolator._validate_identifier(sid, "slice_id")
            if sid in seen_ids:
                raise EngineError("DUPLICATE_SLICE_ID", f"Duplicate slice_id: {sid}")
            seen_ids.add(sid)

            smode = str(item.get("isolation_mode") or item.get("mode") or default_mode)
            gate_cmd = item.get("gate_cmd") if "gate_cmd" in item else default_gate_cmd
            merged_ro = list(dict.fromkeys([*readonly_contracts, *[str(x) for x in (item.get("readonly_contracts") or [])]]))
            writable = [str(x) for x in (item.get("writable_paths") if item.get("writable_paths") is not None else ["."])]

            raw_driver = str(item.get("driver") or "herdr").lower()
            if raw_driver in {"claude-stream-json", "stream_json"}:
                raw_driver = "claude_stream_json"
            elif raw_driver in {"codex-control"}:
                raw_driver = "codex_rpc"
            elif raw_driver in {"local", "subprocess"}:
                raw_driver = "local_cmd"
            default_agent_kind = "claude" if raw_driver == "claude_stream_json" else "codex"

            normalized_slices.append(
                {
                    "slice_id": sid,
                    "mode": smode,
                    "branch": str(item.get("branch") or (f"orch/{run_id}/{sid}" if smode == "git_worktree" else "")),
                    "driver": raw_driver,
                    "agent_kind": str(item.get("agent_kind") or item.get("kind") or default_agent_kind).lower(),
                    "herdr_session": str(item.get("herdr_session") or spec.get("herdr_session") or ""),
                    "station": str(item.get("station") or spec.get("station") or ("linxi" if raw_driver == "claude_stream_json" else "chatflowsai-lzhs")),
                    "key": item.get("key") or item.get("mg_key"),
                    "claude_stream_command": item.get("claude_stream_command"),
                    "stream_log_path": item.get("stream_log_path"),
                    "tee_log": bool(item.get("tee_log", False)),
                    "model": str(item.get("model") or spec.get("model") or "gpt-5.4"),
                    "reasoning_effort": str(item.get("reasoning_effort") or "high"),
                    "sandbox_mode": str(item.get("sandbox_mode") or "workspace-write"),
                    "approval_policy": str(item.get("approval_policy") or "never"),
                    "writable_paths": writable,
                    "readonly_contracts": merged_ro,
                    "shared_readonly_links": {
                        **shared_links,
                        **{str(k): str(v) for k, v in (item.get("shared_readonly_links") or {}).items()},
                    },
                    "resources": [str(r) for r in (item.get("resources") or [])],
                    "initial_prompt": item.get("initial_prompt") or item.get("prompt"),
                    "implement_cmd": item.get("implement_cmd"),
                    "acp_command": item.get("acp_command") or item.get("command"),
                    "gate_cmd": gate_cmd,
                    "gate_timeout_seconds": float(item.get("gate_timeout_seconds") or DEFAULT_GATE_TIMEOUT_SECONDS),
                    "max_turns": max(1, int(item.get("max_turns") or spec.get("max_turns") or DEFAULT_MAX_TURNS)),
                    "max_duration_seconds": float(
                        item.get("max_duration_seconds")
                        or spec.get("max_duration_seconds")
                        or DEFAULT_MAX_DURATION_SECONDS
                    ),
                    "auto_commit_slice": bool(item.get("auto_commit_slice", True)),
                    "env": {str(k): str(v) for k, v in (item.get("env") or {}).items()},
                }
            )

        contract_pins = self._compute_contract_pins(repo_root, readonly_contracts)
        return {
            "schema": "mac-orch-run-plan-v1",
            "run_id": run_id,
            "goal": str(spec.get("goal") or ""),
            "repo_root": str(repo_root),
            "base_branch": base_branch,
            "isolation_mode": default_mode,
            "max_parallel": max_parallel,
            "readonly_contracts": readonly_contracts,
            "contract_pins": contract_pins,
            "blind_review": spec.get("blind_review", False),
            "blind_review_cmd": spec.get("blind_review_cmd"),
            "auto_merge": bool(spec.get("auto_merge", True)),
            "stages": list(WORKFLOW_STAGES),
            "slices": normalized_slices,
            "state_path": str(self.store.state_path(run_id)),
        }

    def _acquire_slice_resources(
        self,
        run_id: str,
        slice_plan: Mapping[str, Any],
    ) -> tuple[bool, list[dict[str, Any]], str]:
        resources_req = list(slice_plan.get("resources") or [])
        if not resources_req:
            return True, [], ""

        broker = self._open_broker()
        try:
            sid = str(slice_plan["slice_id"])
            task_id = f"{run_id}:{sid}"
            ws_uuid = _deterministic_uuid(f"ws:{run_id}")
            sf_uuid = _deterministic_uuid(f"sf:{run_id}:{sid}")
            acquired: list[dict[str, Any]] = []

            for res_name in resources_req:
                if hasattr(broker, "acquire_or_enqueue"):
                    kwargs = _filter_supported_kwargs(
                        broker.acquire_or_enqueue,
                        {
                            "task_id": task_id,
                            "workspace_uuid": ws_uuid,
                            "surface_uuid": sf_uuid,
                            "resource": res_name,
                            "herdr_session": slice_plan.get("herdr_session", ""),
                            "pane_id": slice_plan.get("pane_id", ""),
                            "agent_name": f"orch-{sid}"[:31],
                            "agent_kind": str(slice_plan.get("agent_kind") or "codex"),
                            "holder_pid": os.getpid(),
                            "ttl_seconds": float(slice_plan.get("max_duration_seconds") or 900.0),
                        },
                    )
                    ticket = broker.acquire_or_enqueue(**kwargs)
                else:
                    req_row = broker.request(res_name, task_id, ws_uuid, sf_uuid)
                    try:
                        ticket = broker.grant(req_row["id"], ttl=900)
                    except Exception:
                        ticket = req_row

                acquired.append(
                    {**dict(ticket), "task_id": task_id, "workspace_uuid": ws_uuid, "surface_uuid": sf_uuid}
                )
                if ticket.get("status") != "ACTIVE":
                    pos = ticket.get("position", 1)
                    holder = ticket.get("holder_pane_id") or ticket.get("holder_task_id") or "其他任务"
                    held_sec = int(float(ticket.get("held_seconds") or 0))
                    blocker_zh = (
                        f"资源 {res_name} 被占用（排队第 {pos} 位，当前持有者 {holder} 已占用 {held_sec}s），"
                        "本次不排队，已撤回排队票并释放已拿到的锁"
                    )
                    # mac-orch up 不会留下来等锁：留下的 WAITING 票会挡住 v0.5.2 grant 的 FIFO 队首。
                    broker.db.close()
                    self._release_slice_resources(acquired)
                    return False, [], blocker_zh

            return True, acquired, ""
        finally:
            try:
                broker.db.close()
            except Exception:
                pass

    def _release_slice_resources(self, tickets: Sequence[Mapping[str, Any]]) -> None:
        if not tickets:
            return
        try:
            broker = self._open_broker()
        except Exception:
            return
        try:
            for t in tickets:
                tid = t.get("id")
                tok = t.get("token")
                if tid and t.get("status") == "WAITING" and t.get("task_id"):
                    # Withdraw our own queued ticket with the exact v0.5.2 owner triple.
                    try:
                        broker.withdraw(tid, t["task_id"], t.get("workspace_uuid"), t.get("surface_uuid"))
                    except Exception:
                        pass
                    continue
                if not tid or t.get("status") != "ACTIVE" or not tok:
                    continue
                proof_dict = {"pending": False, "own_processes_empty": True}
                try:
                    if hasattr(broker, "release_and_wake"):
                        rw_kwargs = _filter_supported_kwargs(
                            broker.release_and_wake,
                            {
                                "ticket_id": tid,
                                "token": tok,
                                "release_proof": proof_dict,
                            },
                        )
                        if "ticket_id" in rw_kwargs:
                            broker.release_and_wake(**rw_kwargs)
                        else:
                            broker.release_and_wake(tid, token=tok, release_proof=proof_dict)
                    else:
                        broker.release(tid, tok, proof_dict, reconcile=True)
                except Exception:
                    continue
        finally:
            try:
                broker.db.close()
            except Exception:
                pass

    @staticmethod
    def _run_shell_or_argv(
        cmd: str | Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_sec: float,
    ) -> subprocess.CompletedProcess[str]:
        merged_env = {**os.environ, **dict(env)}
        use_shell = isinstance(cmd, str)
        return subprocess.run(
            cmd,
            cwd=str(cwd),
            env=merged_env,
            shell=use_shell,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=max(1.0, float(timeout_sec)),
            check=False,
        )

    @staticmethod
    def _auto_commit_slice_if_needed(
        worktree_path: Path,
        slice_id: str,
        run_id: str,
        shared_links: Mapping[str, str],
        writable_paths: Sequence[str] | None = None,
    ) -> str | None:
        """Stage and commit verified worktree modifications on the slice branch before MergeQueue."""
        git_base = ["git", "-C", str(worktree_path), "-c", "core.excludesFile=/dev/null"]
        status = subprocess.run(
            [*git_base, "status", "--porcelain", "--untracked-files=normal"],
            capture_output=True,
            text=True,
            check=False,
        )
        if status.returncode != 0 or not status.stdout.strip():
            head = subprocess.run(
                ["git", "-C", str(worktree_path), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            return head.stdout.strip() if head.returncode == 0 else None

        if writable_paths and list(writable_paths) != ["."]:
            managed = (
                workspace_isolator.SLICE_SPEC_FILENAME,
                workspace_isolator.CLAUDE_LOCAL_SETTINGS_REL,
                ".worktrees",
                *shared_links.keys(),
            )
            outside = _changed_paths_outside(worktree_path, writable_paths, managed)
            if outside:
                # Never sweep out-of-boundary edits into the slice commit (R3-A1); fail the slice instead.
                raise EngineError(
                    "OUT_OF_BOUNDARY_DIRTY_FILES",
                    ", ".join(outside[:10]) + (" …" if len(outside) > 10 else ""),
                    paths=outside,
                )
            existing_targets = [
                p for p in writable_paths if (worktree_path / p).exists() or Path(p).is_absolute()
            ]
            if existing_targets:
                subprocess.run(
                    [*git_base, "add", "-A", "--", *existing_targets],
                    check=False,
                    capture_output=True,
                )
        else:
            subprocess.run([*git_base, "add", "-A"], check=False, capture_output=True)

        # Never commit orchestrator slice metadata, worktree-local hooks, worktree dirs, or readonly symlink mounts.
        for skip in (
            workspace_isolator.SLICE_SPEC_FILENAME,
            workspace_isolator.CLAUDE_LOCAL_SETTINGS_REL,
            ".worktrees",
            *shared_links.keys(),
        ):
            subprocess.run(
                ["git", "-C", str(worktree_path), "reset", "-q", "HEAD", "--", skip],
                check=False,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(worktree_path), "rm", "--cached", "-q", "--ignore-unmatch", "-r", skip],
                check=False,
                capture_output=True,
            )

        cached = subprocess.run(
            ["git", "-C", str(worktree_path), "diff", "--cached", "--name-only"],
            capture_output=True,
            text=True,
            check=False,
        )
        if not (cached.stdout or "").strip():
            head = subprocess.run(
                ["git", "-C", str(worktree_path), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            return head.stdout.strip() if head.returncode == 0 else None

        commit_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "mac-orch"),
            "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "mac-orch@localhost"),
            "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "mac-orch"),
            "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "mac-orch@localhost"),
        }
        cproc = subprocess.run(
            [
                "git",
                "-C",
                str(worktree_path),
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                f"orch({run_id}): verified slice {slice_id}",
            ],
            env=commit_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if cproc.returncode != 0:
            raise EngineError(
                "SLICE_AUTO_COMMIT_FAILED",
                f"git commit failed in slice {slice_id}: {cproc.stderr or cproc.stdout}",
            )
        head = subprocess.run(
            ["git", "-C", str(worktree_path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        return head.stdout.strip() if head.returncode == 0 else None

    def _update_slice_state(self, run_id: str, slice_id: str, **updates: Any) -> None:
        def _apply(doc: dict[str, Any]) -> None:
            slices = doc.setdefault("slices", {})
            sdoc = slices.setdefault(slice_id, {"slice_id": slice_id})
            sdoc.update(updates)
            sdoc["updated_at"] = _utc_now()

        self.store.mutate(run_id, _apply)

    def _reuse_slice_workspace(self, run_id: str, slice_id: str) -> workspace_isolator.SliceSpec | None:
        """Return the slice's existing workspace spec with a fresh port lease, or None to create a new one."""
        sdoc = (self.store.load(run_id).get("slices") or {}).get(slice_id) or {}
        spec_path = str(sdoc.get("spec_path") or "")
        if not spec_path or not Path(spec_path).is_file():
            return None
        loaded = workspace_isolator.SliceSpec.load(spec_path)
        if loaded.run_id != run_id or loaded.slice_id != slice_id or not Path(loaded.worktree_path).is_dir():
            return None
        port = self.isolator.allocate_port(run_id, slice_id)
        refreshed = workspace_isolator.SliceSpec.from_dict({**loaded.to_dict(), "port": port}, spec_path=loaded.spec_path)
        workspace_isolator._atomic_write_json(Path(refreshed.spec_path), refreshed.to_dict())
        return refreshed

    def _await_turn(
        self,
        run_id: str,
        sid: str,
        drv: Any,
        handle: drivers.SliceHandle,
        tickets: Sequence[Mapping[str, Any]],
        *,
        t_start: float,
        max_duration: float,
    ) -> dict[str, Any] | None:
        """Wait for the slice's current turn; return the halted slice doc, or None once the turn completed."""
        remaining = max_duration - (time.monotonic() - t_start)
        if remaining <= 0:
            drv.interrupt_slice(handle, escalate_sigterm=True, grace_sec=0.5)
            self._release_slice_resources(tickets)
            self._update_slice_state(
                run_id,
                sid,
                stage="failed",
                status="failed",
                failure_code="CIRCUIT_BREAKER_MAX_DURATION",
                blocker_zh=f"时长熔断：运行超过 {max_duration:g}s 上限已强制中断",
            )
            return self.store.load(run_id)["slices"][sid]

        turn_res = drv.wait_turn(handle, timeout_sec=remaining)
        if turn_res.status == "timeout" or time.monotonic() - t_start >= max_duration:
            drv.interrupt_slice(handle, escalate_sigterm=True, grace_sec=0.5)
            halt: tuple[str, str, str] | None = (
                "failed",
                "CIRCUIT_BREAKER_MAX_DURATION",
                f"时长熔断：运行超 {max_duration:g}s 已强制中断",
            )
        elif turn_res.status == "gateway_outage":
            # No automatic resend (the user handles API retries); locks go back, the worktree stays.
            pane_hint = (
                f"（先在 {handle.herdr_session} {handle.pane_id} 退出原 CLI 或关闭该面板）"
                if handle.driver_kind == "herdr" and handle.pane_id
                else ""
            )
            halt = (
                "blocked",
                "GATEWAY_OUTAGE",
                f"网关故障 ({turn_res.gateway_error})：未自动重发，已释放共享资源、保留工作区；"
                f"网关恢复后{pane_hint}执行 mac-orch resume --run {run_id} --slice {sid}",
            )
        elif turn_res.status == "blocked":
            halt = ("blocked", "AGENT_BLOCKED", "面板等待人工确认或交互输入")
        elif turn_res.status == "interrupted":
            halt = ("interrupted", "SLICE_INTERRUPTED", "切片已被确定性信号中断")
        elif turn_res.status in {"safety_stop", "error"}:
            halt = ("failed", f"IMPLEMENT_{turn_res.status.upper()}", f"执行阶段异常停止：{turn_res.exit_reason}")
        else:
            return None

        state, code, zh = halt
        self._release_slice_resources(tickets)
        self._update_slice_state(
            run_id,
            sid,
            stage=state,
            status=state,
            failure_code=code,
            blocker_zh=zh,
            last_turn=turn_res.to_dict(),
        )
        return self.store.load(run_id)["slices"][sid]

    def _verify_slice(
        self,
        run_id: str,
        sid: str,
        slice_plan: Mapping[str, Any],
        repo_root: Path,
        wt_path: Path,
        contract_pins: Mapping[str, str],
        s_env: Mapping[str, str],
    ) -> dict[str, Any]:
        """Check readonly contract pins, then run gate_cmd on the worktree as it stands."""
        self._update_slice_state(run_id, sid, stage="verify", status="verifying")
        violations = self._verify_contract_pins(repo_root, wt_path, contract_pins)
        if violations:
            return {"ok": False, "retryable": False, "code": "CONTRACT_READONLY_VIOLATION", "violations": violations}
        gate_cmd = slice_plan.get("gate_cmd")
        if not gate_cmd:
            return {"ok": True, "retryable": False, "tree_sha": ""}
        tree_sha = self._git_tree_sha(wt_path, None) if slice_plan["mode"] == "git_worktree" else ""
        try:
            gproc = self._run_shell_or_argv(
                gate_cmd,
                cwd=wt_path,
                env=s_env,
                timeout_sec=float(slice_plan.get("gate_timeout_seconds") or DEFAULT_GATE_TIMEOUT_SECONDS),
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "retryable": False, "code": "GATE_CMD_TIMEOUT"}
        gate_tail = "\n".join(
            p.strip() for p in (gproc.stdout or "", gproc.stderr or "") if p and p.strip()
        )[-1200:]
        self._update_slice_state(run_id, sid, gate_returncode=gproc.returncode, gate_output_tail=gate_tail)
        if gproc.returncode != 0:
            return {"ok": False, "retryable": True, "code": "GATE_CMD_FAILED", "returncode": gproc.returncode, "tail": gate_tail}
        return {"ok": True, "retryable": False, "tree_sha": tree_sha}

    def _fail_verify(
        self,
        run_id: str,
        sid: str,
        verdict: Mapping[str, Any],
        *,
        turns_used: int,
        max_turns: int,
        followup_error: str = "",
    ) -> dict[str, Any]:
        code = str(verdict["code"])
        extra: dict[str, Any] = {}
        if code == "CONTRACT_READONLY_VIOLATION":
            violations = list(verdict.get("violations") or [])
            extra["contract_violations"] = violations
            zh = f"只读契约完整性校验失败：{', '.join(violations[:3])}"
        elif code == "GATE_CMD_TIMEOUT":
            zh = "验收门禁命令超时未返回"
        else:
            zh = f"验收门禁未通过 (退出码 {verdict.get('returncode')})"
            if followup_error:
                zh += f"；该驱动不能续轮修复（{followup_error}）"
            elif max_turns > 1:
                zh += f"；已用完 {turns_used}/{max_turns} 轮"
        self._update_slice_state(run_id, sid, stage="failed", status="failed", failure_code=code, blocker_zh=zh, **extra)
        return self.store.load(run_id)["slices"][sid]

    @staticmethod
    def _gate_repair_prompt(verdict: Mapping[str, Any], turn_no: int, max_turns: int) -> str:
        return (
            f"[mac-orch 第 {turn_no}/{max_turns} 轮] 验收门禁未通过（退出码 {verdict.get('returncode')}）。"
            "请只在本切片 writable_paths 内修改，修好后停下等待复验。门禁输出末尾：\n"
            f"{verdict.get('tail') or '(无输出)'}"
        )

    @staticmethod
    def _git_tree_sha(wt_path: Path, rev: str | None) -> str:
        """Tree id of `rev`; with rev=None, of the worktree as it stands (via a copy of the index)."""
        if rev is not None:
            proc = subprocess.run(
                ["git", "-C", str(wt_path), "rev-parse", "--verify", "--quiet", rev],
                capture_output=True,
                text=True,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        index_proc = subprocess.run(
            ["git", "-C", str(wt_path), "rev-parse", "--path-format=absolute", "--git-path", "index"],
            capture_output=True,
            text=True,
            check=False,
        )
        with tempfile.TemporaryDirectory(prefix="mac-orch-tree-") as tmp:
            tmp_index = Path(tmp) / "index"
            real_index = Path(index_proc.stdout.strip()) if index_proc.returncode == 0 else None
            steps: list[list[str]] = [["add", "-A"], ["write-tree"]]
            if real_index is not None and real_index.is_file():
                shutil.copy2(real_index, tmp_index)  # keeps stat data, so `add -A` only hashes changed files
            else:
                steps.insert(0, ["read-tree", "HEAD"])
            env = {**os.environ, "GIT_INDEX_FILE": str(tmp_index)}
            proc: subprocess.CompletedProcess[str] | None = None
            for args in steps:
                proc = subprocess.run(
                    ["git", "-C", str(wt_path), *args], env=env, capture_output=True, text=True, check=False
                )
                if proc.returncode != 0:
                    return ""
            return proc.stdout.strip() if proc is not None else ""

    def _previous_agent_still_running(self, sdoc: Mapping[str, Any]) -> str:
        """Non-empty reason when the slice's last Herdr pane still runs a program other than its shell."""
        handle_doc = sdoc.get("handle")
        if not isinstance(handle_doc, dict) or handle_doc.get("driver_kind") != "herdr" or not handle_doc.get("pane_id"):
            return ""
        handle = drivers.SliceHandle.from_dict(handle_doc)
        drv = self.driver_factory({"driver": "herdr", "agent_kind": handle.agent_kind})
        checker = getattr(drv, "_require_idle_shell_pane", None)
        if checker is None:
            return ""
        try:
            checker(handle.herdr_session, handle.pane_id)
        except drivers.DriverError as exc:
            if exc.code == "EXTERNAL_PANE_BUSY":
                return (
                    f"上次的 agent 仍在 {handle.herdr_session} {handle.pane_id} 运行，"
                    "先在该面板退出它（或关闭面板）再 resume，避免两个 agent 同改一个工作区。"
                )
        return ""

    def _load_saved_plan(self, run_id: str) -> dict[str, Any]:
        path = self.store.run_dir(run_id) / "PLAN.json"
        if not path.is_file():
            raise EngineError(
                "RESUME_PLAN_MISSING",
                f"No saved plan at {path} (run started before v0.6.1); pass the original run.json with --spec.",
                run_id=run_id,
            )
        return json.loads(path.read_text(encoding="utf-8"))

    def _run_slices(
        self,
        plan: Mapping[str, Any],
        slice_plans: Sequence[Mapping[str, Any]],
        *,
        reuse_workspace: bool = False,
    ) -> None:
        max_workers = min(int(plan["max_parallel"]), len(slice_plans))
        if max_workers <= 1:
            for s_plan in slice_plans:
                self._execute_single_slice_up_to_merge_ready(plan, s_plan, reuse_workspace=reuse_workspace)
            return
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(
                    self._execute_single_slice_up_to_merge_ready, plan, s_plan, reuse_workspace=reuse_workspace
                ): s_plan["slice_id"]
                for s_plan in slice_plans
            }
            for fut in as_completed(futures):
                fut.result()

    def _execute_single_slice_up_to_merge_ready(
        self,
        plan: Mapping[str, Any],
        slice_plan: Mapping[str, Any],
        *,
        reuse_workspace: bool = False,
    ) -> dict[str, Any]:
        run_id = str(plan["run_id"])
        sid = str(slice_plan["slice_id"])
        repo_root = Path(plan["repo_root"])
        contract_pins = plan.get("contract_pins") or {}
        t_start = time.monotonic()

        # 1. Isolate worktree / shared_dir_whitelist + port (resume continues in the slice's own workspace)
        try:
            iso_spec = self._reuse_slice_workspace(run_id, sid) if reuse_workspace else None
            if iso_spec is None:
                iso_spec = self.isolator.create_slice(
                    run_id=run_id,
                    slice_id=sid,
                    repo_root=repo_root,
                    mode=slice_plan["mode"],
                    base_ref=plan["base_branch"] or None,
                    branch=slice_plan["branch"] or None,
                    writable_paths=slice_plan["writable_paths"],
                    readonly_contracts=slice_plan["readonly_contracts"],
                    shared_readonly_links=slice_plan["shared_readonly_links"],
                )
        except Exception as exc:
            self._update_slice_state(
                run_id,
                sid,
                stage="failed",
                status="failed",
                failure_code="ISOLATION_FAILED",
                blocker_zh=f"工作区隔离失败：{exc}",
            )
            return self.store.load(run_id)["slices"][sid]

        s_env = workspace_isolator.slice_env(iso_spec, base_env=slice_plan.get("env"))
        self._update_slice_state(
            run_id,
            sid,
            stage="implement",
            status="running",
            worktree_path=iso_spec.worktree_path,
            branch=iso_spec.branch,
            port=iso_spec.port,
            spec_path=iso_spec.spec_path,
        )

        # 2. Acquire declared shared runtime resources (queue without crashing if busy)
        all_granted, tickets, blocker_zh = self._acquire_slice_resources(run_id, slice_plan)
        if not all_granted:
            workspace_isolator.release_port(
                iso_spec.port, run_id=run_id, slice_id=sid, state_dir=self.state_dir
            )
            self._update_slice_state(
                run_id,
                sid,
                stage="implement",
                status="waiting_resource",
                resource_tickets=tickets,
                blocker_zh=blocker_zh,
            )
            return self.store.load(run_id)["slices"][sid]

        self._update_slice_state(run_id, sid, resource_tickets=tickets)

        # 3. Stage `implement` + 4. `verify`: a failed gate goes back to the same agent while turns remain
        max_turns = int(slice_plan["max_turns"])
        max_duration = float(slice_plan["max_duration_seconds"])
        driver_input = {
            **dict(slice_plan),
            "run_id": run_id,
            "slice_id": sid,
            "cwd": iso_spec.worktree_path,
            "worktree_path": iso_spec.worktree_path,
            "port": iso_spec.port,
            "slice_spec_path": iso_spec.spec_path,
            "prompt_dir": str(self.store.run_dir(run_id)),
            "env": s_env,
        }

        drv = self.driver_factory(driver_input)
        drv_key = f"{run_id}::{sid}"
        with self._lock:
            self._active_drivers[drv_key] = drv

        wt_path = Path(iso_spec.worktree_path)
        handle: drivers.SliceHandle | None = None
        turns_used = 0
        verdict: dict[str, Any] = {}
        try:
            # Check if interrupted before spawn
            cur_doc = self.store.load(run_id)
            if cur_doc.get("status") == "interrupted" or (cur_doc.get("slices", {}).get(sid, {}).get("status") == "interrupted"):
                self._release_slice_resources(tickets)
                return cur_doc["slices"][sid]

            handle = drv.spawn_slice(driver_input, initial_prompt=slice_plan.get("initial_prompt"))
            turns_used = 1
            self._update_slice_state(
                run_id,
                sid,
                pane_id=handle.pane_id,
                herdr_session=handle.herdr_session,
                agent_name=handle.agent_name,
                turns_used=turns_used,
                handle=handle.to_dict(),
            )

            while True:
                halted = self._await_turn(run_id, sid, drv, handle, tickets, t_start=t_start, max_duration=max_duration)
                if halted is not None:
                    return halted
                verdict = self._verify_slice(run_id, sid, slice_plan, repo_root, wt_path, contract_pins, s_env)
                if verdict["ok"]:
                    break
                if not verdict["retryable"] or turns_used >= max_turns:
                    return self._fail_verify(run_id, sid, verdict, turns_used=turns_used, max_turns=max_turns)
                try:
                    drv.send_turn(handle, self._gate_repair_prompt(verdict, turns_used + 1, max_turns))
                except drivers.DriverError as exc:
                    return self._fail_verify(
                        run_id, sid, verdict, turns_used=turns_used, max_turns=max_turns, followup_error=exc.code
                    )
                turns_used += 1
                self._update_slice_state(run_id, sid, stage="implement", status="running", turns_used=turns_used)

        except Exception as exc:
            if handle is not None:
                try:
                    drv.interrupt_slice(handle, escalate_sigterm=True, grace_sec=0.2)
                except Exception:
                    pass
            self._release_slice_resources(tickets)
            self._update_slice_state(
                run_id,
                sid,
                stage="failed",
                status="failed",
                failure_code="IMPLEMENT_DRIVER_ERROR",
                blocker_zh=f"驱动执行失败：{exc}",
            )
            return self.store.load(run_id)["slices"][sid]
        finally:
            if handle is not None and handle.driver_kind in {"acp", "local_cmd", "claude_stream_json"}:
                try:
                    drv.teardown_slice(handle, close_pane=False)
                except Exception:
                    pass
            self._release_slice_resources(tickets)

        if slice_plan["mode"] == "git_worktree" and slice_plan.get("auto_commit_slice", True):
            try:
                head_sha = self._auto_commit_slice_if_needed(
                    wt_path,
                    sid,
                    run_id,
                    slice_plan.get("shared_readonly_links") or {},
                    writable_paths=slice_plan.get("writable_paths"),
                )
            except EngineError as exc:
                self._update_slice_state(
                    run_id,
                    sid,
                    stage="failed",
                    status="failed",
                    failure_code=exc.code,
                    out_of_boundary_files=exc.details.get("paths", []),
                    blocker_zh=f"切片改动越出 writable_paths，未提交：{exc.message}",
                )
                return self.store.load(run_id)["slices"][sid]
            self._update_slice_state(run_id, sid, verified_head_sha=head_sha)

        # The merge queue may skip its own gate run only if the commit holds exactly the gated tree.
        if slice_plan["mode"] == "git_worktree" and verdict.get("tree_sha"):
            head_tree = self._git_tree_sha(wt_path, "HEAD^{tree}")
            if head_tree and head_tree == verdict["tree_sha"]:
                self._update_slice_state(run_id, sid, verified_tree_sha=head_tree)

        # 5. Stage `blind_review` (optional, strictly original goal + git diff only)
        if plan.get("blind_review"):
            self._update_slice_state(run_id, sid, stage="blind_review", status="reviewing")
            diff_text = ""
            if slice_plan["mode"] == "git_worktree" and plan["base_branch"]:
                dproc = subprocess.run(
                    ["git", "-C", str(wt_path), "diff", f"{plan['base_branch']}...HEAD"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                diff_text = dproc.stdout or ""

            blind_bundle = {
                "mode": "blind-peer",
                "original_goal": plan.get("goal", ""),
                "slice_id": sid,
                "diff": diff_text,
            }
            blind_file = self.store.run_dir(run_id) / f"blind-review-{sid}.json"
            _atomic_write_json(blind_file, blind_bundle)

            review_cmd = plan.get("blind_review_cmd")
            if review_cmd:
                r_env = {**s_env, "MAC_ORCH_BLIND_BUNDLE": str(blind_file)}
                rproc = self._run_shell_or_argv(review_cmd, cwd=wt_path, env=r_env, timeout_sec=120.0)
                r_out = "\n".join(p.strip() for p in (rproc.stdout or "", rproc.stderr or "") if p.strip())
                if rproc.returncode != 0 or "BLOCKER:" in r_out:
                    self._update_slice_state(
                        run_id,
                        sid,
                        stage="blocked",
                        status="blocked",
                        failure_code="BLIND_REVIEW_BLOCKER",
                        blind_review_output=r_out[-800:],
                        blocker_zh="独立盲审发现 BLOCKER，需修订后再合并",
                    )
                    return self.store.load(run_id)["slices"][sid]
                self._update_slice_state(run_id, sid, blind_review_status="passed", blind_review_output=r_out[-800:])
            else:
                self._update_slice_state(run_id, sid, blind_review_status="bundle_prepared", blind_review_path=str(blind_file))
        else:
            self._update_slice_state(run_id, sid, blind_review_status="skipped")

        # Advance slice to `merge` stage
        self._update_slice_state(
            run_id,
            sid,
            stage="merge",
            status="ready_to_merge",
            blocker_zh="",
        )
        return self.store.load(run_id)["slices"][sid]

    def run_up(
        self,
        spec: Mapping[str, Any],
        *,
        dry_run: bool = False,
        auto_merge: bool | None = None,
    ) -> dict[str, Any]:
        """Execute a multi-slice run through contract -> implement -> verify -> [blind_review] -> [merge]."""
        plan = self.validate_and_plan(spec)
        if dry_run:
            return {"status": "DRY_RUN_OK", "plan": plan}

        run_id = plan["run_id"]
        should_merge = plan["auto_merge"] if auto_merge is None else bool(auto_merge)

        # Stage 1: `contract`
        initial_state: dict[str, Any] = {
            "schema": "mac-orch-run-state-v1",
            "run_id": run_id,
            "goal": plan["goal"],
            "repo_root": plan["repo_root"],
            "base_branch": plan["base_branch"],
            "isolation_mode": plan["isolation_mode"],
            "max_parallel": plan["max_parallel"],
            "readonly_contracts": plan["readonly_contracts"],
            "contract_pins": plan["contract_pins"],
            "blind_review": bool(plan["blind_review"]),
            "stage": "contract",
            "status": "running",
            "blocker_zh": "",
            "created_at": _utc_now(),
            "slices": {
                s["slice_id"]: {
                    "slice_id": s["slice_id"],
                    "mode": s["mode"],
                    "driver": s["driver"],
                    "agent_kind": s["agent_kind"],
                    "herdr_session": s["herdr_session"],
                    "branch": s["branch"],
                    "writable_paths": s["writable_paths"],
                    "resources": s["resources"],
                    "gate_cmd": s["gate_cmd"],
                    "stage": "contract",
                    "status": "pending",
                    "blocker_zh": "",
                }
                for s in plan["slices"]
            },
        }
        self.store.save(run_id, initial_state)
        # `mac-orch resume` re-reads the normalized plan; 0600 like STATE.json (slice env may hold secrets).
        _atomic_write_json(self.store.run_dir(run_id) / "PLAN.json", plan)

        # Run-level disk admission: every git slice checkout plus the merge `_integration` checkout.
        git_slice_count = sum(1 for s in plan["slices"] if s["mode"] == "git_worktree")
        if self.enforce_disk_gate and git_slice_count:
            copies = git_slice_count + (1 if should_merge else 0)
            peak = workspace_isolator.checkout_peak_bytes(plan["repo_root"], plan["base_branch"] or None, copies)
            try:
                gate = workspace_isolator.check_disk_gate(peak_bytes=peak, disk_gate_bin=self.isolator.disk_gate_bin)
            except Exception as exc:
                return self.store.mutate(
                    run_id,
                    lambda d: d.update(
                        stage="failed",
                        status="failed",
                        failure_code="DISK_GATE_DENIED",
                        blocker_zh=f"磁盘准入未通过（{copies} 份检出，峰值 {peak} 字节）：{exc}",
                    ),
                )
            self.store.mutate(run_id, lambda d: d.update(disk_gate={"peak_bytes": peak, "copies": copies, **gate}))

        # Transition run into `implement`
        self.store.mutate(run_id, lambda d: d.update(stage="implement", status="running"))

        self._run_slices(plan, plan["slices"])
        return self._finish_after_implement(run_id, should_merge)

    def resume_run(
        self,
        run_id: str,
        *,
        slice_id: str | None = None,
        spec: Mapping[str, Any] | None = None,
        auto_merge: bool | None = None,
    ) -> dict[str, Any]:
        """Human-triggered: re-run the unfinished slices of `run_id` in their own workspaces.

        done / ready_to_merge slices are kept as they are. A slice still marked active, or whose last
        Herdr pane still runs its agent, is refused rather than run twice in one workspace.
        """
        state = self.store.load(run_id)
        plan = self.validate_and_plan(spec) if spec is not None else self._load_saved_plan(run_id)
        if plan.get("run_id") != run_id:
            raise EngineError("RESUME_SPEC_MISMATCH", f"Spec run_id {plan.get('run_id')!r} does not match {run_id!r}.")
        slices_map: dict[str, dict[str, Any]] = state.get("slices") or {}
        plans = {str(s["slice_id"]): s for s in plan["slices"]}
        if slice_id is not None and slice_id not in plans:
            raise EngineError("SLICE_NOT_FOUND", f"Slice '{slice_id}' not found in run '{run_id}'.")

        targets: list[str] = []
        for sid in [slice_id] if slice_id is not None else list(plans):
            sdoc = slices_map.get(sid) or {}
            status = str(sdoc.get("status") or "pending")
            if status in {"done", "ready_to_merge"}:
                if slice_id is not None:
                    raise EngineError("SLICE_NOT_RESUMABLE", f"Slice '{sid}' is already {status}.")
                continue
            if status in ACTIVE_SLICE_STATUSES:
                raise EngineError(
                    "SLICE_STILL_ACTIVE",
                    f"Slice '{sid}' is {status}; run mac-orch interrupt --run {run_id} --slice {sid} first.",
                )
            busy = self._previous_agent_still_running(sdoc)
            if busy:
                raise EngineError("SLICE_AGENT_STILL_RUNNING", busy)
            targets.append(sid)

        should_merge = plan["auto_merge"] if auto_merge is None else bool(auto_merge)
        if not targets:
            if all(s.get("stage") == "done" for s in slices_map.values()):
                return state
            return self._finish_after_implement(run_id, should_merge)

        def _reset(doc: dict[str, Any]) -> None:
            for sid in targets:
                s_plan = plans[sid]
                sdoc = doc.setdefault("slices", {}).setdefault(sid, {"slice_id": sid})
                for key in ("mode", "driver", "agent_kind", "herdr_session", "branch", "writable_paths", "resources", "gate_cmd"):
                    sdoc.setdefault(key, s_plan[key])
                attempt = {
                    k: sdoc[k]
                    for k in ("stage", "status", "failure_code", "blocker_zh", "turns_used", "pane_id", "updated_at")
                    if sdoc.get(k) not in (None, "")
                }
                sdoc.setdefault("previous_attempts", []).append(attempt)
                sdoc.pop("verified_tree_sha", None)
                sdoc.update(stage="contract", status="pending", failure_code="", blocker_zh="", updated_at=_utc_now())
            doc.update(stage="implement", status="running", blocker_zh="", resumed_at=_utc_now())

        self.store.mutate(run_id, _reset)
        resumed_plans = []
        for sid in targets:
            s_plan = dict(plans[sid])
            if s_plan.get("initial_prompt"):
                s_plan["initial_prompt"] = (
                    "（mac-orch resume：本工作区保留了上次中断前的改动，请先看现状再在其基础上完成。）\n"
                    + str(s_plan["initial_prompt"])
                )
            resumed_plans.append(s_plan)
        self._run_slices(plan, resumed_plans, reuse_workspace=True)
        return self._finish_after_implement(run_id, should_merge)

    def _finish_after_implement(self, run_id: str, should_merge: bool) -> dict[str, Any]:
        post_impl = self.store.load(run_id)
        slice_docs = list(post_impl.get("slices", {}).values())
        for s in slice_docs:
            # Slices that will not reach the merge queue give their port lease back now.
            if s.get("status") in TERMINAL_HALT_STATES | {"waiting_resource"}:
                workspace_isolator.release_port(
                    s.get("port"), run_id=run_id, slice_id=s.get("slice_id"), state_dir=self.state_dir
                )

        if any(s.get("status") == "interrupted" for s in slice_docs) or post_impl.get("status") == "interrupted":
            return self.store.mutate(
                run_id,
                lambda d: d.update(stage="interrupted", status="interrupted", blocker_zh="运行已被中断"),
            )

        failed_slices = [s for s in slice_docs if s.get("status") == "failed"]
        if failed_slices:
            reasons = "；".join(
                f"{s['slice_id']}: {s.get('blocker_zh') or s.get('failure_code')}" for s in failed_slices
            )
            return self.store.mutate(
                run_id,
                lambda d: d.update(stage="failed", status="failed", blocker_zh=reasons),
            )

        blocked_slices = [
            s for s in slice_docs if s.get("status") in {"blocked", "waiting_resource"}
        ]
        if blocked_slices:
            reasons = "；".join(
                f"{s['slice_id']}: {s.get('blocker_zh') or s.get('status')}" for s in blocked_slices
            )
            return self.store.mutate(
                run_id,
                lambda d: d.update(stage="blocked", status="blocked", blocker_zh=reasons),
            )

        if not should_merge:
            return self.store.mutate(
                run_id,
                lambda d: d.update(stage="merge", status="ready_to_merge", blocker_zh="待执行 mac-orch merge"),
            )

        return self.merge_run(run_id)

    def merge_run(self, run_id: str) -> dict[str, Any]:
        """Run deterministic serial `MergeQueue` over all `ready_to_merge` slices of `run_id`."""
        state = self.store.load(run_id)
        slices_map: dict[str, dict[str, Any]] = state.get("slices") or {}
        ready_slices = [
            s for s in slices_map.values() if s.get("stage") == "merge" and s.get("status") == "ready_to_merge"
        ]
        if not ready_slices and all(s.get("stage") == "done" for s in slices_map.values()):
            return state
        if not ready_slices:
            raise EngineError(
                "NO_MERGE_READY_SLICES",
                f"Run {run_id} has no slices in ready_to_merge state (current status={state.get('status')}).",
            )

        self.store.mutate(run_id, lambda d: d.update(stage="merge", status="merging"))
        repo_root = state["repo_root"]
        base_branch = state["base_branch"]

        git_slices = [s for s in ready_slices if s.get("mode") == "git_worktree"]
        non_git_slices = [s for s in ready_slices if s.get("mode") != "git_worktree"]

        for s in non_git_slices:
            sid = s["slice_id"]
            if s.get("spec_path") or s.get("worktree_path"):
                try:
                    self.isolator.cleanup_slice_worktree(s.get("spec_path") or s["worktree_path"])
                except Exception:
                    pass
            self._update_slice_state(run_id, sid, stage="done", status="done", blocker_zh="")

        if git_slices:
            mq = self._open_merge_queue()
            for s in git_slices:
                enq_kwargs = _filter_supported_kwargs(
                    mq.enqueue,
                    {
                        "run_id": run_id,
                        "slice_id": s["slice_id"],
                        "repo_root": repo_root,
                        "branch": s["branch"],
                        "base_branch": base_branch,
                        "gate_cmd": s.get("gate_cmd") or "true",
                        "worktree_path": s["worktree_path"],
                        "cleanup_worktree": True,
                        "verified_tree": s.get("verified_tree_sha") or None,
                        "verified_gate_cmd": s.get("gate_cmd") or None,
                    },
                )
                mq.enqueue(**enq_kwargs)

            pa_kwargs = _filter_supported_kwargs(mq.process_all, {"run_id": run_id})
            try:
                raw_results = mq.process_all(**pa_kwargs)
            finally:
                if hasattr(mq, "remove_integration_worktree"):
                    mq.remove_integration_worktree(repo_root, run_id)
            if isinstance(raw_results, dict):
                result_items = raw_results.get("results") or raw_results.get("items") or []
            elif isinstance(raw_results, list):
                result_items = raw_results
            else:
                result_items = []

            by_slice: dict[str, dict[str, Any]] = {}
            for entry in result_items:
                if isinstance(entry, dict) and entry.get("run_id") in (None, run_id) and entry.get("slice_id"):
                    by_slice[str(entry["slice_id"])] = entry

            for s in git_slices:
                sid = s["slice_id"]
                mres = by_slice.get(sid) or {}
                mstatus = str(mres.get("status") or "").upper()
                if mstatus == "MERGED":
                    merged_sha = mres.get("merged_sha") or mres.get("commit_sha") or mres.get("sha") or ""
                    # Ensure port lease & worktree are cleaned up if MergeQueue didn't already release the port.
                    workspace_isolator.release_port(
                        s.get("port"), run_id=run_id, slice_id=sid, state_dir=self.state_dir
                    )
                    if s.get("worktree_path") and Path(s["worktree_path"]).exists():
                        try:
                            self.isolator.cleanup_slice_worktree(
                                s.get("spec_path") or s["worktree_path"], force=True
                            )
                        except Exception:
                            pass
                    self._update_slice_state(
                        run_id,
                        sid,
                        stage="done",
                        status="done",
                        merged_sha=merged_sha,
                        merge_result=mres,
                        blocker_zh="",
                    )
                elif mstatus in {"CONFLICT_NEEDS_SLICE_FIX", "ESCALATE_HUMAN"}:
                    cfiles = ", ".join(mres.get("conflicted_files") or [])
                    zh = (
                        f"合并冲突待消解 ({cfiles})"
                        if mstatus == "CONFLICT_NEEDS_SLICE_FIX"
                        else f"合并冲突超限需人工裁决 ({cfiles})"
                    )
                    self._update_slice_state(
                        run_id,
                        sid,
                        stage="blocked",
                        status="blocked",
                        failure_code=mstatus,
                        merge_result=mres,
                        blocker_zh=zh,
                    )
                else:
                    workspace_isolator.release_port(
                        s.get("port"), run_id=run_id, slice_id=sid, state_dir=self.state_dir
                    )
                    self._update_slice_state(
                        run_id,
                        sid,
                        stage="failed",
                        status="failed",
                        failure_code=mstatus or "MERGE_FAILED",
                        merge_result=mres,
                        blocker_zh=f"串行合并未通过 ({mstatus or 'UNKNOWN'})",
                    )

        final_doc = self.store.load(run_id)
        final_slices = list((final_doc.get("slices") or {}).values())
        if all(s.get("stage") == "done" for s in final_slices):
            return self.store.mutate(
                run_id,
                lambda d: d.update(stage="done", status="done", blocker_zh=""),
            )
        if any(s.get("status") == "failed" for s in final_slices):
            reasons = "；".join(
                f"{s['slice_id']}: {s.get('blocker_zh') or s.get('failure_code')}"
                for s in final_slices
                if s.get("status") == "failed"
            )
            return self.store.mutate(
                run_id,
                lambda d: d.update(stage="failed", status="failed", blocker_zh=reasons),
            )
        reasons = "；".join(
            f"{s['slice_id']}: {s.get('blocker_zh') or s.get('status')}"
            for s in final_slices
            if s.get("stage") != "done"
        )
        return self.store.mutate(
            run_id,
            lambda d: d.update(stage="blocked", status="blocked", blocker_zh=reasons),
        )

    @staticmethod
    def _disarm_reused_pid(handle: drivers.SliceHandle) -> str:
        """Drop pid/pgid from a STATE-restored handle unless the live process start time still matches."""
        target = handle.pgid or handle.pid
        if not target:
            return "NO_PROCESS"
        expected = str((handle.metadata or {}).get("proc_fingerprint") or "")
        current = drivers.process_fingerprint(target)
        if expected and current == expected:
            return "MATCHED"
        handle.pid = None
        handle.pgid = None
        return "GONE" if not current else ("UNRECORDED_SKIPPED" if not expected else "PID_REUSED_SKIPPED")

    def interrupt_run(self, run_id: str, *, slice_id: str | None = None) -> dict[str, Any]:
        """Deterministically interrupt a single slice or all active slices in `run_id`."""
        state = self.store.load(run_id)
        slices_map: dict[str, dict[str, Any]] = state.get("slices") or {}
        targets = [slice_id] if slice_id else list(slices_map.keys())
        interrupted_slices: list[str] = []

        for sid in targets:
            if sid not in slices_map:
                raise EngineError("SLICE_NOT_FOUND", f"Slice '{sid}' not found in run '{run_id}'.")
            sdoc = slices_map[sid]
            if sdoc.get("stage") in TERMINAL_SLICE_STAGES or sdoc.get("status") in TERMINAL_SLICE_STAGES:
                # Finished slices get no keys or signals; only leftover tickets are settled.
                self._release_slice_resources(sdoc.get("resource_tickets") or [])
                continue

            drv_key = f"{run_id}::{sid}"
            with self._lock:
                drv = self._active_drivers.get(drv_key)
            if drv is None:
                drv = self.driver_factory(
                    {"driver": sdoc.get("driver", "herdr"), "agent_kind": sdoc.get("agent_kind", "codex")}
                )

            receipt: dict[str, Any] = {}
            if isinstance(sdoc.get("handle"), dict):
                handle = drivers.SliceHandle.from_dict(sdoc["handle"])
                receipt["process_identity"] = self._disarm_reused_pid(handle)
                try:
                    receipt["interrupt"] = drv.interrupt_slice(handle, escalate_sigterm=True, grace_sec=1.0)
                except Exception as exc:
                    receipt["interrupt_error"] = str(exc)

            self._release_slice_resources(sdoc.get("resource_tickets") or [])
            self._update_slice_state(
                run_id,
                sid,
                stage="interrupted",
                status="interrupted",
                failure_code="HUMAN_INTERRUPT",
                blocker_zh="人工执行 mac-orch interrupt 中断",
                interrupt_receipt=receipt,
            )
            interrupted_slices.append(sid)

        updated = self.store.mutate(
            run_id,
            lambda d: d.update(
                stage="interrupted" if slice_id is None else d.get("stage", "interrupted"),
                status="interrupted" if slice_id is None else d.get("status", "interrupted"),
                blocker_zh="人工中断已完成" if interrupted_slices else d.get("blocker_zh", ""),
            ),
        )
        return {
            "run_id": run_id,
            "interrupted_slices": interrupted_slices,
            "state": updated,
        }
