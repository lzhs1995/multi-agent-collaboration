#!/usr/bin/env python3
"""Deterministic serial rebase + gate verification + fast-forward merge queue for mac-orch."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import uuid
from typing import Any

try:
    from .workspace_isolator import (
        SLICE_SPEC_FILENAME,
        check_disk_gate,
        checkout_peak_bytes,
        cleanup_slice_worktree,
        default_state_dir,
    )
except ImportError:
    from workspace_isolator import (  # type: ignore[no-redef]
        SLICE_SPEC_FILENAME,
        check_disk_gate,
        checkout_peak_bytes,
        cleanup_slice_worktree,
        default_state_dir,
    )


STATUS_QUEUED = "QUEUED"
STATUS_MERGED = "MERGED"
STATUS_CONFLICT_NEEDS_SLICE_FIX = "CONFLICT_NEEDS_SLICE_FIX"
STATUS_ESCALATE_HUMAN = "ESCALATE_HUMAN"
STATUS_GATE_FAILED = "GATE_FAILED"
STATUS_BASE_WORKTREE_DIRTY = "BASE_WORKTREE_DIRTY"
STATUS_MERGE_ERROR = "MERGE_ERROR"

MAX_SLICE_CONFLICT_RETRIES = 2
_OUTPUT_TAIL_CHARS = 4000
_DIFF_EXCERPT_CHARS = 8000
_THREAD_LOCK = threading.RLock()


class MergeQueueError(RuntimeError):
    """Raised when merge queue arguments or git repository state are invalid."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tail(text: str | None, limit: int = _OUTPUT_TAIL_CHARS) -> str:
    if not text:
        return ""
    return text[-limit:] if len(text) > limit else text


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_EDITOR"] = "true"
    env["EDITOR"] = "true"
    return env


