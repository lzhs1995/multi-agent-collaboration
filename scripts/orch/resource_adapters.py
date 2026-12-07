#!/usr/bin/env python3
"""Deterministic, read-only runtime health and idle probes for shared resources.

Covers the four shared runtime resource families managed by ``mac-orch`` v0.6.0:
- ``stata-workbench:<port>`` (default ``17485``)
- ``rstudio-clauder:<session>`` (default ``default``)
- ``word-zotero``
- ``tcp-port:<port>``

All probes are strictly read-only and non-intrusive: they never launch VS Code,
Stata, RStudio, or Microsoft Word, never steal window focus, and never execute
destructive AppleScript.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any, Callable
import urllib.error
import urllib.request

GLOBAL_RESOURCE_ROOT = (
    Path.home() / ".local/state/multi-agent-collaboration/resources"
)
DEFAULT_WORD_LOCK_PATH = Path.home() / ".cache/wordrev/word-automation.lock"
DEFAULT_CLAUDER_STATE_DIR = Path.home() / ".local/state/clauder"
WORD_SIX_ZERO_REQUIREMENTS: dict[str, Any] = {
    "documents": 0,
    "windows": 0,
    "modal": False,
    "zotero_current_doc": False,
    "zotero_current_window": False,
    "pending": False,
}


def _probe_flock_nonblocking(lock_path: Path) -> tuple[bool, str]:
    """Return (is_free, reason) read-only without creating files or mutating mtimes."""
    if not lock_path.exists():
        return True, "LOCK_FILE_ABSENT"
    try:
        with lock_path.open("rb") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False, f"OS_LOCK_HELD:{lock_path}"
            finally:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
        return True, "OS_LOCK_FREE"
    except PermissionError:
        return False, f"OS_LOCK_PERMISSION_DENIED:{lock_path}"
    except OSError as exc:
        return False, f"OS_LOCK_ERROR:{exc}"


def _parse_port(raw: str, default: int | None = None) -> int:
    text = str(raw or "").strip()
    if not text and default is not None:
        return default
    port = int(text)
    if not (1 <= port <= 65535):
        raise ValueError(f"INVALID_PORT:{raw}")
    return port


def probe_stata_workbench(
    port: int = 17485,
    *,
    stata_workbench_repo: str | Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: float = 2.5,
) -> dict[str, Any]:
    """Read-only probe for ``stata-workbench:<port>``.

    Never starts VS Code or Stata. Checks ``verified_workbench.py --status`` when
    ``STATA_WORKBENCH_REPO`` is configured, falling back to a direct loopback
    socket/HTTP status check bypassing proxies.
    """
    port = _parse_port(str(port), 17485)
    resource = f"stata-workbench:{port}"
    repo_raw = stata_workbench_repo if stata_workbench_repo is not None else os.environ.get("STATA_WORKBENCH_REPO", "")
    if repo_raw:
        repo_path = Path(repo_raw).expanduser()
        verified_script = repo_path / "tools" / "verified_workbench.py"
        if verified_script.is_file():
            env = dict(os.environ)
            env["STATA_WORKBENCH_PORT"] = str(port)
            try:
                proc = runner(
                    [sys.executable, "-B", str(verified_script), "--status"],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                    env=env,
                )
            except subprocess.TimeoutExpired:
                return {
                    "resource": resource,
                    "family": "stata-workbench",
                    "state": "BUSY",
                    "idle": False,
                    "safe_to_reclaim": False,
                    "reason": "VERIFIED_WORKBENCH_STATUS_TIMEOUT",
                    "details": {"port": port, "source": str(verified_script)},
                }
            except OSError as exc:
                return {
                    "resource": resource,
                    "family": "stata-workbench",
                    "state": "UNKNOWN",
                    "idle": False,
                    "safe_to_reclaim": False,
                    "reason": f"VERIFIED_WORKBENCH_EXEC_ERROR:{exc}",
                    "details": {"port": port},
                }

            payload: dict[str, Any] = {}
            stdout = (proc.stdout or "").strip()
            if stdout:
                for line in reversed(stdout.splitlines()):
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            parsed = json.loads(line)
                            if isinstance(parsed, dict):
                                payload = parsed
                                break
                        except json.JSONDecodeError:
                            pass
            raw_state = str(
                payload.get("state")
                or payload.get("sessionState")
                or payload.get("status")
                or payload.get("verdict")
                or ""
            ).upper()
            is_busy = bool(
                payload.get("busy") is True
                or payload.get("inFlight") is True
                or payload.get("in_flight") is True
                or any(tok in raw_state for tok in ("BUSY", "RUNNING", "IN_FLIGHT", "EXECUTING"))
            )
            if is_busy:
                return {
                    "resource": resource,
                    "family": "stata-workbench",
                    "state": "BUSY",
                    "idle": False,
                    "safe_to_reclaim": False,
                    "reason": "VERIFIED_WORKBENCH_BUSY",
                    "details": {"port": port, "payload": payload, "returncode": proc.returncode},
                }
            is_idle = bool(
                payload.get("busy") is False
                or any(tok in raw_state for tok in ("IDLE", "READY", "PASS", "OK", "NOT_FOUND", "OFFLINE", "STOPPED"))
                or (proc.returncode == 0 and not is_busy)
            )
            if is_idle:
                return {
                    "resource": resource,
                    "family": "stata-workbench",
                    "state": "IDLE",
                    "idle": True,
                    "safe_to_reclaim": True,
                    "reason": "VERIFIED_WORKBENCH_IDLE",
                    "details": {"port": port, "payload": payload, "returncode": proc.returncode},
                }
            return {
                "resource": resource,
                "family": "stata-workbench",
                "state": "UNKNOWN",
                "idle": False,
                "safe_to_reclaim": False,
                "reason": "VERIFIED_WORKBENCH_UNCLASSIFIED",
                "details": {"port": port, "payload": payload, "returncode": proc.returncode},
            }

    # Direct loopback probe (never routed through HTTP_PROXY).
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.35):
            pass
    except ConnectionRefusedError:
        return {
            "resource": resource,
            "family": "stata-workbench",
            "state": "IDLE",
            "idle": True,
            "safe_to_reclaim": True,
            "reason": "BRIDGE_PORT_NOT_LISTENING",
            "details": {"port": port, "listening": False},
        }
    except PermissionError as exc:
        return {
            "resource": resource,
            "family": "stata-workbench",
            "state": "UNKNOWN",
            "idle": False,
            "safe_to_reclaim": False,
            "reason": f"SANDBOX_TCP_BLOCKED:{exc}",
            "details": {"port": port},
        }
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            return {
                "resource": resource,
                "family": "stata-workbench",
                "state": "UNKNOWN",
                "idle": False,
                "safe_to_reclaim": False,
                "reason": f"SANDBOX_TCP_BLOCKED:{exc}",
                "details": {"port": port},
            }
        return {
            "resource": resource,
            "family": "stata-workbench",
            "state": "IDLE",
            "idle": True,
            "safe_to_reclaim": True,
            "reason": f"BRIDGE_UNREACHABLE:{exc}",
            "details": {"port": port, "listening": False},
        }

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}/status", method="GET")
    try:
        with opener.open(req, timeout=0.6) as resp:
            body = resp.read(32768).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        # 401/404 rapid HTTP reply proves the single-threaded event loop is responsive and not wedged in Stata I/O.
        return {
            "resource": resource,
            "family": "stata-workbench",
            "state": "IDLE",
            "idle": True,
            "safe_to_reclaim": True,
            "reason": f"BRIDGE_HTTP_{exc.code}_RESPONSIVE",
            "details": {"port": port, "listening": True, "http_status": exc.code},
        }
    except (TimeoutError, socket.timeout, urllib.error.URLError) as exc:
        reason_obj = getattr(exc, "reason", exc)
        if isinstance(reason_obj, (TimeoutError, socket.timeout)):
            return {
                "resource": resource,
                "family": "stata-workbench",
                "state": "BUSY",
                "idle": False,
                "safe_to_reclaim": False,
                "reason": "BRIDGE_HTTP_TIMEOUT_IN_FLIGHT",
                "details": {"port": port, "listening": True},
            }
        return {
            "resource": resource,
            "family": "stata-workbench",
            "state": "UNKNOWN",
            "idle": False,
            "safe_to_reclaim": False,
            "reason": f"BRIDGE_HTTP_ERROR:{exc}",
            "details": {"port": port, "listening": True},
        }

    payload = {}
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            payload = parsed
    except json.JSONDecodeError:
        pass
    state_str = str(payload.get("state") or payload.get("status") or "").upper()
    busy = bool(
        payload.get("busy") is True
        or payload.get("inFlight") is True
        or payload.get("in_flight") is True
        or state_str in {"BUSY", "RUNNING", "IN_FLIGHT", "EXECUTING"}
    )
    return {
        "resource": resource,
        "family": "stata-workbench",
        "state": "BUSY" if busy else "IDLE",
        "idle": not busy,
        "safe_to_reclaim": not busy,
        "reason": "BRIDGE_REPORTED_BUSY" if busy else "BRIDGE_REPORTED_IDLE",
        "details": {"port": port, "listening": True, "payload": payload},
    }


def probe_rstudio_clauder(
    session: str = "default",
    *,
    state_dir: str | Path | None = None,
    probe_callback: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read-only probe for ``rstudio-clauder:<session>``.

    Never restarts RStudio. Serializes foreground synchronous R console turns
    while explicitly permitting registered async background ``job_id``s to stay
    alive across turns.
    """
    session = (session or "default").strip() or "default"
    resource = f"rstudio-clauder:{session}"
    if probe_callback is not None:
        custom = dict(probe_callback(session))
        fg_busy = bool(
            custom.get("foreground_busy")
            or custom.get("sync_in_flight")
            or str(custom.get("state", "")).upper() == "BUSY"
        )
        async_jobs = list(custom.get("async_job_ids") or custom.get("async_jobs") or [])
        return {
            "resource": resource,
            "family": "rstudio-clauder",
            "state": "BUSY" if fg_busy else "IDLE",
            "idle": not fg_busy,
            "safe_to_reclaim": not fg_busy,
            "reason": custom.get("reason") or ("FOREGROUND_CONSOLE_BUSY" if fg_busy else (
                "IDLE_WITH_ASYNC_JOBS" if async_jobs else "SESSION_IDLE"
            )),
            "details": {"session": session, "async_job_ids": async_jobs, **custom},
        }

    base_dir = Path(
        state_dir
        if state_dir is not None
        else os.environ.get("CLAUDER_STATE_DIR", DEFAULT_CLAUDER_STATE_DIR)
    ).expanduser()

    lock_candidates = [
        base_dir / f"{session}.lock",
        base_dir / "sessions" / f"{session}.lock",
    ]
    for lock_file in lock_candidates:
        is_free, lock_reason = _probe_flock_nonblocking(lock_file)
        if not is_free:
            return {
                "resource": resource,
                "family": "rstudio-clauder",
                "state": "BUSY",
                "idle": False,
                "safe_to_reclaim": False,
                "reason": f"FOREGROUND_SESSION_LOCK_BUSY:{lock_reason}",
                "details": {"session": session, "lock_path": str(lock_file)},
            }

    state_candidates = [
        base_dir / f"{session}.json",
        base_dir / "sessions" / f"{session}.json",
    ]
    async_job_ids: list[str] = []
    for state_file in state_candidates:
        if not state_file.is_file():
            continue
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "resource": resource,
                "family": "rstudio-clauder",
                "state": "UNKNOWN",
                "idle": False,
                "safe_to_reclaim": False,
                "reason": f"SESSION_STATE_UNREADABLE:{exc}",
                "details": {"session": session, "state_file": str(state_file)},
            }
        if not isinstance(data, dict):
            continue
        raw_jobs = data.get("async_job_ids") or data.get("async_jobs") or data.get("background_jobs") or []
        if isinstance(raw_jobs, dict):
            async_job_ids = [str(k) for k in raw_jobs.keys()]
        elif isinstance(raw_jobs, list):
            async_job_ids = [str(x) for x in raw_jobs]

        fg_busy = bool(
            data.get("foreground_busy") is True
            or data.get("sync_in_flight") is True
            or str(data.get("console_state") or "").upper() in {"BUSY", "RUNNING", "SYNC_IN_FLIGHT"}
        )
        fg_pid = data.get("foreground_pid")
        if fg_busy and isinstance(fg_pid, int) and fg_pid > 0:
            try:
                os.kill(fg_pid, 0)
            except ProcessLookupError:
                fg_busy = False
            except PermissionError:
                fg_busy = True
        if fg_busy:
            return {
                "resource": resource,
                "family": "rstudio-clauder",
                "state": "BUSY",
                "idle": False,
                "safe_to_reclaim": False,
                "reason": "FOREGROUND_CONSOLE_BUSY",
                "details": {
                    "session": session,
                    "state_file": str(state_file),
                    "async_job_ids": async_job_ids,
                },
            }
        return {
            "resource": resource,
            "family": "rstudio-clauder",
            "state": "IDLE",
            "idle": True,
            "safe_to_reclaim": True,
            "reason": "IDLE_WITH_ASYNC_JOBS" if async_job_ids else "SESSION_IDLE",
            "details": {
                "session": session,
                "state_file": str(state_file),
                "async_job_ids": async_job_ids,
            },
        }

    return {
        "resource": resource,
        "family": "rstudio-clauder",
        "state": "IDLE",
        "idle": True,
        "safe_to_reclaim": True,
        "reason": "NO_ACTIVE_FOREGROUND_SESSION_LOCK",
        "details": {"session": session, "state_dir": str(base_dir), "async_job_ids": async_job_ids},
    }


