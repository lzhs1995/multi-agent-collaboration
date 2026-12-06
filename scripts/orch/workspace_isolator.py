#!/usr/bin/env python3
"""Workspace isolator, collision-free port pool, and slice environment builder for mac-orch."""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
from typing import Any


DEFAULT_PEAK_BYTES = 52_428_800  # 50 MB floor for one checkout estimate
ALLOW_MISSING_DISK_GATE_ENV = "MAC_ORCH_ALLOW_MISSING_DISK_GATE"


def default_disk_gate_bin() -> Path:
    return Path(
        os.environ.get("MAC_ORCH_DISK_GATE_BIN")
        or shutil.which("agent-goal-disk")
        or (Path.home() / ".local/bin/agent-goal-disk")
    )


DEFAULT_DISK_GATE_BIN = default_disk_gate_bin()
PORT_POOL_START = 18100
PORT_POOL_END = 18999
SLICE_SPEC_FILENAME = ".orch-slice.json"
CLAUDE_LOCAL_SETTINGS_REL = ".claude/settings.local.json"
WRITE_BOUNDARY_GUARD_PATH = Path(__file__).resolve().with_name("write_boundary_guard.py")
PRETOOL_MATCHER = "Edit|Write|MultiEdit|NotebookEdit|Bash"
LARGE_EMPIRICAL_SUFFIXES = (".dta", ".rds", ".sav", ".pdf")

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_THREAD_LOCK = threading.RLock()


class WorkspaceIsolationError(RuntimeError):
    """Base error for workspace isolation and port lease operations."""


class InsufficientDiskError(WorkspaceIsolationError):
    """Raised when the Mac 40 GB disk admission preflight reports LOW_SPACE."""


class PortExhaustedError(WorkspaceIsolationError):
    """Raised when all candidate ports in the orchestrator pool are leased or busy."""


class DirtyWorktreeError(WorkspaceIsolationError):
    """Raised when attempting to remove a worktree with uncommitted user changes."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_state_dir(state_dir: str | os.PathLike[str] | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser().resolve()
    env_dir = os.environ.get("MAC_ORCH_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".local/state/multi-agent-collaboration/orchestrator").resolve()


def _validate_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or value in {".", ".."} or not _SAFE_ID_RE.fullmatch(value):
        raise WorkspaceIsolationError(f"Invalid {label}: {value!r}")
    return value


@dataclass
class SliceSpec(Mapping[str, Any]):
    """Serializable slice isolation specification (.orch-slice.json)."""

    run_id: str
    slice_id: str
    mode: str
    worktree_path: str
    branch: str
    base_ref: str
    writable_paths: list[str]
    readonly_contracts: list[str]
    port: int
    created_at: str
    repo_root: str = ""
    spec_path: str = ""
    state_dir: str = ""
    shared_readonly_links: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "slice_id": self.slice_id,
            "mode": self.mode,
            "worktree_path": self.worktree_path,
            "branch": self.branch,
            "base_ref": self.base_ref,
            "writable_paths": list(self.writable_paths),
            "readonly_contracts": list(self.readonly_contracts),
            "port": int(self.port),
            "created_at": self.created_at,
            "repo_root": self.repo_root,
            "spec_path": self.spec_path,
            "state_dir": self.state_dir,
            "shared_readonly_links": dict(self.shared_readonly_links),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], *, spec_path: str = "") -> SliceSpec:
        return cls(
            run_id=str(data["run_id"]),
            slice_id=str(data["slice_id"]),
            mode=str(data["mode"]),
            worktree_path=str(data["worktree_path"]),
            branch=str(data.get("branch") or ""),
            base_ref=str(data.get("base_ref") or ""),
            writable_paths=[str(p) for p in data.get("writable_paths", [])],
            readonly_contracts=[str(p) for p in data.get("readonly_contracts", [])],
            port=int(data.get("port") or 0),
            created_at=str(data.get("created_at") or ""),
            repo_root=str(data.get("repo_root") or data.get("worktree_path") or ""),
            spec_path=str(spec_path or data.get("spec_path") or ""),
            state_dir=str(data.get("state_dir") or ""),
            shared_readonly_links={
                str(k): str(v) for k, v in (data.get("shared_readonly_links") or {}).items()
            },
        )

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> SliceSpec:
        resolved = Path(path).expanduser().resolve()
        raw = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise WorkspaceIsolationError(f"Invalid slice spec JSON object at {resolved}")
        return cls.from_dict(raw, spec_path=str(resolved))

    def __getitem__(self, key: str) -> Any:
        data = self.to_dict()
        return data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())


def load_slice_spec(spec: SliceSpec | Mapping[str, Any] | str | os.PathLike[str]) -> SliceSpec:
    if isinstance(spec, SliceSpec):
        return spec
    if isinstance(spec, Mapping):
        return SliceSpec.from_dict(spec)
    path = Path(spec).expanduser().resolve()
    if path.is_dir():
        path = path / SLICE_SPEC_FILENAME
    return SliceSpec.load(path)


def _atomic_write_json(path: Path, payload: Mapping[str, Any], mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def disk_gate_missing_allowed(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(ALLOW_MISSING_DISK_GATE_ENV) or "").strip() == "1"


def checkout_bytes(repo_root: str | os.PathLike[str], ref: str | None = None) -> int:
    """Sum of blob sizes in `ref` (default HEAD): what one more checkout of this tree writes to disk."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-tree", "-r", "-l", "-z", ref or "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return 0
    total = 0
    for entry in proc.stdout.split("\0"):
        meta = entry.split("\t", 1)[0].split()
        if len(meta) == 4 and meta[1] == "blob" and meta[3].isdigit():
            total += int(meta[3])
    return total