def _run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    check: bool = True,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_git_env(),
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        raise MergeQueueError(
            f"git {' '.join(args)} failed in {cwd} (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _git_common_dir(repo_root: Path) -> Path:
    proc = _run_git(repo_root, ["rev-parse", "--git-common-dir"])
    raw = Path(proc.stdout.strip())
    return (raw if raw.is_absolute() else (repo_root / raw)).resolve()


def _ensure_git_excludes(common_dir: Path, patterns: Sequence[str]) -> None:
    info_dir = common_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    exclude_path = info_dir / "exclude"
    existing = (
        exclude_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if exclude_path.is_file()
        else []
    )
    existing_set = {line.strip() for line in existing}
    additions = [p for p in patterns if p.strip() and p.strip() not in existing_set]
    if not additions:
        return
    with exclude_path.open("a", encoding="utf-8") as handle:
        if existing and not exclude_path.read_text(encoding="utf-8", errors="replace").endswith("\n"):
            handle.write("\n")
        for pat in additions:
            handle.write(f"{pat}\n")


def _worktrees_by_branch(repo_root: Path) -> dict[str, Path]:
    """Parse `git worktree list --porcelain` -> {full_ref_name: worktree_path}."""
    proc = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    mapping: dict[str, Path] = {}
    current_wt: Path | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            current_wt = Path(line[len("worktree ") :].strip()).resolve()
        elif line.startswith("branch ") and current_wt is not None:
            ref_name = line[len("branch ") :].strip()
            mapping[ref_name] = current_wt
        elif not line.strip():
            current_wt = None
    return mapping


def _rebase_in_progress(worktree_path: Path) -> bool:
    for marker in ("rebase-merge", "rebase-apply"):
        probe = _run_git(worktree_path, ["rev-parse", "--git-path", marker], check=False)
        if probe.returncode == 0 and probe.stdout.strip():
            raw = Path(probe.stdout.strip())
            resolved = raw if raw.is_absolute() else (worktree_path / raw)
            if resolved.exists():
                return True
    return False


def _normalize_gate(gate_cmd: str | Sequence[str] | None) -> str | list[str] | None:
    if gate_cmd is None or (isinstance(gate_cmd, str) and not gate_cmd.strip()):
        return None
    if isinstance(gate_cmd, str):
        return gate_cmd
    return [str(part) for part in gate_cmd]


class MergeQueue:
    """Serial rebase + gate verification + fast-forward merge queue backed by merge_queue.json."""

    def __init__(
        self,
        state_dir: str | os.PathLike[str] | None = None,
        *,
        cleanup_merged_worktrees: bool = True,
        default_gate_timeout: float = 300.0,
        enforce_disk_gate: bool = True,
        disk_gate_bin: str | os.PathLike[str] | None = None,
    ) -> None:
        self.enforce_disk_gate = enforce_disk_gate
        self.disk_gate_bin = disk_gate_bin
        self.state_dir = default_state_dir(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.queue_file = self.state_dir / "merge_queue.json"
        self.lock_file = self.state_dir / "merge_queue.lock"
        self.exec_lock_file = self.state_dir / "merge_exec.lock"
        self.cleanup_merged_worktrees = cleanup_merged_worktrees
        self.default_gate_timeout = default_gate_timeout

    def _read_state_unlocked(self) -> dict[str, Any]:
        if not self.queue_file.is_file():
            return {"version": 1, "updated_at": _utc_now_iso(), "items": []}
        try:
            data = json.loads(self.queue_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "updated_at": _utc_now_iso(), "items": []}
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return {"version": 1, "updated_at": _utc_now_iso(), "items": []}
        return data

    def _write_state_unlocked(self, state: dict[str, Any]) -> None:
        state["updated_at"] = _utc_now_iso()
        _atomic_write_json(self.queue_file, state)

    def _mutate_state(self, mutator: Any) -> Any:
        with _THREAD_LOCK:
            with self.lock_file.open("a+", encoding="utf-8") as lock_handle:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
                state = self._read_state_unlocked()
                result = mutator(state)
                self._write_state_unlocked(state)
                return result

    def list_items(self, run_id: str | None = None) -> list[dict[str, Any]]:
        with _THREAD_LOCK:
            with self.lock_file.open("a+", encoding="utf-8") as lock_handle:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_SH)
                state = self._read_state_unlocked()
        items = [dict(item) for item in state.get("items", []) if isinstance(item, dict)]
        if run_id is not None:
            items = [item for item in items if item.get("run_id") == run_id]
        return items

    list_queue = list_items

    def snapshot(self, run_id: str | None = None) -> dict[str, Any]:
        items = self.list_items(run_id=run_id)
        counts: dict[str, int] = {}
        for item in items:
            st = str(item.get("status") or "UNKNOWN")
            counts[st] = counts.get(st, 0) + 1
        return {
            "state_file": str(self.queue_file),
            "total": len(items),
            "counts": counts,
            "items": items,
        }

    def enqueue(
        self,
        run_id: str,
        slice_id: str,
        repo_root: str | os.PathLike[str],
        branch: str,
        base_branch: str = "main",
        gate_cmd: str | Sequence[str] | None = None,
        worktree_path: str | os.PathLike[str] | None = None,
        *,
        cleanup_worktree: bool | None = None,
        cleanup_on_merge: bool | None = None,
        gate_timeout: float | None = None,
        reset_attempts: bool = False,
        verified_tree: str | None = None,
        verified_gate_cmd: str | Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Enqueue or re-enqueue a slice branch for serial rebase, gate check, and fast-forward merge.

        `verified_tree` / `verified_gate_cmd` describe a gate that already passed on exactly that tree
        in this run; if the rebased branch still has that tree, the same gate is not run again.
        """
        resolved_repo = Path(repo_root).expanduser().resolve()
        if not resolved_repo.is_dir():
            raise MergeQueueError(f"Repository root does not exist: {resolved_repo}")

        if worktree_path is not None:
            resolved_wt = str(Path(worktree_path).expanduser().resolve())
        else:
            default_wt = resolved_repo / ".worktrees" / run_id / slice_id
            resolved_wt = str(default_wt.resolve()) if default_wt.exists() else ""

        if cleanup_worktree is not None:
            do_cleanup = bool(cleanup_worktree)
        elif cleanup_on_merge is not None:
            do_cleanup = bool(cleanup_on_merge)
        else:
            do_cleanup = self.cleanup_merged_worktrees

        normalized_gate = _normalize_gate(gate_cmd)
        normalized_verified_gate = _normalize_gate(verified_gate_cmd)
        verified_tree_val = str(verified_tree or "")

        timeout_val = float(
            self.default_gate_timeout if gate_timeout is None else gate_timeout
        )

        def _upsert(state: dict[str, Any]) -> dict[str, Any]:
            now = _utc_now_iso()
            items: list[dict[str, Any]] = state["items"]
            for existing in items:
                if (
                    existing.get("run_id") == run_id
                    and existing.get("slice_id") == slice_id
                    and existing.get("status") != STATUS_MERGED
                ):
                    existing["repo_root"] = str(resolved_repo)
                    existing["branch"] = str(branch)
                    existing["base_branch"] = str(base_branch)
                    existing["gate_cmd"] = normalized_gate
                    if resolved_wt:
                        existing["worktree_path"] = resolved_wt
                    existing["cleanup_worktree"] = do_cleanup
                    existing["gate_timeout"] = timeout_val
                    existing["verified_tree"] = verified_tree_val
                    existing["verified_gate_cmd"] = normalized_verified_gate
                    if reset_attempts:
                        existing["conflict_attempts"] = 0
                    existing["status"] = STATUS_QUEUED
                    existing["updated_at"] = now
                    return dict(existing)

            record: dict[str, Any] = {
                "item_id": f"mq-{uuid.uuid4().hex[:12]}",
                "run_id": str(run_id),
                "slice_id": str(slice_id),
                "repo_root": str(resolved_repo),
                "branch": str(branch),
                "base_branch": str(base_branch),
                "gate_cmd": normalized_gate,
                "worktree_path": resolved_wt,
                "cleanup_worktree": do_cleanup,
                "gate_timeout": timeout_val,
                "verified_tree": verified_tree_val,
                "verified_gate_cmd": normalized_verified_gate,
                "status": STATUS_QUEUED,
                "conflict_attempts": 0,
                "conflicted_files": [],
                "conflict_diff": "",
                "gate_returncode": None,
                "gate_stdout_tail": "",
                "gate_stderr_tail": "",
                "merged_sha": None,
                "enqueued_at": now,
                "updated_at": now,
            }
            items.append(record)
            return dict(record)

        return self._mutate_state(_upsert)

    def requeue(self, run_id: str, slice_id: str, *, reset_attempts: bool = False) -> dict[str, Any]:
        """Mark an existing non-merged queue item back to QUEUED after slice conflict/gate fix."""

        def _mark(state: dict[str, Any]) -> dict[str, Any]:
            for item in state["items"]:
                if (
                    item.get("run_id") == run_id
                    and item.get("slice_id") == slice_id
                    and item.get("status") != STATUS_MERGED
                ):
                    if reset_attempts:
                        item["conflict_attempts"] = 0
                    item["status"] = STATUS_QUEUED
                    item["updated_at"] = _utc_now_iso()
                    return dict(item)
            raise MergeQueueError(f"No pending/failed queue entry found for ({run_id}, {slice_id})")

        return self._mutate_state(_mark)

    def _ensure_integration_worktree(
        self,
        repo_root: Path,
        run_id: str,
        base_branch: str,
    ) -> Path:
        common_dir = _git_common_dir(repo_root)
        _ensure_git_excludes(common_dir, ["/.worktrees/", ".worktrees/", SLICE_SPEC_FILENAME])
        _run_git(repo_root, ["worktree", "prune"], check=False)

        integration_wt = (repo_root / ".worktrees" / run_id / "_integration").resolve()
        integration_wt.parent.mkdir(parents=True, exist_ok=True)
        base_ref_full = f"refs/heads/{base_branch}"
        wt_map = _worktrees_by_branch(repo_root)
        holder = wt_map.get(base_ref_full)

        if integration_wt.exists():
            if _rebase_in_progress(integration_wt):
                _run_git(integration_wt, ["rebase", "--abort"], check=False)
            if holder == integration_wt:
                _run_git(integration_wt, ["reset", "--hard", base_ref_full])
                _run_git(integration_wt, ["-c", "core.excludesFile=", "clean", "-fd"])
            else:
                _run_git(integration_wt, ["checkout", "--detach", "--force", base_ref_full])
                _run_git(integration_wt, ["-c", "core.excludesFile=", "clean", "-fd"])
            return integration_wt

        self._admit_checkout(repo_root, base_ref_full)
        # Always detached: holding refs/heads/<base> here would stop the user from checking it out.
        _run_git(
            repo_root,
            ["worktree", "add", "--detach", str(integration_wt), base_ref_full],
        )
        return integration_wt.resolve()

    def _admit_checkout(self, repo_root: Path, ref: str) -> None:
        if self.enforce_disk_gate:
            check_disk_gate(checkout_peak_bytes(repo_root, ref), disk_gate_bin=self.disk_gate_bin)

    def remove_integration_worktree(self, repo_root: str | os.PathLike[str], run_id: str) -> bool:
        """Remove the orchestrator-owned detached `_integration` checkout of `run_id` (recreated on demand)."""
        root = Path(repo_root).expanduser().resolve()
        integration_wt = (root / ".worktrees" / run_id / "_integration").resolve()
        if not integration_wt.exists():
            return False
        proc = _run_git(root, ["worktree", "remove", "--force", str(integration_wt)], check=False)
        _run_git(root, ["worktree", "prune"], check=False)
        return proc.returncode == 0

    def _ensure_slice_worktree(
        self,
        repo_root: Path,
        run_id: str,
        slice_id: str,
        branch: str,
        configured_wt: str,
    ) -> tuple[Path, bool]:
        """Return (slice_worktree_path, created_ephemeral_wt)."""
        if configured_wt:
            wt = Path(configured_wt).expanduser().resolve()
            if wt.is_dir():
                return wt, False

        wt_map = _worktrees_by_branch(repo_root)
        existing = wt_map.get(f"refs/heads/{branch}")
        if existing is not None and existing.is_dir():
            return existing, False

        ephemeral_wt = (repo_root / ".worktrees" / run_id / f"_slice_{slice_id}").resolve()
        ephemeral_wt.parent.mkdir(parents=True, exist_ok=True)
        if ephemeral_wt.exists():
            _run_git(repo_root, ["worktree", "remove", "--force", str(ephemeral_wt)], check=False)
        self._admit_checkout(repo_root, f"refs/heads/{branch}")
        _run_git(repo_root, ["worktree", "add", str(ephemeral_wt), branch])
        return ephemeral_wt, True

    def _run_gate_command(
        self,
        gate_cmd: str | Sequence[str],
        cwd: Path,
        *,
        run_id: str,
        slice_id: str,
        timeout: float,
    ) -> tuple[int, str, str]:
        env = dict(os.environ)
        env["MAC_ORCH_RUN_ID"] = run_id
        env["MAC_ORCH_SLICE_ID"] = slice_id
        # Do not leak another process's PreToolUse slice spec into gate test subprocesses
        env.pop("MAC_ORCH_SLICE_SPEC", None)

        try:
            if isinstance(gate_cmd, str):
                proc = subprocess.run(
                    gate_cmd,
                    shell=True,
                    cwd=str(cwd),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            else:
                proc = subprocess.run(
                    [str(x) for x in gate_cmd],
                    shell=False,
                    cwd=str(cwd),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            return proc.returncode, proc.stdout or "", proc.stderr or ""
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return 124, out, f"{err}\nGATE_TIMEOUT after {timeout}s".strip()

    def _fast_forward_base(
        self,
        repo_root: Path,
        integration_wt: Path,
        base_branch: str,
        base_sha: str,
        target_sha: str,
    ) -> tuple[bool, str]:
        """Safely fast-forward refs/heads/<base_branch> whether checked out in _integration, repo_root, or nowhere."""
        anc = _run_git(
            repo_root,
            ["merge-base", "--is-ancestor", base_sha, target_sha],
            check=False,
        )
        if anc.returncode != 0:
            return False, f"Non-fast-forward: {base_sha} is not an ancestor of {target_sha}"

        base_ref_full = f"refs/heads/{base_branch}"
        wt_map = _worktrees_by_branch(repo_root)
        holder = wt_map.get(base_ref_full)

        if holder == integration_wt:
            ff = _run_git(integration_wt, ["merge", "--ff-only", target_sha], check=False)
            if ff.returncode != 0:
                return False, ff.stderr.strip() or ff.stdout.strip()
            return True, ""

        if holder is not None:
            # base_branch is checked out in holder (typically repo_root).
            ff = _run_git(holder, ["merge", "--ff-only", target_sha], check=False)
            if ff.returncode != 0:
                return (
                    False,
                    f"Checked-out base branch '{base_branch}' at {holder} could not fast-forward cleanly: {ff.stderr.strip() or ff.stdout.strip()}",
                )
            _run_git(integration_wt, ["checkout", "--detach", "--force", target_sha], check=False)
            return True, ""

        # base_branch is not checked out in any worktree; atomic compare-and-swap update-ref
        cas = _run_git(
            repo_root,
            ["update-ref", base_ref_full, target_sha, base_sha],
            check=False,
        )
        if cas.returncode != 0:
            return False, cas.stderr.strip() or cas.stdout.strip()
        _run_git(integration_wt, ["checkout", "--detach", "--force", target_sha], check=False)
        return True, ""

    def process_next(
        self,
        *,
        run_id: str | None = None,
        cleanup_worktree: bool | None = None,
    ) -> dict[str, Any] | None:
        """Process the next QUEUED slice serially under flock; return item receipt or None if queue is empty."""
        with _THREAD_LOCK:
            with self.exec_lock_file.open("a+", encoding="utf-8") as exec_lock:
                fcntl.flock(exec_lock.fileno(), fcntl.LOCK_EX)

                candidate: dict[str, Any] | None = None
                with self.lock_file.open("a+", encoding="utf-8") as lock_handle:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
                    state = self._read_state_unlocked()
                    for item in state["items"]:
                        if item.get("status") != STATUS_QUEUED:
                            continue
                        if run_id is not None and item.get("run_id") != run_id:
                            continue
                        candidate = dict(item)
                        break

                if candidate is None:
                    return None

                try:
                    result = self._execute_item(candidate, cleanup_override=cleanup_worktree)
                except Exception as exc:  # record the failure instead of leaving the item QUEUED forever
                    result = {"status": STATUS_MERGE_ERROR, "error": f"{type(exc).__name__}: {exc}"[:1200]}

                def _save_outcome(st: dict[str, Any]) -> dict[str, Any]:
                    for entry in st["items"]:
                        if entry.get("item_id") == candidate["item_id"]:
                            entry.update(result)
                            entry["updated_at"] = _utc_now_iso()
                            return dict(entry)
                    return dict(result)

                return self._mutate_state(_save_outcome)

    def _execute_item(
        self,
        item: Mapping[str, Any],
        *,
        cleanup_override: bool | None = None,
    ) -> dict[str, Any]:
        run_id = str(item["run_id"])
        slice_id = str(item["slice_id"])
        repo_root = Path(str(item["repo_root"])).expanduser().resolve()
        branch = str(item["branch"])
        base_branch = str(item["base_branch"])
        gate_cmd = item.get("gate_cmd")
        configured_wt = str(item.get("worktree_path") or "")
        do_cleanup = (
            bool(item.get("cleanup_worktree", self.cleanup_merged_worktrees))
            if cleanup_override is None
            else bool(cleanup_override)
        )
        gate_timeout = float(item.get("gate_timeout") or self.default_gate_timeout)

        base_ref_full = f"refs/heads/{base_branch}"
        base_sha = _run_git(repo_root, ["rev-parse", "--verify", f"{base_ref_full}^{{commit}}"]).stdout.strip()
        integration_wt = self._ensure_integration_worktree(repo_root, run_id, base_branch)

        slice_wt, created_ephemeral = self._ensure_slice_worktree(
            repo_root, run_id, slice_id, branch, configured_wt
        )

        try:
            if _rebase_in_progress(slice_wt):
                _run_git(slice_wt, ["rebase", "--abort"], check=False)

            current_branch = _run_git(
                slice_wt, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False
            ).stdout.strip()
            if current_branch != branch:
                _run_git(slice_wt, ["checkout", branch])

            rebase_proc = _run_git(
                slice_wt,
                ["-c", "commit.gpgsign=false", "rebase", base_ref_full],
                check=False,
            )
            if rebase_proc.returncode != 0:
                unmerged_proc = _run_git(
                    slice_wt,
                    ["diff", "--name-only", "--diff-filter=U"],
                    check=False,
                )
                conflicted_files = sorted(
                    {line.strip() for line in unmerged_proc.stdout.splitlines() if line.strip()}
                )
                diff_proc = _run_git(slice_wt, ["diff"], check=False)
                raw_diff = diff_proc.stdout.strip() or (
                    f"{rebase_proc.stdout}\n{rebase_proc.stderr}".strip()
                )
                conflict_excerpt = raw_diff[:_DIFF_EXCERPT_CHARS]

                # Always abort rebase so the slice worktree stays clean & usable
                if _rebase_in_progress(slice_wt):
                    _run_git(slice_wt, ["rebase", "--abort"], check=False)

                attempts = int(item.get("conflict_attempts") or 0) + 1
                next_status = (
                    STATUS_CONFLICT_NEEDS_SLICE_FIX
                    if attempts <= MAX_SLICE_CONFLICT_RETRIES
                    else STATUS_ESCALATE_HUMAN
                )
                return {
                    "status": next_status,
                    "conflict_attempts": attempts,
                    "conflicted_files": conflicted_files,
                    "conflict_diff": conflict_excerpt,
                }

            # Rebase succeeded; run verification gate inside rebased slice worktree
            gate_reused = False
            if gate_cmd is not None and item.get("verified_tree") and item.get("verified_gate_cmd") == gate_cmd:
                rebased_tree = _run_git(slice_wt, ["rev-parse", "HEAD^{tree}"], check=False).stdout.strip()
                gate_reused = rebased_tree == item["verified_tree"]
            if gate_reused:
                gate_out_tail = f"GATE_REUSED_SAME_TREE {item['verified_tree']}"
                gate_err_tail = ""
            elif gate_cmd is not None:
                rc, out, err = self._run_gate_command(
                    gate_cmd,
                    slice_wt,
                    run_id=run_id,
                    slice_id=slice_id,
                    timeout=gate_timeout,
                )
                if rc != 0:
                    return {
                        "status": STATUS_GATE_FAILED,
                        "gate_returncode": rc,
                        "gate_stdout_tail": _tail(out),
                        "gate_stderr_tail": _tail(err),
                        "stdout_tail": _tail(out),
                        "stderr_tail": _tail(err),
                    }
                gate_out_tail = _tail(out)
                gate_err_tail = _tail(err)
            else:
                gate_out_tail = ""
                gate_err_tail = ""

            rebased_sha = _run_git(slice_wt, ["rev-parse", "HEAD"]).stdout.strip()
            ok_ff, ff_err = self._fast_forward_base(
                repo_root,
                integration_wt,
                base_branch,
                base_sha,
                rebased_sha,
            )
            if not ok_ff:
                return {
                    "status": STATUS_BASE_WORKTREE_DIRTY,
                    "error": ff_err,
                }

            # Base already moved: from here on a cleanup problem is a warning, never a stuck run.
            cleaned = False
            cleanup_warning = ""
            if do_cleanup and not created_ephemeral:
                spec_in_wt = slice_wt / SLICE_SPEC_FILENAME
                try:
                    if spec_in_wt.is_file():
                        cleanup_slice_worktree(spec_in_wt, force=False, state_dir=self.state_dir)
                    else:
                        cleanup_slice_worktree(
                            {
                                "run_id": run_id,
                                "slice_id": slice_id,
                                "mode": "git_worktree",
                                "worktree_path": str(slice_wt),
                                "repo_root": str(repo_root),
                                "branch": branch,
                                "base_ref": base_branch,
                                "writable_paths": ["."],
                                "readonly_contracts": [],
                                "port": 0,
                                "created_at": "",
                                "state_dir": str(self.state_dir),
                            },
                            force=False,
                            state_dir=self.state_dir,
                        )
                    cleaned = True
                except Exception as exc:
                    cleanup_warning = f"{type(exc).__name__}: {exc}"[:600]

            return {
                "status": STATUS_MERGED,
                "merged_sha": rebased_sha,
                "commit_sha": rebased_sha,
                "merged_at": _utc_now_iso(),
                "conflicted_files": [],
                "conflict_diff": "",
                "gate_returncode": 0 if gate_cmd is not None else None,
                "gate_reused": gate_reused,
                "gate_stdout_tail": gate_out_tail,
                "gate_stderr_tail": gate_err_tail,
                "worktree_cleaned": cleaned,
                **({"cleanup_warning": cleanup_warning} if cleanup_warning else {}),
            }
        finally:
            if created_ephemeral and slice_wt.exists():
                _run_git(repo_root, ["worktree", "remove", "--force", str(slice_wt)], check=False)

    def process_all(
        self,
        *,
        run_id: str | None = None,
        cleanup_worktree: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Serially process all currently QUEUED items (for run_id if specified)."""
        results: list[dict[str, Any]] = []
        while True:
            outcome = self.process_next(run_id=run_id, cleanup_worktree=cleanup_worktree)
            if outcome is None:
                break
            results.append(outcome)
        return results