def probe_word_zotero(
    *,
    word_lock_path: str | Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Read-only probe for ``word-zotero``.

    Checks ``word-automation.lock`` with non-blocking ``flock``, checks for any
    ``word-automation.pending.json`` marker, and runs read-only ``pgrep -x
    "Microsoft Word"`` + ``lsof`` open-document check without touching UI focus
    or running AppleScript.
    """
    lock_path = Path(word_lock_path).expanduser() if word_lock_path is not None else DEFAULT_WORD_LOCK_PATH
    is_free, lock_reason = _probe_flock_nonblocking(lock_path)
    if not is_free:
        return {
            "resource": "word-zotero",
            "family": "word-zotero",
            "state": "BUSY",
            "idle": False,
            "safe_to_reclaim": False,
            "reason": f"WORD_AUTOMATION_LOCK_BUSY:{lock_reason}",
            "details": {"lock_path": str(lock_path)},
        }

    pending_path = lock_path.with_name("word-automation.pending.json")
    if pending_path.exists():
        return {
            "resource": "word-zotero",
            "family": "word-zotero",
            "state": "BUSY",
            "idle": False,
            "safe_to_reclaim": False,
            "reason": "WORD_AUTOMATION_PENDING_MARKER_EXISTS",
            "details": {"lock_path": str(lock_path), "pending_path": str(pending_path)},
        }

    try:
        pgrep = runner(
            ["/usr/bin/pgrep", "-x", "Microsoft Word"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "resource": "word-zotero",
            "family": "word-zotero",
            "state": "UNKNOWN",
            "idle": False,
            "safe_to_reclaim": False,
            "reason": f"WORD_PGREP_FAILED:{exc}",
            "details": {"lock_path": str(lock_path)},
        }

    if pgrep.returncode != 0 or not (pgrep.stdout or "").strip():
        return {
            "resource": "word-zotero",
            "family": "word-zotero",
            "state": "IDLE",
            "idle": True,
            "safe_to_reclaim": True,
            "reason": "WORD_NOT_RUNNING_AND_LOCK_FREE",
            "details": {"lock_path": str(lock_path), "word_running": False, "word_pids": []},
        }

    pids = [line.strip() for line in pgrep.stdout.splitlines() if line.strip().isdigit()]
    open_docs: list[str] = []
    if pids and Path("/usr/sbin/lsof").is_file():
        try:
            lsof_proc = runner(
                ["/usr/sbin/lsof", "-Fn", "-a", "-p", ",".join(pids)],
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
            )
            if lsof_proc.returncode == 0 and lsof_proc.stdout:
                doc_exts = (".docx", ".docm", ".dotx", ".doc", ".asd")
                for line in lsof_proc.stdout.splitlines():
                    if not line.startswith("n/"):
                        continue
                    candidate = line[1:]
                    lower = candidate.lower()
                    # Ignore Microsoft Word app bundle internal templates/resources
                    if "/applications/microsoft word.app/" in lower:
                        continue
                    if lower.endswith(doc_exts):
                        open_docs.append(candidate)
        except (OSError, subprocess.TimeoutExpired):
            return {
                "resource": "word-zotero",
                "family": "word-zotero",
                "state": "UNKNOWN",
                "idle": False,
                "safe_to_reclaim": False,
                "reason": "WORD_OPEN_DOC_INSPECTION_FAILED",
                "details": {"lock_path": str(lock_path), "word_running": True, "word_pids": pids},
            }

    if open_docs:
        return {
            "resource": "word-zotero",
            "family": "word-zotero",
            "state": "BUSY",
            "idle": False,
            "safe_to_reclaim": False,
            "reason": "WORD_OPEN_DOCUMENTS_PRESENT",
            "details": {
                "lock_path": str(lock_path),
                "word_running": True,
                "word_pids": pids,
                "open_documents": sorted(set(open_docs)),
            },
        }

    return {
        "resource": "word-zotero",
        "family": "word-zotero",
        "state": "IDLE",
        "idle": True,
        "safe_to_reclaim": True,
        "reason": "WORD_RUNNING_IDLE_NO_OPEN_DOCS",
        "details": {"lock_path": str(lock_path), "word_running": True, "word_pids": pids, "open_documents": []},
    }


def probe_tcp_port(port: int) -> dict[str, Any]:
    """Check whether ``127.0.0.1:<port>`` is currently unbound and bindable."""
    port = _parse_port(str(port))
    resource = f"tcp-port:{port}"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe_conn:
            probe_conn.settimeout(0.25)
            if probe_conn.connect_ex(("127.0.0.1", port)) == 0:
                return {
                    "resource": resource,
                    "family": "tcp-port",
                    "state": "BUSY",
                    "idle": False,
                    "bindable": False,
                    "safe_to_reclaim": False,
                    "reason": "TCP_PORT_LISTENING",
                    "details": {"host": "127.0.0.1", "port": port},
                }
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as bind_sock:
            bind_sock.bind(("127.0.0.1", port))
        return {
            "resource": resource,
            "family": "tcp-port",
            "state": "IDLE",
            "idle": True,
            "bindable": True,
            "safe_to_reclaim": True,
            "reason": "TCP_PORT_BINDABLE",
            "details": {"host": "127.0.0.1", "port": port},
        }
    except PermissionError as exc:
        return {
            "resource": resource,
            "family": "tcp-port",
            "state": "UNKNOWN",
            "idle": False,
            "bindable": False,
            "safe_to_reclaim": False,
            "reason": f"SANDBOX_BIND_BLOCKED:{exc}",
            "details": {"host": "127.0.0.1", "port": port},
        }
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            return {
                "resource": resource,
                "family": "tcp-port",
                "state": "UNKNOWN",
                "idle": False,
                "bindable": False,
                "safe_to_reclaim": False,
                "reason": f"SANDBOX_BIND_BLOCKED:{exc}",
                "details": {"host": "127.0.0.1", "port": port},
            }
        return {
            "resource": resource,
            "family": "tcp-port",
            "state": "BUSY",
            "idle": False,
            "bindable": False,
            "safe_to_reclaim": False,
            "reason": f"TCP_PORT_NOT_BINDABLE:{exc}",
            "details": {"host": "127.0.0.1", "port": port},
        }


def probe_cmux_surface_uuid(
    surface_uuid: str,
    *,
    cmux_bin: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: float = 2.5,
) -> dict[str, Any]:
    """Read-only cmux surface lookup using ``--id-format uuids``.

    Note: ``cmux tree --json`` omits UUIDs unless ``--id-format uuids`` (or
    ``both``) is passed, and an outer cmux surface may host a multi-pane Herdr
    daemon or detached job. Surface absence NEVER proves a task is dead.
    """
    suuid = str(surface_uuid or "").strip()
    if not suuid:
        return {
            "surface_uuid": "",
            "observed": False,
            "tty_alive": None,
            "task_liveness_inferred": False,
            "reason": "EMPTY_SURFACE_UUID",
        }
    binary = (cmux_bin or os.environ.get("MAC_ORCH_CMUX_BIN") or "/opt/homebrew/bin/cmux").strip()
    try:
        proc = runner(
            [binary, "--id-format", "uuids", "tree", "--all", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "surface_uuid": suuid,
            "observed": False,
            "tty_alive": None,
            "task_liveness_inferred": False,
            "reason": f"CMUX_UNAVAILABLE:{exc}",
        }
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return {
            "surface_uuid": suuid,
            "observed": False,
            "tty_alive": None,
            "task_liveness_inferred": False,
            "reason": f"CMUX_TREE_EXIT_{proc.returncode}",
        }
    raw_out = proc.stdout
    observed = suuid.lower() in raw_out.lower()
    tty_name = None
    tty_alive = None
    try:
        parsed = json.loads(raw_out)
        text_blob = json.dumps(parsed)
        observed = suuid.lower() in text_blob.lower()
    except json.JSONDecodeError:
        pass
    return {
        "surface_uuid": suuid,
        "observed": observed,
        "tty": tty_name,
        "tty_alive": tty_alive,
        "task_liveness_inferred": False,
        "reason": "SURFACE_UUID_PRESENT" if observed else "SURFACE_UUID_NOT_OBSERVED_DOES_NOT_PROVE_TASK_DEAD",
    }


def default_resource_Specs(
    *,
    broker_root: str | Path | None = None,
    word_lock_path: str | Path | None = None,
    stata_lock_path: str | Path | None = None,
    rstudio_lock_path: str | Path | None = None,
    stata_port: int = 17485,
    rstudio_session: str = "default",
) -> list[dict[str, Any]]:
    """Return canonical standard resource specs for explicit Broker registration.

    When ``broker_root`` is a non-global isolated test directory and
    ``word_lock_path`` is not explicitly provided, ``word-zotero`` maps its OS
    lock inside ``broker_root`` so isolated test runs never touch host locks.
    """
    if word_lock_path is not None:
        resolved_word_lock = Path(word_lock_path).expanduser().resolve()
    elif broker_root is not None:
        root_resolved = Path(broker_root).expanduser().resolve()
        try:
            global_resolved = GLOBAL_RESOURCE_ROOT.expanduser().resolve()
        except OSError:
            global_resolved = GLOBAL_RESOURCE_ROOT
        if root_resolved != global_resolved:
            resolved_word_lock = root_resolved / "word-automation.lock"
        else:
            resolved_word_lock = DEFAULT_WORD_LOCK_PATH.expanduser().resolve()
    else:
        resolved_word_lock = DEFAULT_WORD_LOCK_PATH.expanduser().resolve()

    stata_locks = [str(Path(stata_lock_path).expanduser().resolve())] if stata_lock_path else []
    rstudio_locks = [str(Path(rstudio_lock_path).expanduser().resolve())] if rstudio_lock_path else []

    return [
        {
            "name": f"stata-workbench:{_parse_port(str(stata_port), 17485)}",
            "external_locks": stata_locks,
            "release_requirements": {},
            "family": "stata-workbench",
        },
        {
            "name": f"rstudio-clauder:{(rstudio_session or 'default').strip() or 'default'}",
            "external_locks": rstudio_locks,
            "release_requirements": {},
            "family": "rstudio-clauder",
        },
        {
            "name": "word-zotero",
            "external_locks": [str(resolved_word_lock)],
            "release_requirements": dict(WORD_SIX_ZERO_REQUIREMENTS),
            "family": "word-zotero",
        },
        {
            "name": "powerpoint",
            "external_locks": [],
            "release_requirements": {},
            "family": "powerpoint",
        },
    ]


# Snake-case alias for convenience across callers.
default_resource_specs = default_resource_Specs


class ResourceAdapterRegistry:
    """Dispatch registry mapping resource names to read-only health/idle probes."""

    def __init__(
        self,
        *,
        word_lock_path: str | Path | None = None,
        clauder_state_dir: str | Path | None = None,
        stata_workbench_repo: str | Path | None = None,
    ):
        self.word_lock_path = word_lock_path
        self.clauder_state_dir = clauder_state_dir
        self.stata_workbench_repo = stata_workbench_repo
        self._overrides: dict[str, Callable[[str], dict[str, Any]]] = {}

    def register_override(self, resource_or_prefix: str, fn: Callable[[str], dict[str, Any]]) -> None:
        self._overrides[resource_or_prefix] = fn

    def probe(self, resource: str) -> dict[str, Any]:
        if resource in self._overrides:
            return dict(self._overrides[resource](resource))
        for key, fn in self._overrides.items():
            if key.endswith(":") and resource.startswith(key):
                return dict(fn(resource))

        if resource == "stata-workbench" or resource.startswith("stata-workbench:"):
            _, _, suffix = resource.partition(":")
            port = _parse_port(suffix, 17485)
            return probe_stata_workbench(port, stata_workbench_repo=self.stata_workbench_repo)

        if resource == "rstudio-clauder" or resource.startswith("rstudio-clauder:"):
            _, _, suffix = resource.partition(":")
            session = suffix.strip() or "default"
            return probe_rstudio_clauder(session, state_dir=self.clauder_state_dir)

        if resource == "word-zotero":
            return probe_word_zotero(word_lock_path=self.word_lock_path)

        if resource.startswith("tcp-port:"):
            _, _, suffix = resource.partition(":")
            return probe_tcp_port(_parse_port(suffix))

        if resource.startswith("nlm-account:"):
            return {
                "resource": resource,
                "family": "nlm-account",
                "state": "UNKNOWN",
                "idle": False,
                "safe_to_reclaim": False,
                "reason": "NLM_ACCOUNT_REQUIRES_TERMINAL_RECEIPT",
                "details": {},
            }

        return {
            "resource": resource,
            "family": "generic",
            "state": "IDLE",
            "idle": True,
            "safe_to_reclaim": True,
            "reason": "NO_SPECIALIZED_RUNTIME_PROBE",
            "details": {},
        }