def checkout_peak_bytes(repo_root: str | os.PathLike[str], ref: str | None = None, copies: int = 1) -> int:
    return max(DEFAULT_PEAK_BYTES, checkout_bytes(repo_root, ref)) * max(1, int(copies))


def check_disk_gate(
    peak_bytes: int = DEFAULT_PEAK_BYTES,
    *,
    disk_gate_bin: str | os.PathLike[str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Run agent-goal-disk admission preflight when binary exists; raise InsufficientDiskError on LOW_SPACE."""
    if peak_bytes < 0:
        raise ValueError("peak_bytes must be non-negative")
    bin_path = default_disk_gate_bin() if disk_gate_bin is None else Path(disk_gate_bin)
    if not bin_path.is_file() or not os.access(bin_path, os.X_OK):
        # Fail closed: a missing gate must not silently admit writes below the 40 GB floor.
        if disk_gate_missing_allowed():
            return {"status": "SKIPPED_NO_BINARY", "peak_bytes": int(peak_bytes)}
        raise WorkspaceIsolationError(
            f"DISK_GATE_BINARY_MISSING: {bin_path} is not executable; set "
            f"{ALLOW_MISSING_DISK_GATE_ENV}=1 only in isolated tests"
        )

    exec_fn = runner or subprocess.run
    proc = exec_fn(
        [str(bin_path), "--peak-bytes", str(int(peak_bytes))],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=35,
        check=False,
    )
    combined = "\n".join(part for part in (proc.stderr, proc.stdout) if part).strip()
    parsed: dict[str, Any] = {}
    for line in reversed(combined.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                candidate = json.loads(line)
                if isinstance(candidate, dict):
                    parsed = candidate
                    break
            except ValueError:
                continue

    status = str(parsed.get("status") or "")
    if status == "LOW_SPACE" or proc.returncode == 75 or "LOW_SPACE" in combined:
        raise InsufficientDiskError(
            f"Disk floor admission denied (LOW_SPACE) for peak_bytes={peak_bytes}: {combined or proc.returncode}"
        )
    if proc.returncode != 0:
        raise WorkspaceIsolationError(
            f"Disk gate check failed (rc={proc.returncode}): {combined}"
        )
    if not parsed:
        parsed = {"status": "ALLOW", "peak_bytes": int(peak_bytes)}
    return parsed


def _is_port_bindable(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.05)
        try:
            if probe.connect_ex((host, port)) == 0:
                return False
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as binder:
        try:
            binder.bind((host, port))
        except OSError:
            return False
    return True


def _read_ports_registry(ports_file: Path) -> dict[str, dict[str, Any]]:
    if not ports_file.is_file():
        return {}
    try:
        raw = json.loads(ports_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    leases = raw.get("leases", raw)
    if not isinstance(leases, dict):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for key, val in leases.items():
        if isinstance(val, dict):
            cleaned[str(key)] = dict(val)
    return cleaned


def allocate_port(
    run_id: str = "default",
    slice_id: str = "default",
    *,
    state_dir: str | os.PathLike[str] | None = None,
    start: int = PORT_POOL_START,
    end: int = PORT_POOL_END,
    port_probe: Callable[[int], bool] | None = None,
) -> int:
    """Allocate a unique free localhost port in [start, end] under flock on <state_dir>/ports.json."""
    if start > end or start < 1024 or end > 65535:
        raise ValueError(f"Invalid port range: {start}..{end}")
    resolved_state = default_state_dir(state_dir)
    resolved_state.mkdir(parents=True, exist_ok=True)
    lock_path = resolved_state / "ports.lock"
    ports_file = resolved_state / "ports.json"
    probe_fn = port_probe or _is_port_bindable

    with _THREAD_LOCK:
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            leases = _read_ports_registry(ports_file)

            # Reuse existing lease for the exact same (run_id, slice_id) if still bindable.
            for port_str, entry in list(leases.items()):
                if entry.get("run_id") == run_id and entry.get("slice_id") == slice_id:
                    existing_port = int(port_str)
                    if start <= existing_port <= end and probe_fn(existing_port):
                        entry["updated_at"] = _utc_now_iso()
                        _atomic_write_json(ports_file, {"leases": leases})
                        return existing_port
                    leases.pop(port_str, None)

            for candidate in range(start, end + 1):
                key = str(candidate)
                if key in leases:
                    continue
                if not probe_fn(candidate):
                    continue
                leases[key] = {
                    "port": candidate,
                    "run_id": run_id,
                    "slice_id": slice_id,
                    "pid": os.getpid(),
                    "leased_at": _utc_now_iso(),
                }
                _atomic_write_json(ports_file, {"leases": leases})
                return candidate

    raise PortExhaustedError(f"No free ports available in {start}..{end} (state_dir={resolved_state})")


def release_port(
    port: int | None = None,
    *,
    run_id: str | None = None,
    slice_id: str | None = None,
    state_dir: str | os.PathLike[str] | None = None,
) -> bool:
    """Release an active port lease by port number and/or (run_id, slice_id)."""
    resolved_state = default_state_dir(state_dir)
    lock_path = resolved_state / "ports.lock"
    ports_file = resolved_state / "ports.json"
    if not ports_file.exists() and not lock_path.exists():
        return False

    resolved_state.mkdir(parents=True, exist_ok=True)
    removed = False
    with _THREAD_LOCK:
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            leases = _read_ports_registry(ports_file)
            for key in list(leases.keys()):
                entry = leases[key]
                match_port = port is not None and int(key) == int(port)
                match_owner = (
                    run_id is not None
                    and slice_id is not None
                    and entry.get("run_id") == run_id
                    and entry.get("slice_id") == slice_id
                )
                if match_port or match_owner:
                    leases.pop(key, None)
                    removed = True
            if removed:
                _atomic_write_json(ports_file, {"leases": leases})
    return removed


def list_port_leases(*, state_dir: str | os.PathLike[str] | None = None) -> dict[int, dict[str, Any]]:
    resolved_state = default_state_dir(state_dir)
    lock_path = resolved_state / "ports.lock"
    ports_file = resolved_state / "ports.json"
    if not ports_file.is_file():
        return {}
    with _THREAD_LOCK:
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_SH)
            leases = _read_ports_registry(ports_file)
    return {int(k): v for k, v in sorted(leases.items(), key=lambda item: int(item[0]))}


def slice_env(
    spec: SliceSpec | Mapping[str, Any] | str | os.PathLike[str],
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build environment variables for a slice worker process."""
    loaded = load_slice_spec(spec)
    spec_file = loaded.spec_path or str(Path(loaded.worktree_path) / SLICE_SPEC_FILENAME)
    env: dict[str, str] = dict(base_env) if base_env is not None else {}
    env.update(
        {
            "MAC_ORCH_RUN_ID": loaded.run_id,
            "MAC_ORCH_SLICE_ID": loaded.slice_id,
            "MAC_ORCH_SLICE_SPEC": str(Path(spec_file).resolve()),
            "PORT": str(loaded.port),
            "MAC_ORCH_PORT": str(loaded.port),
        }
    )
    return env


def _run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise WorkspaceIsolationError(
            f"git {' '.join(args)} failed in {cwd} (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def _git_common_dir(repo_root: Path) -> Path:
    proc = _run_git(repo_root, ["rev-parse", "--git-common-dir"])
    raw = Path(proc.stdout.strip())
    return (raw if raw.is_absolute() else (repo_root / raw)).resolve()


def _ensure_git_excludes(common_dir: Path, patterns: Sequence[str]) -> None:
    info_dir = common_dir / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    exclude_path = info_dir / "exclude"
    existing_lines: list[str] = []
    if exclude_path.is_file():
        existing_lines = exclude_path.read_text(encoding="utf-8", errors="replace").splitlines()
    existing_set = {line.strip() for line in existing_lines}
    additions = [pat for pat in patterns if pat.strip() and pat.strip() not in existing_set]
    if not additions:
        return
    with exclude_path.open("a", encoding="utf-8") as handle:
        if existing_lines and not exclude_path.read_text(encoding="utf-8", errors="replace").endswith("\n"):
            handle.write("\n")
        for pat in additions:
            handle.write(f"{pat}\n")


def _attach_shared_readonly_links(
    worktree_path: Path,
    repo_root: Path,
    shared_readonly_links: Mapping[str, str],
) -> tuple[dict[str, str], list[str]]:
    """Create zero-copy symlinks inside worktree_path for external/shared readonly datasets."""
    normalized_links: dict[str, str] = {}
    exclude_entries: list[str] = []
    wt_resolved = worktree_path.resolve()

    for raw_link, raw_target in shared_readonly_links.items():
        link_rel_path = Path(raw_link)
        if link_rel_path.is_absolute():
            try:
                link_rel_path = link_rel_path.resolve().relative_to(wt_resolved)
            except ValueError as exc:
                raise WorkspaceIsolationError(
                    f"shared_readonly_links key must be inside worktree ({wt_resolved}): {raw_link!r}"
                ) from exc

        if ".." in link_rel_path.parts or not link_rel_path.parts:
            raise WorkspaceIsolationError(f"Invalid shared_readonly_links relative path: {raw_link!r}")

        target_candidate = Path(raw_target).expanduser()
        target_resolved = (
            target_candidate.resolve()
            if target_candidate.is_absolute()
            else (repo_root / target_candidate).resolve()
        )
        if not target_resolved.exists():
            raise WorkspaceIsolationError(
                f"Shared readonly target does not exist: {target_resolved}"
            )

        dest_path = wt_resolved / link_rel_path
        dest_parent = dest_path.parent.resolve()
        if dest_parent != wt_resolved and not dest_parent.is_relative_to(wt_resolved):
            raise WorkspaceIsolationError(f"Symlink parent escapes worktree: {raw_link!r}")

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if dest_path.is_symlink():
            if dest_path.resolve() != target_resolved:
                dest_path.unlink()
                dest_path.symlink_to(target_resolved)
        elif dest_path.exists():
            raise WorkspaceIsolationError(
                f"Cannot create readonly symlink at existing tracked path: {dest_path}"
            )
        else:
            dest_path.symlink_to(target_resolved)

        rel_posix = link_rel_path.as_posix()
        normalized_links[rel_posix] = str(target_resolved)
        exclude_entries.append(f"/{rel_posix}")
        exclude_entries.append(f"/{rel_posix}/")

    return normalized_links, exclude_entries


def _wire_worktree_pretool_hook(
    worktree_path: Path,
    *,
    guard_script: Path = WRITE_BOUNDARY_GUARD_PATH,
) -> Path:
    """Write `<worktree_path>/.claude/settings.local.json` wiring `PreToolUse` to `write_boundary_guard.py`."""
    settings_path = worktree_path / CLAUDE_LOCAL_SETTINGS_REL
    doc: dict[str, Any] = {}
    if settings_path.is_file():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                doc = loaded
        except (OSError, ValueError):
            doc = {}

    hooks_root = doc.setdefault("hooks", {})
    if not isinstance(hooks_root, dict):
        hooks_root = {}
        doc["hooks"] = hooks_root
    pretool_list = hooks_root.setdefault("PreToolUse", [])
    if not isinstance(pretool_list, list):
        pretool_list = []
        hooks_root["PreToolUse"] = pretool_list

    guard_abs = str(guard_script.resolve())
    cmd_str = f"python3 {shlex.quote(guard_abs)}"
    already_wired = any(
        isinstance(entry, dict)
        and entry.get("matcher") == PRETOOL_MATCHER
        and any(
            isinstance(h, dict) and guard_abs in str(h.get("command") or "")
            for h in (entry.get("hooks") or [])
        )
        for entry in pretool_list
    )
    if not already_wired:
        pretool_list.append(
            {
                "matcher": PRETOOL_MATCHER,
                "hooks": [
                    {
                        "type": "command",
                        "command": cmd_str,
                    }
                ],
            }
        )

    _atomic_write_json(settings_path, doc)
    return settings_path


def create_slice(
    run_id: str,
    slice_id: str,
    repo_root: str | os.PathLike[str],
    *,
    mode: str = "git_worktree",
    base_ref: str | None = None,
    branch: str | None = None,
    writable_paths: Sequence[str] | None = None,
    readonly_contracts: Sequence[str] | None = None,
    shared_readonly_links: Mapping[str, str] | None = None,
    state_dir: str | os.PathLike[str] | None = None,
    enforce_disk_gate: bool = True,
    peak_bytes: int = DEFAULT_PEAK_BYTES,
    disk_gate_bin: str | os.PathLike[str] | None = None,
    port_range: tuple[int, int] = (PORT_POOL_START, PORT_POOL_END),
    port_probe: Callable[[int], bool] | None = None,
    disk_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    wire_pretool_hook: bool = True,
) -> SliceSpec:
    """Create an isolated slice workspace (Mode A: git_worktree, Mode B: shared_dir_whitelist)."""
    _validate_identifier(run_id, "run_id")
    _validate_identifier(slice_id, "slice_id")
    if mode not in {"git_worktree", "shared_dir_whitelist"}:
        raise WorkspaceIsolationError(
            f"Unsupported isolation mode {mode!r}; expected 'git_worktree' or 'shared_dir_whitelist'"
        )

    resolved_root = Path(repo_root).expanduser().resolve()
    if not resolved_root.is_dir():
        raise WorkspaceIsolationError(f"Target root directory does not exist: {resolved_root}")

    if enforce_disk_gate:
        if mode == "git_worktree":
            # A worktree writes the whole tracked tree, so the estimate follows the repo, not a constant.
            peak_bytes = max(int(peak_bytes), checkout_bytes(resolved_root, base_ref))
        check_disk_gate(peak_bytes=peak_bytes, disk_gate_bin=disk_gate_bin, runner=disk_runner)

    resolved_state = default_state_dir(state_dir)
    resolved_state.mkdir(parents=True, exist_ok=True)

    allocated_port = allocate_port(
        run_id=run_id,
        slice_id=slice_id,
        state_dir=resolved_state,
        start=port_range[0],
        end=port_range[1],
        port_probe=port_probe,
    )

    try:
        norm_writable = [str(p) for p in (writable_paths if writable_paths is not None else ["."])]
        norm_readonly = [str(p) for p in (readonly_contracts or [])]
        links_map: dict[str, str] = {}

        if mode == "git_worktree":
            common_dir = _git_common_dir(resolved_root)
            repo_lock_path = common_dir / "mac-orch-worktree.lock"

            with _THREAD_LOCK:
                with repo_lock_path.open("a+", encoding="utf-8") as repo_lock:
                    fcntl.flock(repo_lock.fileno(), fcntl.LOCK_EX)

                    resolved_base = (base_ref or "").strip()
                    if not resolved_base:
                        sym = _run_git(resolved_root, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
                        resolved_base = (
                            sym.stdout.strip()
                            if sym.returncode == 0 and sym.stdout.strip()
                            else _run_git(resolved_root, ["rev-parse", "HEAD"]).stdout.strip()
                        )
                    _run_git(resolved_root, ["rev-parse", "--verify", f"{resolved_base}^{{commit}}"])

                    slice_branch = branch or f"orch/{run_id}/{slice_id}"
                    wt_path = (resolved_root / ".worktrees" / run_id / slice_id).resolve()
                    wt_path.parent.mkdir(parents=True, exist_ok=True)

                    _ensure_git_excludes(
                        common_dir,
                        [
                            "/.worktrees/",
                            ".worktrees/",
                            SLICE_SPEC_FILENAME,
                            f"/{CLAUDE_LOCAL_SETTINGS_REL}",
                            CLAUDE_LOCAL_SETTINGS_REL,
                        ],
                    )

                    if wt_path.exists():
                        raise WorkspaceIsolationError(f"Slice worktree path already exists: {wt_path}")

                    branch_exists = (
                        _run_git(
                            resolved_root,
                            ["show-ref", "--verify", "--quiet", f"refs/heads/{slice_branch}"],
                            check=False,
                        ).returncode
                        == 0
                    )
                    if branch_exists:
                        _run_git(resolved_root, ["worktree", "add", str(wt_path), slice_branch])
                    else:
                        _run_git(
                            resolved_root,
                            ["worktree", "add", "-b", slice_branch, str(wt_path), resolved_base],
                        )

                    wt_resolved = wt_path.resolve()
                    if wire_pretool_hook:
                        _wire_worktree_pretool_hook(wt_resolved)
                    if shared_readonly_links:
                        links_map, link_excludes = _attach_shared_readonly_links(
                            wt_resolved, resolved_root, shared_readonly_links
                        )
                        _ensure_git_excludes(common_dir, link_excludes)
                        for rel_link, abs_target in links_map.items():
                            if rel_link not in norm_readonly:
                                norm_readonly.append(rel_link)
                            if abs_target not in norm_readonly:
                                norm_readonly.append(abs_target)

            spec_file = wt_resolved / SLICE_SPEC_FILENAME
            effective_worktree = wt_resolved
            effective_branch = slice_branch
            effective_base = resolved_base
        else:
            # Mode B: shared_dir_whitelist (non-Git empirical / Word directories)
            if writable_paths is None:
                raise WorkspaceIsolationError(
                    "shared_dir_whitelist mode requires explicit writable_paths"
                )
            effective_worktree = resolved_root
            effective_branch = ""
            effective_base = (base_ref or "").strip()

            if shared_readonly_links:
                links_map, _ = _attach_shared_readonly_links(
                    effective_worktree, resolved_root, shared_readonly_links
                )
                for rel_link, abs_target in links_map.items():
                    if rel_link not in norm_readonly:
                        norm_readonly.append(rel_link)
                    if abs_target not in norm_readonly:
                        norm_readonly.append(abs_target)

            direct_spec = effective_worktree / SLICE_SPEC_FILENAME
            use_state_spec = False
            if direct_spec.is_file():
                try:
                    existing_spec = json.loads(direct_spec.read_text(encoding="utf-8"))
                    if (
                        existing_spec.get("run_id") != run_id
                        or existing_spec.get("slice_id") != slice_id
                    ):
                        use_state_spec = True
                except (OSError, ValueError):
                    use_state_spec = True

            if use_state_spec:
                spec_file = resolved_state / "slices" / run_id / slice_id / SLICE_SPEC_FILENAME
            else:
                spec_file = direct_spec

        created_at = _utc_now_iso()
        spec = SliceSpec(
            run_id=run_id,
            slice_id=slice_id,
            mode=mode,
            worktree_path=str(effective_worktree),
            branch=effective_branch,
            base_ref=effective_base,
            writable_paths=norm_writable,
            readonly_contracts=norm_readonly,
            port=allocated_port,
            created_at=created_at,
            repo_root=str(resolved_root),
            spec_path=str(spec_file.resolve()),
            state_dir=str(resolved_state),
            shared_readonly_links=links_map,
        )
        _atomic_write_json(Path(spec.spec_path), spec.to_dict())
        # Keep a backup copy in state_dir for orchestrator inspection even after worktree cleanup.
        state_copy = resolved_state / "slices" / run_id / f"{slice_id}.orch-slice.json"
        if state_copy.resolve() != Path(spec.spec_path).resolve():
            _atomic_write_json(state_copy, spec.to_dict())
        return spec
    except Exception:
        release_port(allocated_port, run_id=run_id, slice_id=slice_id, state_dir=resolved_state)
        raise


isolate_slice = create_slice


def _managed_paths_for_spec(loaded: SliceSpec) -> set[str]:
    managed = {SLICE_SPEC_FILENAME, CLAUDE_LOCAL_SETTINGS_REL}
    for rel_link in loaded.shared_readonly_links:
        clean = rel_link.strip("/")
        if clean:
            managed.add(clean)
    return managed


def _dirty_worktree_entries(wt_path: Path, managed_rel_paths: set[str]) -> list[str]:
    proc = _run_git(
        wt_path,
        ["-c", "core.excludesFile=", "status", "--porcelain", "--untracked-files=normal"],
    )
    dirty: list[str] = []
    for raw_line in proc.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        entry_path = raw_line[3:].strip()
        if " -> " in entry_path:
            entry_path = entry_path.split(" -> ", 1)[1].strip()
        entry_clean = entry_path.strip('"').rstrip("/")
        if entry_clean in managed_rel_paths:
            continue
        if any(entry_clean.startswith(f"{prefix}/") for prefix in managed_rel_paths):
            continue
        dirty.append(raw_line)
    return dirty


def cleanup_slice_worktree(
    spec: SliceSpec | Mapping[str, Any] | str | os.PathLike[str],
    force: bool = False,
    *,
    delete_branch: bool = False,
    state_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Safely remove a slice git worktree (unless dirty without force=True) and release its port lease."""
    if isinstance(spec, (str, os.PathLike)):
        candidate_path = Path(spec).expanduser().resolve()
        spec_candidate = (
            candidate_path / SLICE_SPEC_FILENAME if candidate_path.is_dir() else candidate_path
        )
        if not spec_candidate.is_file():
            # Worktree already removed earlier; idempotent success.
            return {
                "cleaned": True,
                "already_absent": True,
                "worktree_path": str(candidate_path),
                "port_released": False,
            }
    loaded = load_slice_spec(spec)
    effective_state = default_state_dir(state_dir or loaded.state_dir or None)
    wt_path = Path(loaded.worktree_path).expanduser().resolve()
    repo_root = Path(loaded.repo_root or loaded.worktree_path).expanduser().resolve()
    already_absent = False

    if loaded.mode == "git_worktree":
        if wt_path.exists():
            managed = _managed_paths_for_spec(loaded)
            dirty = _dirty_worktree_entries(wt_path, managed)
            if dirty and not force:
                raise DirtyWorktreeError(
                    f"Refusing to remove dirty slice worktree {wt_path} without force=True: {dirty[:5]}"
                )

            # Unlink orchestrator-managed symlinks and spec file before git worktree remove.
            for rel_link in loaded.shared_readonly_links:
                link_file = wt_path / rel_link
                if link_file.is_symlink():
                    link_file.unlink(missing_ok=True)
            spec_in_wt = wt_path / SLICE_SPEC_FILENAME
            if spec_in_wt.is_file():
                spec_in_wt.unlink(missing_ok=True)
            local_settings = wt_path / CLAUDE_LOCAL_SETTINGS_REL
            if local_settings.is_file():
                local_settings.unlink(missing_ok=True)
            claude_dir = wt_path / ".claude"
            if claude_dir.is_dir():
                try:
                    claude_dir.rmdir()
                except OSError:
                    pass

            common_dir = _git_common_dir(repo_root)
            repo_lock_path = common_dir / "mac-orch-worktree.lock"
            with _THREAD_LOCK:
                with repo_lock_path.open("a+", encoding="utf-8") as repo_lock:
                    fcntl.flock(repo_lock.fileno(), fcntl.LOCK_EX)
                    remove_args = ["worktree", "remove"]
                    if force:
                        remove_args.append("--force")
                    remove_args.append(str(wt_path))
                    _run_git(repo_root, remove_args)
                    _run_git(repo_root, ["worktree", "prune"], check=False)
                    if delete_branch and loaded.branch:
                        flag = "-D" if force else "-d"
                        _run_git(repo_root, ["branch", flag, loaded.branch], check=False)

            # Prune empty run worktree parent directory if empty.
            run_wt_parent = wt_path.parent
            if run_wt_parent.is_dir() and run_wt_parent.name == loaded.run_id:
                try:
                    run_wt_parent.rmdir()
                except OSError:
                    pass
        else:
            already_absent = True
    else:
        # Mode B: never delete the shared user directory; only unlink owned spec/symlinks.
        for rel_link in loaded.shared_readonly_links:
            link_file = wt_path / rel_link
            if link_file.is_symlink():
                link_file.unlink(missing_ok=True)
        if loaded.spec_path:
            spec_file = Path(loaded.spec_path)
            if spec_file.is_file():
                try:
                    current = json.loads(spec_file.read_text(encoding="utf-8"))
                    if (
                        current.get("run_id") == loaded.run_id
                        and current.get("slice_id") == loaded.slice_id
                    ):
                        spec_file.unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass

    port_released = release_port(
        loaded.port if loaded.port else None,
        run_id=loaded.run_id,
        slice_id=loaded.slice_id,
        state_dir=effective_state,
    )
    return {
        "cleaned": True,
        "already_absent": already_absent,
        "run_id": loaded.run_id,
        "slice_id": loaded.slice_id,
        "mode": loaded.mode,
        "worktree_path": str(wt_path),
        "port_released": port_released,
    }


class WorkspaceIsolator:
    """High-level isolator manager bound to an orchestrator state directory."""

    def __init__(
        self,
        state_dir: str | os.PathLike[str] | None = None,
        *,
        enforce_disk_gate: bool = True,
        peak_bytes: int = DEFAULT_PEAK_BYTES,
        disk_gate_bin: str | os.PathLike[str] | None = None,
        port_range: tuple[int, int] = (PORT_POOL_START, PORT_POOL_END),
    ) -> None:
        self.state_dir = default_state_dir(state_dir)
        self.enforce_disk_gate = enforce_disk_gate
        self.peak_bytes = peak_bytes
        self.disk_gate_bin = default_disk_gate_bin() if disk_gate_bin is None else Path(disk_gate_bin)
        self.port_range = port_range

    def create_slice(
        self,
        run_id: str,
        slice_id: str,
        repo_root: str | os.PathLike[str],
        *,
        mode: str = "git_worktree",
        base_ref: str | None = None,
        branch: str | None = None,
        writable_paths: Sequence[str] | None = None,
        readonly_contracts: Sequence[str] | None = None,
        shared_readonly_links: Mapping[str, str] | None = None,
        enforce_disk_gate: bool | None = None,
        peak_bytes: int | None = None,
        wire_pretool_hook: bool = True,
    ) -> SliceSpec:
        return create_slice(
            run_id=run_id,
            slice_id=slice_id,
            repo_root=repo_root,
            mode=mode,
            base_ref=base_ref,
            branch=branch,
            writable_paths=writable_paths,
            readonly_contracts=readonly_contracts,
            shared_readonly_links=shared_readonly_links,
            state_dir=self.state_dir,
            enforce_disk_gate=self.enforce_disk_gate if enforce_disk_gate is None else enforce_disk_gate,
            peak_bytes=self.peak_bytes if peak_bytes is None else peak_bytes,
            disk_gate_bin=self.disk_gate_bin,
            port_range=self.port_range,
            wire_pretool_hook=wire_pretool_hook,
        )

    isolate_slice = create_slice

    def allocate_port(self, run_id: str, slice_id: str) -> int:
        return allocate_port(
            run_id=run_id,
            slice_id=slice_id,
            state_dir=self.state_dir,
            start=self.port_range[0],
            end=self.port_range[1],
        )

    def release_port(
        self,
        port: int | None = None,
        *,
        run_id: str | None = None,
        slice_id: str | None = None,
    ) -> bool:
        return release_port(port, run_id=run_id, slice_id=slice_id, state_dir=self.state_dir)

    def list_port_leases(self) -> dict[int, dict[str, Any]]:
        return list_port_leases(state_dir=self.state_dir)

    @staticmethod
    def slice_env(
        spec: SliceSpec | Mapping[str, Any] | str | os.PathLike[str],
        base_env: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        return slice_env(spec, base_env=base_env)

    def cleanup_slice_worktree(
        self,
        spec: SliceSpec | Mapping[str, Any] | str | os.PathLike[str],
        force: bool = False,
        *,
        delete_branch: bool = False,
    ) -> dict[str, Any]:
        return cleanup_slice_worktree(
            spec,
            force=force,
            delete_branch=delete_branch,
            state_dir=self.state_dir,
        )
