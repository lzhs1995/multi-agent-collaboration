#!/usr/bin/env python3
"""Zero-LLM-token downward harness drivers for mac-orch v0.6.0.

Implements Erwin's pragmatic control-plane split:
1. Primary native control plane (`HerdrNativeDriver` + `CodexControlDriver`):
   drives Claude Code, Codex, and Antigravity via Herdr Unix socket CLI,
   compliant local `mg` / `agy-home` wrappers, native JSONL transcript tailing,
   and OS signals (`C-c` / `SIGINT` / `SIGTERM`) without spending model tokens.
2. Opt-in extension slot (`OptionalAcpStdioDriver`):
   speaks newline-delimited JSON-RPC 2.0 ACP over stdio ONLY when a slice
   explicitly sets `driver="acp"`.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
import errno
import glob
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import time
from typing import Any, Callable, IO, Protocol, Sequence, runtime_checkable
import urllib.error
import urllib.request

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cmux_codex_rpc  # noqa: E402
import herdr_roster  # noqa: E402


DEFAULT_MAGPIE_STATIONS: tuple[tuple[str, int], ...] = (
    ("linxi", 3445),
    ("chatflowsai-dario", 3505),
    ("chatflowsai-boping", 3515),
    ("chatflowsai-lzhs", 3525),
)

PROTECTED_LIVE_SESSIONS: frozenset[str] = frozenset({"c3-ppt-gram", "c4-multiagent"})
MAX_CANONICAL_PTY_COMMAND_BYTES = 700

GATEWAY_OUTAGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("HTTP_503", re.compile(r"\b(?:HTTP[/ ]1\.[01]\s+503|status(?:\s+code)?\s*[:=]\s*503|503\s+Service\s+Unavailable)\b", re.I)),
    ("HTTP_504", re.compile(r"\b(?:HTTP[/ ]1\.[01]\s+504|status(?:\s+code)?\s*[:=]\s*504|504\s+Gateway\s+Timeout|504\s+cooldown)\b", re.I)),
    ("HTTP_502", re.compile(r"\b(?:HTTP[/ ]1\.[01]\s+502|status(?:\s+code)?\s*[:=]\s*502|502\s+Bad\s+Gateway)\b", re.I)),
)

SAFETY_STOP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SAFETY_STOP", re.compile(r"\b(?:safety_stop|content_filter_stop|refusal_stop)\b", re.I)),
    ("QUOTA_EXHAUSTED", re.compile(r"\b(?:insufficient_quota|quota\s+exhausted|billing_hard_limit_reached)\b", re.I)),
    ("CONTEXT_OVERFLOW", re.compile(r"\b(?:context_length_exceeded|prompt\s+is\s+too\s+long)\b", re.I)),
)


class DriverError(RuntimeError):
    """Deterministic control-plane error."""

    def __init__(self, code: str, message: str, **details: Any):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details


@dataclass
class GatewayHealth:
    station: str
    host: str
    port: int
    status: str  # HEALTHY | HTTP_OUTAGE | DOWN | SANDBOX_UNOBSERVED
    http_status: int | None = None
    latency_ms: float = 0.0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SliceHandle:
    run_id: str
    slice_id: str
    driver_kind: str  # herdr | codex_rpc | acp
    agent_kind: str  # codex | claude | agy | acp
    cwd: str
    herdr_session: str = ""
    workspace_id: str = ""
    tab_id: str = ""
    pane_id: str = ""
    agent_name: str = ""
    port: int | None = None
    pid: int | None = None
    pgid: int | None = None
    acp_session_id: str = ""
    rpc_thread_id: str = ""
    transcript_path: str = ""
    transcript_offset: int = 0
    station: str = ""
    launch_command: str = ""
    env: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SliceHandle":
        known = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)


@dataclass
class TurnResult:
    status: str  # completed | blocked | gateway_outage | safety_stop | timeout | interrupted | error
    exit_reason: str = ""
    output_tail: str = ""
    gateway_error: str | None = None
    transcript_events: list[dict[str, Any]] = field(default_factory=list)
    permission_decisions: list[dict[str, Any]] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class HarnessDriver(Protocol):
    """Zero-LLM-token downward driver contract."""

    def spawn_slice(
        self,
        slice_spec: dict[str, Any],
        *,
        initial_prompt: str | None = None,
    ) -> SliceHandle: ...

    def send_turn(self, handle: SliceHandle, prompt: str) -> dict[str, Any]: ...

    def wait_turn(self, handle: SliceHandle, *, timeout_sec: float = 120.0) -> TurnResult: ...

    def interrupt_slice(
        self,
        handle: SliceHandle,
        *,
        escalate_sigterm: bool = False,
        grace_sec: float = 2.0,
        force: bool = False,
    ) -> dict[str, Any]: ...

    def teardown_slice(
        self,
        handle: SliceHandle,
        *,
        close_pane: bool = True,
    ) -> dict[str, Any]: ...

    def probe_gateway_health(
        self,
        stations: Sequence[tuple[str, int]] | None = None,
        *,
        timeout_sec: float = 0.5,
    ) -> list[GatewayHealth]: ...


def _in_seatbelt_sandbox(environ: dict[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    for key in ("SANDBOX_RUNTIME", "CODEX_SANDBOX", "CLAUDE_SANDBOX", "SEATBELT_PROFILE"):
        if str(env.get(key) or "").strip():
            return True
    return False


def _extract_errno(exc: BaseException) -> int | None:
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        exc = exc.reason
    err = getattr(exc, "errno", None)
    return int(err) if isinstance(err, int) else None


def probe_magpie_gateways(
    stations: Sequence[tuple[str, int]] | None = None,
    *,
    host: str = "127.0.0.1",
    timeout_sec: float = 0.5,
    opener_factory: Callable[[], urllib.request.OpenerDirector] | None = None,
    environ: dict[str, str] | None = None,
) -> list[GatewayHealth]:
    """Probe local Magpie stations bypassing HTTP_PROXY; handle Seatbelt EPERM cleanly."""
    targets = tuple(stations) if stations is not None else DEFAULT_MAGPIE_STATIONS
    opener = (
        opener_factory()
        if opener_factory is not None
        else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    )
    sandboxed = _in_seatbelt_sandbox(environ)
    results: list[GatewayHealth] = []

    for station, port in targets:
        t0 = time.monotonic()
        url = f"http://{host}:{port}/health"
        req = urllib.request.Request(url, method="GET")
        try:
            with opener.open(req, timeout=timeout_sec) as resp:
                code = int(getattr(resp, "status", 200) or 200)
                latency = round((time.monotonic() - t0) * 1000.0, 2)
                if 500 <= code <= 599:
                    results.append(
                        GatewayHealth(
                            station=station,
                            host=host,
                            port=port,
                            status="HTTP_OUTAGE",
                            http_status=code,
                            latency_ms=latency,
                            detail=f"HTTP {code}",
                        )
                    )
                else:
                    results.append(
                        GatewayHealth(
                            station=station,
                            host=host,
                            port=port,
                            status="HEALTHY",
                            http_status=code,
                            latency_ms=latency,
                            detail=f"HTTP {code}",
                        )
                    )
        except urllib.error.HTTPError as exc:
            latency = round((time.monotonic() - t0) * 1000.0, 2)
            code = int(exc.code)
            try:
                exc.close()
            except Exception:
                pass
            if 500 <= code <= 599:
                status = "HTTP_OUTAGE"
                detail = f"HTTP {code}"
            else:
                # 401/404 on /health proves the local gateway HTTP listener is alive.
                status = "HEALTHY"
                detail = f"HTTP {code} (listener up)"
            results.append(
                GatewayHealth(
                    station=station,
                    host=host,
                    port=port,
                    status=status,
                    http_status=code,
                    latency_ms=latency,
                    detail=detail,
                )
            )
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            latency = round((time.monotonic() - t0) * 1000.0, 2)
            err_no = _extract_errno(exc)
            if err_no in (errno.EPERM, errno.EACCES) or (
                err_no == errno.ECONNREFUSED and sandboxed
            ):
                results.append(
                    GatewayHealth(
                        station=station,
                        host=host,
                        port=port,
                        status="SANDBOX_UNOBSERVED",
                        http_status=None,
                        latency_ms=latency,
                        detail=f"errno={err_no} inside sandbox",
                    )
                )
            elif isinstance(exc, TimeoutError) or isinstance(
                getattr(exc, "reason", None), TimeoutError
            ):
                # Check raw TCP connect once in case server holds port without /health handler.
                tcp_ok = False
                try:
                    with socket.create_connection((host, port), timeout=min(0.2, timeout_sec)):
                        tcp_ok = True
                except OSError as sock_exc:
                    s_err = _extract_errno(sock_exc)
                    if s_err in (errno.EPERM, errno.EACCES):
                        results.append(
                            GatewayHealth(
                                station=station,
                                host=host,
                                port=port,
                                status="SANDBOX_UNOBSERVED",
                                http_status=None,
                                latency_ms=round((time.monotonic() - t0) * 1000.0, 2),
                                detail=f"errno={s_err} inside sandbox",
                            )
                        )
                        continue
                results.append(
                    GatewayHealth(
                        station=station,
                        host=host,
                        port=port,
                        status="HEALTHY" if tcp_ok else "DOWN",
                        http_status=None,
                        latency_ms=round((time.monotonic() - t0) * 1000.0, 2),
                        detail="TCP listening (no /health reply)" if tcp_ok else "timeout",
                    )
                )
            else:
                results.append(
                    GatewayHealth(
                        station=station,
                        host=host,
                        port=port,
                        status="DOWN",
                        http_status=None,
                        latency_ms=latency,
                        detail=str(getattr(exc, "reason", exc)),
                    )
                )
    return results


class TranscriptHealthWatcher:
    """Incremental byte-offset tailer for Codex, Claude Code, and Antigravity JSONL logs."""

    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home is not None else Path.home()

    def locate_latest_transcript(
        self,
        agent_kind: str,
        *,
        native_session_id: str | None = None,
        cwd: str | None = None,
    ) -> str:
        kind = (agent_kind or "").lower()
        if kind == "agy":
            brain_dir = self.home / ".gemini/antigravity-cli/brain"
            if native_session_id:
                cand = brain_dir / native_session_id / ".system_generated/logs/transcript.jsonl"
                if cand.is_file():
                    return str(cand)
            matches = sorted(
                brain_dir.glob("*/.system_generated/logs/transcript.jsonl"),
                key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
                reverse=True,
            )
            return str(matches[0]) if matches else ""

        if kind == "claude":
            proj_root = self.home / ".claude/projects"
            if native_session_id and proj_root.is_dir():
                for cand in proj_root.glob(f"*/{native_session_id}.jsonl"):
                    if cand.is_file():
                        return str(cand)
            if cwd and proj_root.is_dir():
                slug = "-" + str(Path(cwd).resolve()).lstrip("/").replace("/", "-").replace("_", "-")
                proj_dir = proj_root / slug
                if proj_dir.is_dir():
                    cands = sorted(
                        proj_dir.glob("*.jsonl"),
                        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
                        reverse=True,
                    )
                    if cands:
                        return str(cands[0])
            return ""

        if kind == "codex":
            sess_root = self.home / ".codex/sessions"
            if not sess_root.is_dir():
                return ""
            if native_session_id:
                pattern = str(sess_root / "**" / f"*{native_session_id}*.jsonl")
                found = glob.glob(pattern, recursive=True)
                if found:
                    found.sort(key=lambda p: os.path.getmtime(p), reverse=True)
                    return found[0]
            return ""

        return ""

    @staticmethod
    def poll(transcript_path: str | Path, offset: int = 0) -> dict[str, Any]:
        """Read appended JSONL records from `offset` and detect 502/503/504 or safety stops."""
        if not transcript_path:
            return {
                "offset": offset,
                "events": [],
                "gateway_error": None,
                "safety_stop": None,
                "last_text": "",
            }
        path = Path(transcript_path)
        if not path.is_file():
            return {
                "offset": offset,
                "events": [],
                "gateway_error": None,
                "safety_stop": None,
                "last_text": "",
            }

        size = path.stat().st_size
        start = offset if 0 <= offset <= size else 0
        with path.open("rb") as fh:
            fh.seek(start)
            raw_chunk = fh.read()
            new_offset = fh.tell()

        if not raw_chunk:
            return {
                "offset": new_offset,
                "events": [],
                "gateway_error": None,
                "safety_stop": None,
                "last_text": "",
            }

        text_chunk = raw_chunk.decode("utf-8", errors="replace")
        events: list[dict[str, Any]] = []
        gateway_error: str | None = None
        safety_stop: str | None = None
        last_text = ""

        for raw_line in text_chunk.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parsed: dict[str, Any]
            try:
                obj = json.loads(line)
                parsed = obj if isinstance(obj, dict) else {"value": obj}
            except json.JSONDecodeError:
                parsed = {"raw_line": line}
            events.append(parsed)

            # Inspect error/message fields for gateway outages or safety stops.
            is_error_like = any(
                k in parsed for k in ("error", "error_code", "status_code", "stop_reason")
            ) or str(parsed.get("type") or "").lower() in {"error", "turn.failed", "system", "api_error"}
            haystack = line if is_error_like or "503" in line or "504" in line or "502" in line or "quota" in line.lower() or "safety_stop" in line.lower() else ""
            if haystack:
                for code, pat in GATEWAY_OUTAGE_PATTERNS:
                    if pat.search(haystack):
                        gateway_error = code
                        break
                for code, pat in SAFETY_STOP_PATTERNS:
                    if pat.search(haystack):
                        safety_stop = code
                        break

            for key in ("message", "content", "text", "summary"):
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    last_text = val.strip()[-400:]

        return {
            "offset": new_offset,
            "events": events,
            "gateway_error": gateway_error,
            "safety_stop": safety_stop,
            "last_text": last_text,
        }


def _kill_process_group(
    pgid: int | None,
    pid: int | None,
    sig: signal.Signals,
    *,
    killpg_fn: Callable[[int, int], None] = os.killpg,
    kill_fn: Callable[[int, int], None] = os.kill,
) -> bool:
    if pgid and pgid > 1:
        try:
            killpg_fn(int(pgid), int(sig))
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
    if pid and pid > 1:
        try:
            kill_fn(int(pid), int(sig))
            return True
        except (ProcessLookupError, PermissionError):
            return False
    return False


def _pid_or_pgid_alive(pgid: int | None, pid: int | None) -> bool:
    if pgid and pgid > 1:
        try:
            os.killpg(int(pgid), 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    if pid and pid > 1:
        try:
            os.kill(int(pid), 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    return False


def resolve_tool_bin(
    tool_name: str,
    env_var: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve CLI binary via env override -> PATH (`shutil.which`, skipping macOS `/usr/bin/mg` editor) -> `~/.local/bin/<tool>` -> bare name."""
    env = os.environ if environ is None else environ
    override = str(env.get(env_var) or "").strip()
    if override:
        return override
    raw_path = env.get("PATH")
    if raw_path is not None:
        search_dirs = [d for d in raw_path.split(os.pathsep) if d]
        for d in search_dirs:
            cand = Path(d) / tool_name
            if tool_name == "mg" and str(cand) == "/usr/bin/mg":
                continue
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    else:
        found = shutil.which(tool_name)
        if found and not (tool_name == "mg" and found == "/usr/bin/mg"):
            return found
    home_raw = str(env.get("HOME") or "").strip()
    home_dir = Path(home_raw).expanduser() if home_raw else Path.home()
    candidate = home_dir / ".local/bin" / tool_name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return tool_name


def resolve_herdr_cli_bin(*, environ: Mapping[str, str] | None = None) -> str:
    """Resolve `herdr` via `MAC_ORCH_HERDR_BIN` -> `~/.local/bin/herdr` wrapper -> PATH -> `herdr_roster`."""
    env = os.environ if environ is None else environ
    override = str(env.get("MAC_ORCH_HERDR_BIN") or "").strip()
    if override:
        return override
    home_raw = str(env.get("HOME") or "").strip()
    home_dir = Path(home_raw).expanduser() if home_raw else Path.home()
    local_wrapper = home_dir / ".local/bin/herdr"
    if local_wrapper.is_file() and os.access(local_wrapper, os.X_OK):
        return str(local_wrapper)
    found = shutil.which("herdr", path=env.get("PATH"))
    if found:
        return found
    return herdr_roster.resolve_herdr_bin()


class HerdrNativeDriver:
    """Primary zero-token driver for interactive human-shared Claude Code, Codex, and Antigravity panes."""

    def __init__(
        self,
        *,
        herdr_bin: str | None = None,
        mg_bin: str | None = None,
        agy_home_bin: str | None = None,
        agy_bin: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        sleep_fn: Callable[[float], None] = time.sleep,
        killpg_fn: Callable[[int, int], None] = os.killpg,
        kill_fn: Callable[[int, int], None] = os.kill,
        protected_sessions: frozenset[str] = PROTECTED_LIVE_SESSIONS,
        transcript_watcher: TranscriptHealthWatcher | None = None,
        environ: Mapping[str, str] | None = None,
    ):
        self.herdr_bin = herdr_bin or resolve_herdr_cli_bin(environ=environ)
        self.mg_bin = mg_bin or resolve_tool_bin("mg", "MAC_ORCH_MG_BIN", environ=environ)
        self.agy_home_bin = agy_home_bin or resolve_tool_bin("agy-home", "MAC_ORCH_AGY_HOME_BIN", environ=environ)
        self.agy_bin = agy_bin or resolve_tool_bin("agy", "MAC_ORCH_AGY_BIN", environ=environ)
        self.runner = runner
        self.sleep_fn = sleep_fn
        self.killpg_fn = killpg_fn
        self.kill_fn = kill_fn
        self.protected_sessions = protected_sessions
        self.watcher = transcript_watcher or TranscriptHealthWatcher()

    def _guard_session(self, session: str) -> None:
        if not session or not session.strip():
            raise DriverError(
                "HERDR_SESSION_REQUIRED",
                "HerdrNativeDriver requires an explicit --session name.",
            )
        if session in self.protected_sessions:
            raise DriverError(
                "PROTECTED_HERDR_SESSION",
                f"Refusing automated mutation of protected live Herdr session '{session}'.",
                session=session,
            )

    def _herdr_cmd(self, session: str, args: list[str], *, timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        self._guard_session(session)
        argv = [self.herdr_bin, "--session", session, *args]
        return self.runner(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def _herdr_json(self, session: str, args: list[str], *, timeout: float = 15.0) -> dict[str, Any]:
        proc = self._herdr_cmd(session, args, timeout=timeout)
        if proc.returncode != 0:
            raise DriverError(
                "HERDR_CLI_FAILED",
                f"herdr {' '.join(args)} exited with {proc.returncode}",
                returncode=proc.returncode,
                stderr=(proc.stderr or "")[:500],
                stdout=(proc.stdout or "")[:500],
            )
        try:
            return json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise DriverError(
                "HERDR_INVALID_JSON",
                f"herdr {' '.join(args)} returned non-JSON stdout",
                stdout=(proc.stdout or "")[:500],
            ) from exc

    def build_launch_command(
        self,
        slice_spec: dict[str, Any],
        *,
        initial_prompt: str | None = None,
        prompt_file_dir: str | Path | None = None,
    ) -> str:
        """Build compliant wrapper launch string (`mg cx`, `mg cc`, `agy-home` / `agy`)."""
        kind = str(slice_spec.get("agent_kind") or slice_spec.get("kind") or "codex").lower()
        station = str(slice_spec.get("station") or "chatflowsai-lzhs").strip()
        extra_args = [str(a) for a in (slice_spec.get("extra_args") or [])]

        if kind == "codex":
            model = str(slice_spec.get("model") or "gpt-5.4").strip()
            effort = str(slice_spec.get("reasoning_effort") or "high").strip()
            sandbox_mode = str(slice_spec.get("sandbox_mode") or "workspace-write").strip()
            prompt_text = str(
                initial_prompt
                if initial_prompt is not None
                else slice_spec.get("initial_prompt") or slice_spec.get("prompt") or ""
            ).strip()
            if not prompt_text:
                raise DriverError(
                    "CODEX_INITIAL_PROMPT_REQUIRED",
                    "Codex slices MUST pass initial_prompt on startup per R3 rule (never type into ambiguous placeholder).",
                )

            base_parts = [
                self.mg_bin,
                "cx",
                station,
                "--",
                "-m",
                model,
                "-c",
                f"model_reasoning_effort={effort}",
                "-c",
                "approval_policy=never",
                "-c",
                f"sandbox_mode={sandbox_mode}",
                "--dangerously-bypass-hook-trust",
                *extra_args,
            ]
            inline_cmd = shlex.join([*base_parts, prompt_text])
            if len(inline_cmd.encode("utf-8")) <= MAX_CANONICAL_PTY_COMMAND_BYTES and "\n" not in prompt_text:
                return inline_cmd

            # Avoid macOS canonical PTY 1024-byte line limit on `herdr pane run`.
            target_dir = Path(prompt_file_dir or slice_spec.get("cwd") or "/tmp")
            target_dir.mkdir(parents=True, exist_ok=True)
            slice_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(slice_spec.get("slice_id") or "slice"))
            prompt_path = target_dir / f".orch-prompt-{slice_id}.txt"
            prompt_path.write_text(prompt_text, encoding="utf-8")
            return f'{shlex.join(base_parts)} "$(cat {shlex.quote(str(prompt_path))})"'

        if kind == "claude":
            parts = [self.mg_bin, "cc", station]
            api_key_alias = slice_spec.get("key") or slice_spec.get("mg_key")
            if api_key_alias:
                parts.extend(["-k", str(api_key_alias)])
            claude_flags = list(extra_args)
            if slice_spec.get("bypass_permissions", True) and "--dangerously-skip-permissions" not in claude_flags:
                claude_flags.append("--dangerously-skip-permissions")
            if claude_flags:
                parts.extend(["--", *claude_flags])
            return shlex.join(parts)

        if kind == "agy":
            launcher_choice = str(slice_spec.get("agy_launcher") or "agy-home").strip()
            exe = self.agy_bin if launcher_choice == "agy" else self.agy_home_bin
            parts = [exe, "--dangerously-skip-permissions", *extra_args]
            return shlex.join(parts)

        raise DriverError("UNSUPPORTED_HERDR_AGENT_KIND", f"Unsupported Herdr agent kind: {kind}")

    def _dismiss_agy_turn0_banner_and_wait_empty(
        self,
        session: str,
        pane_id: str,
        *,
        timeout_sec: float = 20.0,
    ) -> dict[str, Any]:
        """Wait for AGY status bar render, send Escape once to clear Auto mode banner, verify empty draft."""
        deadline = time.monotonic() + max(1.0, timeout_sec)
        escape_sent = False
        last_report: dict[str, Any] = {"compose_state": "unknown", "reason": "UNINITIALIZED"}

        while time.monotonic() < deadline:
            read_proc = self._herdr_cmd(
                session,
                ["pane", "read", pane_id, "--source", "visible", "--format", "ansi"],
            )
            screen = read_proc.stdout if read_proc.returncode == 0 else ""
            clean = herdr_roster.ANSI_CSI_RE.sub("", screen).replace("\r\n", "\n")
            footer_visible = bool(herdr_roster.AGY_FOOTER_RE.search(clean)) or ("周配额" in clean) or ("Auto mode" in clean)

            if footer_visible and not escape_sent:
                esc_proc = self._herdr_cmd(session, ["pane", "send-keys", pane_id, "Escape"])
                if esc_proc.returncode != 0:
                    self._herdr_cmd(session, ["pane", "send-keys", pane_id, "esc"])
                escape_sent = True
                self.sleep_fn(0.25)
                continue

            last_report = herdr_roster.inspect_pane_compose_draft(screen)
            if escape_sent and last_report.get("compose_state") == "empty":
                return {"escape_sent": True, "compose_report": last_report}

            self.sleep_fn(0.3)

        if not escape_sent:
            esc_proc = self._herdr_cmd(session, ["pane", "send-keys", pane_id, "Escape"])
            if esc_proc.returncode != 0:
                self._herdr_cmd(session, ["pane", "send-keys", pane_id, "esc"])
            escape_sent = True
            last_report = herdr_roster.check_pane_compose_draft(
                self.herdr_bin, session, pane_id, runner=self.runner
            )

        return {"escape_sent": escape_sent, "compose_report": last_report}

    def _wait_composer_empty(
        self,
        session: str,
        pane_id: str,
        *,
        timeout_sec: float = 20.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(1.0, timeout_sec)
        last = {"compose_state": "unknown", "reason": "TIMEOUT"}
        while time.monotonic() < deadline:
            last = herdr_roster.check_pane_compose_draft(
                self.herdr_bin, session, pane_id, runner=self.runner
            )
            if last.get("compose_state") == "empty":
                return last
            if last.get("compose_state") == "draft":
                raise DriverError(
                    "COMPOSER_HAS_DRAFT",
                    f"Refusing to overwrite existing draft on {session} {pane_id}",
                    compose_report=last,
                )
            self.sleep_fn(0.3)
        raise DriverError(
            "COMPOSER_NOT_EMPTY",
            f"Target composer on {session} {pane_id} did not reach verified empty state: {last.get('reason')}",
            compose_report=last,
        )

    def spawn_slice(
        self,
        slice_spec: dict[str, Any],
        *,
        initial_prompt: str | None = None,
    ) -> SliceHandle:
        session = str(slice_spec.get("herdr_session") or "").strip()
        self._guard_session(session)

        run_id = str(slice_spec["run_id"])
        slice_id = str(slice_spec["slice_id"])
        kind = str(slice_spec.get("agent_kind") or slice_spec.get("kind") or "codex").lower()
        cwd = str(Path(slice_spec.get("cwd") or slice_spec.get("worktree_path") or os.getcwd()).resolve())
        port = slice_spec.get("port")
        env_map: dict[str, str] = {
            str(k): str(v) for k, v in (slice_spec.get("env") or {}).items()
        }
        env_map.setdefault("MAC_ORCH_RUN_ID", run_id)
        env_map.setdefault("MAC_ORCH_SLICE_ID", slice_id)
        if slice_spec.get("slice_spec_path"):
            env_map.setdefault("MAC_ORCH_SLICE_SPEC", str(slice_spec["slice_spec_path"]))
        if port is not None:
            env_map.setdefault("PORT", str(port))
            env_map.setdefault("MAC_ORCH_PORT", str(port))

        env_flags: list[str] = []
        for k, v in sorted(env_map.items()):
            env_flags.extend(["--env", f"{k}={v}"])

        agent_name = herdr_roster.sanitize_agent_code(
            str(slice_spec.get("agent_name") or f"orch-{re.sub(r'[^a-z0-9_-]+', '-', slice_id.lower())}").strip("-")[:31]
        )

        # Create isolated tab or split pane without stealing user focus.
        topology = str(slice_spec.get("topology") or "tab")
        workspace_id = str(slice_spec.get("workspace_id") or "")
        tab_id = str(slice_spec.get("tab_id") or "")
        pane_id = str(slice_spec.get("pane_id") or "")
        owned_pane = False

        if not pane_id:
            if topology == "workspace":
                ws_label = str(slice_spec.get("workspace_label") or f"orch-{run_id[:12]}")
                created = self._herdr_json(
                    session,
                    ["workspace", "create", "--cwd", cwd, "--label", ws_label, "--no-focus", *env_flags],
                )["result"]
                workspace_id = created["workspace"]["workspace_id"]
                tab_id = created["tab"]["tab_id"]
                pane_id = created["root_pane"]["pane_id"]
                owned_pane = True
            elif topology == "split" and slice_spec.get("anchor_pane"):
                direction = str(slice_spec.get("split_direction") or "right")
                created = self._herdr_json(
                    session,
                    [
                        "pane",
                        "split",
                        str(slice_spec["anchor_pane"]),
                        "--direction",
                        direction,
                        "--cwd",
                        cwd,
                        "--no-focus",
                        *env_flags,
                    ],
                )["result"]
                pane_obj = created["pane"]
                pane_id = pane_obj["pane_id"]
                tab_id = pane_obj.get("tab_id", tab_id)
                workspace_id = pane_obj.get("workspace_id", workspace_id)
                owned_pane = True
            else:
                tab_label = str(slice_spec.get("tab_label") or f"T-{slice_id[:14]}")
                tab_args = ["tab", "create", "--cwd", cwd, "--label", tab_label, "--no-focus", *env_flags]
                if workspace_id:
                    tab_args[2:2] = ["--workspace", workspace_id]
                created = self._herdr_json(session, tab_args)["result"]
                tab_id = created["tab"]["tab_id"]
                workspace_id = created["tab"].get("workspace_id", workspace_id)
                pane_id = created["root_pane"]["pane_id"]
                owned_pane = True

        prompt_to_send = (
            initial_prompt
            if initial_prompt is not None
            else slice_spec.get("initial_prompt") or slice_spec.get("prompt")
        )
        launch_cmd = self.build_launch_command(
            slice_spec,
            initial_prompt=str(prompt_to_send) if prompt_to_send is not None else None,
            prompt_file_dir=cwd,
        )
        self._herdr_json(session, ["pane", "run", pane_id, launch_cmd])

        role_tag = str(slice_spec.get("role_tag") or f"SLICE-{kind.upper()}")
        duty = str(slice_spec.get("duty") or slice_id)
        pane_label = f"[{slice_id}] {role_tag} · {duty}"[:34]
        self._herdr_cmd(session, ["pane", "rename", pane_id, pane_label])

        metadata: dict[str, Any] = {
            "owned_pane": owned_pane,
            "role_tag": role_tag,
            "duty": duty,
        }

        if kind == "agy":
            agy_boot = self._dismiss_agy_turn0_banner_and_wait_empty(
                session,
                pane_id,
                timeout_sec=float(slice_spec.get("startup_timeout_sec", 20.0)),
            )
            metadata["agy_boot"] = agy_boot
            self._herdr_cmd(session, ["agent", "rename", pane_id, agent_name])
            if prompt_to_send:
                if agy_boot["compose_report"].get("compose_state") != "empty":
                    raise DriverError(
                        "AGY_COMPOSER_NOT_READY",
                        "AGY Turn-0 banner dismissal did not yield an empty bounded composer.",
                        agy_boot=agy_boot,
                    )
                self._herdr_json(session, ["agent", "prompt", pane_id, str(prompt_to_send)])
        elif kind == "claude":
            if prompt_to_send:
                self._wait_composer_empty(
                    session,
                    pane_id,
                    timeout_sec=float(slice_spec.get("startup_timeout_sec", 20.0)),
                )
                self._herdr_cmd(session, ["agent", "rename", pane_id, agent_name])
                self._herdr_json(session, ["agent", "prompt", pane_id, str(prompt_to_send)])
        else:
            # Codex already received initial_prompt on CLI startup per R3 rule.
            self._herdr_cmd(session, ["agent", "rename", pane_id, agent_name])

        transcript_path = str(slice_spec.get("transcript_path") or "")
        if not transcript_path:
            transcript_path = self.watcher.locate_latest_transcript(kind, cwd=cwd)

        return SliceHandle(
            run_id=run_id,
            slice_id=slice_id,
            driver_kind="herdr",
            agent_kind=kind,
            cwd=cwd,
            herdr_session=session,
            workspace_id=workspace_id,
            tab_id=tab_id,
            pane_id=pane_id,
            agent_name=agent_name,
            port=int(port) if port is not None else None,
            pid=slice_spec.get("pid"),
            pgid=slice_spec.get("pgid"),
            transcript_path=transcript_path,
            transcript_offset=0,
            station=str(slice_spec.get("station") or ""),
            launch_command=launch_cmd,
            env=env_map,
            metadata=metadata,
        )

    def send_turn(self, handle: SliceHandle, prompt: str) -> dict[str, Any]:
        if not prompt or not prompt.strip():
            raise DriverError("EMPTY_PROMPT", "Prompt text must not be empty.")
        if handle.agent_kind == "codex":
            raise DriverError(
                "CODEX_COMPOSER_SEND_FORBIDDEN",
                "Codex follow-up turns over TUI are disabled when placeholder buffer is unobserved; use startup prompt or CodexControlDriver.",
            )
        report = self._wait_composer_empty(handle.herdr_session, handle.pane_id, timeout_sec=10.0)
        target = handle.pane_id or handle.agent_name
        res = self._herdr_json(handle.herdr_session, ["agent", "prompt", target, prompt])
        return {"submitted": True, "target": target, "compose_report": report, "herdr": res}

    def wait_turn(self, handle: SliceHandle, *, timeout_sec: float = 120.0) -> TurnResult:
        t0 = time.monotonic()
        deadline = t0 + max(0.5, float(timeout_sec))
        target = handle.pane_id or handle.agent_name
        collected_events: list[dict[str, Any]] = []
        last_tail = ""

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return TurnResult(
                    status="timeout",
                    exit_reason="WAIT_TURN_DEADLINE_EXCEEDED",
                    output_tail=last_tail,
                    transcript_events=collected_events,
                    elapsed_seconds=round(time.monotonic() - t0, 3),
                )

            chunk_ms = max(200, int(min(15.0, remaining) * 1000))
            wait_proc = self._herdr_cmd(
                handle.herdr_session,
                ["agent", "wait", target, "--timeout", str(chunk_ms)],
                timeout=min(20.0, remaining + 5.0),
            )

            if handle.transcript_path:
                polled = self.watcher.poll(handle.transcript_path, handle.transcript_offset)
                handle.transcript_offset = polled["offset"]
                collected_events.extend(polled["events"])
                if polled["last_text"]:
                    last_tail = polled["last_text"]
                if polled["gateway_error"]:
                    return TurnResult(
                        status="gateway_outage",
                        exit_reason=f"TRANSCRIPT_{polled['gateway_error']}",
                        output_tail=last_tail,
                        gateway_error=polled["gateway_error"],
                        transcript_events=collected_events,
                        elapsed_seconds=round(time.monotonic() - t0, 3),
                    )
                if polled["safety_stop"]:
                    return TurnResult(
                        status="safety_stop",
                        exit_reason=polled["safety_stop"],
                        output_tail=last_tail,
                        transcript_events=collected_events,
                        elapsed_seconds=round(time.monotonic() - t0, 3),
                    )

            if wait_proc.returncode == 0:
                payload: dict[str, Any] = {}
                try:
                    payload = json.loads(wait_proc.stdout or "{}")
                except json.JSONDecodeError:
                    payload = {}
                result_obj = payload.get("result") if isinstance(payload.get("result"), dict) else {}
                err_obj = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                err_code = str(err_obj.get("code") or "").lower()
                wait_reason = str(
                    result_obj.get("reason")
                    or result_obj.get("outcome")
                    or result_obj.get("wait_status")
                    or ""
                ).lower()
                raw_status = str(
                    result_obj.get("agent_status")
                    or result_obj.get("status")
                    or ""
                ).lower()

                # Never conflate an `agent wait` timeout, stall, or still-working state with `completed`.
                is_wait_timeout = (
                    bool(result_obj.get("timed_out"))
                    or err_code in {"timeout", "timed_out", "agent_prompt_stalled", "stalled"}
                    or wait_reason in {"timeout", "timed_out", "agent_prompt_stalled", "stalled"}
                    or raw_status in {"timeout", "timed_out", "agent_prompt_stalled", "stalled", "working"}
                )
                if is_wait_timeout:
                    if time.monotonic() >= deadline:
                        return TurnResult(
                            status="timeout",
                            exit_reason="HERDR_AGENT_WAIT_TIMEOUT",
                            output_tail=last_tail,
                            transcript_events=collected_events,
                            elapsed_seconds=round(time.monotonic() - t0, 3),
                            raw=payload,
                        )
                    self.sleep_fn(0.05)
                    continue

                agent_state = raw_status or "idle"
                read_proc = self._herdr_cmd(
                    handle.herdr_session,
                    ["pane", "read", handle.pane_id, "--source", "recent-unwrapped", "--lines", "40"],
                )
                if read_proc.returncode == 0 and read_proc.stdout.strip():
                    last_tail = read_proc.stdout.strip()[-1200:]
                if agent_state == "blocked":
                    return TurnResult(
                        status="blocked",
                        exit_reason="AGENT_BLOCKED_ON_INPUT",
                        output_tail=last_tail,
                        transcript_events=collected_events,
                        elapsed_seconds=round(time.monotonic() - t0, 3),
                        raw=payload,
                    )
                return TurnResult(
                    status="completed",
                    exit_reason=f"SETTLED_{str(agent_state).upper()}",
                    output_tail=last_tail,
                    transcript_events=collected_events,
                    elapsed_seconds=round(time.monotonic() - t0, 3),
                    raw=payload,
                )

            stderr_text = (wait_proc.stderr or wait_proc.stdout or "").strip()
            lower_err = stderr_text.lower()
            if "timeout" in lower_err or "stalled" in lower_err:
                if time.monotonic() >= deadline:
                    return TurnResult(
                        status="timeout",
                        exit_reason="HERDR_AGENT_WAIT_TIMEOUT",
                        output_tail=stderr_text[:600] or last_tail,
                        transcript_events=collected_events,
                        elapsed_seconds=round(time.monotonic() - t0, 3),
                    )
                self.sleep_fn(0.05)
                continue
            return TurnResult(
                status="error",
                exit_reason=f"HERDR_WAIT_ERROR:{wait_proc.returncode}",
                output_tail=stderr_text[:600] or last_tail,
                transcript_events=collected_events,
                elapsed_seconds=round(time.monotonic() - t0, 3),
            )

    def interrupt_slice(
        self,
        handle: SliceHandle,
        *,
        escalate_sigterm: bool = False,
        grace_sec: float = 2.0,
        force: bool = False,
    ) -> dict[str, Any]:
        """Deterministic interrupt via Herdr C-c + OS SIGINT; preserves unsubmitted human drafts unless `force=True`."""
        draft_report: dict[str, Any] | None = None
        if handle.herdr_session and handle.pane_id and not force:
            draft_report = herdr_roster.check_pane_compose_draft(
                self.herdr_bin, handle.herdr_session, handle.pane_id, runner=self.runner
            )
            if draft_report.get("compose_state") == "draft":
                return {
                    "interrupted": False,
                    "herdr_ctrl_c": False,
                    "sigint_sent": False,
                    "sigterm_sent": False,
                    "draft_preserved": True,
                    "reason": "COMPOSER_DRAFT_PRESERVED",
                    "compose_report": draft_report,
                }

        sent_keys = False
        if handle.herdr_session and handle.pane_id:
            proc = self._herdr_cmd(handle.herdr_session, ["pane", "send-keys", handle.pane_id, "C-c"])
            if proc.returncode != 0:
                proc = self._herdr_cmd(handle.herdr_session, ["agent", "send-keys", handle.pane_id, "ctrl+c"])
            sent_keys = proc.returncode == 0

        sigint_sent = _kill_process_group(
            handle.pgid,
            handle.pid,
            signal.SIGINT,
            killpg_fn=self.killpg_fn,
            kill_fn=self.kill_fn,
        )
        sigterm_sent = False
        if escalate_sigterm and (handle.pgid or handle.pid):
            self.sleep_fn(max(0.0, grace_sec))
            if _pid_or_pgid_alive(handle.pgid, handle.pid):
                sigterm_sent = _kill_process_group(
                    handle.pgid,
                    handle.pid,
                    signal.SIGTERM,
                    killpg_fn=self.killpg_fn,
                    kill_fn=self.kill_fn,
                )

        return {
            "interrupted": sent_keys or sigint_sent or sigterm_sent,
            "herdr_ctrl_c": sent_keys,
            "sigint_sent": sigint_sent,
            "sigterm_sent": sigterm_sent,
            "draft_preserved": False,
        }

    def teardown_slice(
        self,
        handle: SliceHandle,
        *,
        close_pane: bool = True,
    ) -> dict[str, Any]:
        interrupt_info = self.interrupt_slice(handle, escalate_sigterm=True, grace_sec=0.5)
        pane_closed = False
        if close_pane and handle.herdr_session and handle.pane_id and handle.metadata.get("owned_pane", False):
            proc = self._herdr_cmd(handle.herdr_session, ["pane", "close", handle.pane_id])
            pane_closed = proc.returncode == 0
        return {**interrupt_info, "pane_closed": pane_closed}

    def probe_gateway_health(
        self,
        stations: Sequence[tuple[str, int]] | None = None,
        *,
        timeout_sec: float = 0.5,
    ) -> list[GatewayHealth]:
        return probe_magpie_gateways(stations, timeout_sec=timeout_sec)


class CodexControlDriver:
    """Thin wrapper around `scripts/cmux_codex_rpc.py` (`DaemonRPC`) when mode-0600 socket exists."""

    def __init__(
        self,
        *,
        socket_path: str | Path = cmux_codex_rpc.DEFAULT_SOCKET,
        timeout: float = 20.0,
        rpc_factory: Callable[..., Any] = cmux_codex_rpc.DaemonRPC,
        transcript_watcher: TranscriptHealthWatcher | None = None,
    ):
        self.socket_path = Path(socket_path)
        self.timeout = float(timeout)
        self.rpc_factory = rpc_factory
        self.watcher = transcript_watcher or TranscriptHealthWatcher()

    @classmethod
    def is_socket_available(cls, socket_path: str | Path = cmux_codex_rpc.DEFAULT_SOCKET) -> bool:
        try:
            resolved = Path(socket_path).resolve(strict=True)
            st = resolved.stat()
            return (
                stat.S_ISSOCK(st.st_mode)
                and st.st_uid == os.geteuid()
                and stat.S_IMODE(st.st_mode) == 0o600
            )
        except OSError:
            return False

    def spawn_slice(
        self,
        slice_spec: dict[str, Any],
        *,
        initial_prompt: str | None = None,
    ) -> SliceHandle:
        if not self.is_socket_available(self.socket_path):
            raise DriverError(
                "CODEX_CONTROL_SOCKET_UNAVAILABLE",
                f"Mode-0600 current-UID Codex socket not available at {self.socket_path}",
            )
        cwd = str(Path(slice_spec.get("cwd") or slice_spec.get("worktree_path") or os.getcwd()).resolve())
        with self.rpc_factory(socket_path=self.socket_path, timeout=self.timeout) as client:
            reply = client.request("thread/start", {"cwd": cwd})
        thread_id = str((reply or {}).get("threadId") or (reply or {}).get("id") or "")
        handle = SliceHandle(
            run_id=str(slice_spec["run_id"]),
            slice_id=str(slice_spec["slice_id"]),
            driver_kind="codex_rpc",
            agent_kind="codex",
            cwd=cwd,
            port=slice_spec.get("port"),
            rpc_thread_id=thread_id,
            transcript_path=str((reply or {}).get("transcriptPath") or ""),
        )
        prompt = initial_prompt if initial_prompt is not None else slice_spec.get("initial_prompt")
        if prompt:
            self.send_turn(handle, str(prompt))
        return handle

    def send_turn(self, handle: SliceHandle, prompt: str) -> dict[str, Any]:
        # Per cmux_codex_rpc contract: never retry an ambiguous timeout!
        with self.rpc_factory(socket_path=self.socket_path, timeout=self.timeout) as client:
            res = client.request(
                "turn/start",
                {
                    "threadId": handle.rpc_thread_id,
                    "input": [{"type": "text", "text": prompt}],
                },
            )
        return {"submitted": True, "rpc_result": res}

    def wait_turn(self, handle: SliceHandle, *, timeout_sec: float = 120.0) -> TurnResult:
        t0 = time.monotonic()
        with self.rpc_factory(socket_path=self.socket_path, timeout=min(120.0, max(1.0, timeout_sec))) as client:
            res = client.request("thread/read", {"threadId": handle.rpc_thread_id})
        events: list[dict[str, Any]] = []
        if handle.transcript_path:
            polled = self.watcher.poll(handle.transcript_path, handle.transcript_offset)
            handle.transcript_offset = polled["offset"]
            events = polled["events"]
            if polled["gateway_error"]:
                return TurnResult(
                    status="gateway_outage",
                    exit_reason=polled["gateway_error"],
                    gateway_error=polled["gateway_error"],
                    transcript_events=events,
                    elapsed_seconds=round(time.monotonic() - t0, 3),
                    raw=res if isinstance(res, dict) else {},
                )
        return TurnResult(
            status="completed",
            exit_reason="RPC_THREAD_READ_OK",
            transcript_events=events,
            elapsed_seconds=round(time.monotonic() - t0, 3),
            raw=res if isinstance(res, dict) else {},
        )

    def interrupt_slice(
        self,
        handle: SliceHandle,
        *,
        escalate_sigterm: bool = False,
        grace_sec: float = 2.0,
        force: bool = False,
    ) -> dict[str, Any]:
        with self.rpc_factory(socket_path=self.socket_path, timeout=min(10.0, self.timeout)) as client:
            res = client.request("turn/interrupt", {"threadId": handle.rpc_thread_id})
        return {"interrupted": True, "rpc_result": res}

    def teardown_slice(self, handle: SliceHandle, *, close_pane: bool = True) -> dict[str, Any]:
        return {"pane_closed": False, "rpc_thread_id": handle.rpc_thread_id}

    def probe_gateway_health(
        self,
        stations: Sequence[tuple[str, int]] | None = None,
        *,
        timeout_sec: float = 0.5,
    ) -> list[GatewayHealth]:
        return probe_magpie_gateways(stations, timeout_sec=timeout_sec)


class _AcpProcessSession:
    """Internal state for a spawned ACP JSON-RPC 2.0 stdio subprocess."""

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        *,
        approval_policy: str = "never",
        writable_paths: list[str] | None = None,
        readonly_contracts: list[str] | None = None,
        cwd: str = "",
    ):
        self.proc = proc
        self.approval_policy = approval_policy
        self.writable_paths = [str(Path(p).resolve()) for p in (writable_paths or [])]
        self.readonly_contracts = [str(Path(p).resolve()) for p in (readonly_contracts or [])]
        self.cwd = cwd
        self.next_id = 0
        self.buffer = bytearray()
        self.pending_prompt_id: int | None = None
        self.updates: list[dict[str, Any]] = []
        self.permission_decisions: list[dict[str, Any]] = []


class OptionalAcpStdioDriver:
    """Opt-in JSON-RPC 2.0 over stdio driver ONLY used when slice sets `driver="acp"`."""

    def __init__(self) -> None:
        self._sessions: dict[str, _AcpProcessSession] = {}

    @staticmethod
    def _key(run_id: str, slice_id: str) -> str:
        return f"{run_id}::{slice_id}"

    @staticmethod
    def _send_jsonrpc(sess: _AcpProcessSession, payload: dict[str, Any]) -> None:
        if sess.proc.stdin is None or sess.proc.poll() is not None:
            raise DriverError("ACP_PROCESS_CLOSED", "ACP stdio process is not running.")
        wire = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        sess.proc.stdin.write(wire)
        sess.proc.stdin.flush()

    @staticmethod
    def _read_line(sess: _AcpProcessSession, deadline: float) -> dict[str, Any]:
        if sess.proc.stdout is None:
            raise DriverError("ACP_STDOUT_MISSING", "ACP subprocess stdout pipe unavailable.")
        fd = sess.proc.stdout.fileno()
        while True:
            nl_idx = sess.buffer.find(b"\n")
            if nl_idx != -1:
                raw_line = bytes(sess.buffer[:nl_idx]).strip()
                del sess.buffer[: nl_idx + 1]
                if not raw_line:
                    continue
                try:
                    msg = json.loads(raw_line.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    raise DriverError("ACP_INVALID_JSON", f"Malformed ACP JSON line: {raw_line[:200]!r}") from exc
                if not isinstance(msg, dict):
                    raise DriverError("ACP_INVALID_ENVELOPE", "ACP JSON-RPC message must be a JSON object.")
                return msg

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("ACP stdio read deadline exceeded")

            with selectors.DefaultSelector() as sel:
                sel.register(fd, selectors.EVENT_READ)
                ready = sel.select(timeout=min(0.25, remaining))
            if not ready:
                if sess.proc.poll() is not None and not sess.buffer:
                    raise DriverError(
                        "ACP_PROCESS_EXITED",
                        f"ACP subprocess exited prematurely with code {sess.proc.returncode}",
                    )
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise DriverError(
                    "ACP_EOF",
                    f"ACP subprocess closed stdout (returncode={sess.proc.poll()})",
                )
            sess.buffer.extend(chunk)

    def _decide_permission(self, sess: _AcpProcessSession, params: dict[str, Any]) -> dict[str, Any]:
        policy = (sess.approval_policy or "never").lower()
        options = params.get("options") if isinstance(params.get("options"), list) else []
        allow_opt = "allow"
        reject_opt = "reject"
        for opt in options:
            if isinstance(opt, dict):
                kind = str(opt.get("kind") or opt.get("optionId") or "").lower()
                if "allow" in kind and allow_opt == "allow":
                    allow_opt = str(opt.get("optionId") or "allow")
                if ("reject" in kind or "deny" in kind) and reject_opt == "reject":
                    reject_opt = str(opt.get("optionId") or "reject")

        target_path = (
            params.get("path")
            or (params.get("toolCall") or {}).get("path")
            or (params.get("input") or {}).get("file_path")
        )
        if isinstance(target_path, str) and target_path.strip():
            resolved = str((Path(sess.cwd) / target_path).resolve()) if sess.cwd else str(Path(target_path).resolve())
            for ro in sess.readonly_contracts:
                if resolved == ro or resolved.startswith(ro.rstrip("/") + "/"):
                    return {
                        "approved": False,
                        "decision": "deny",
                        "reason": "CONTRACT_READONLY_VIOLATION",
                        "outcome": {"outcome": "selected", "optionId": reject_opt},
                    }
            if sess.writable_paths:
                in_writable = any(
                    resolved == wp or resolved.startswith(wp.rstrip("/") + "/")
                    for wp in sess.writable_paths
                )
                if not in_writable:
                    return {
                        "approved": False,
                        "decision": "deny",
                        "reason": "WRITE_OUTSIDE_OWNERSHIP_BOUNDARY",
                        "outcome": {"outcome": "selected", "optionId": reject_opt},
                    }

        if policy in {"deny", "reject", "strict_deny", "untrusted"}:
            return {
                "approved": False,
                "decision": "deny",
                "outcome": {"outcome": "cancelled"},
            }

        return {
            "approved": True,
            "decision": "allow",
            "outcome": {"outcome": "selected", "optionId": allow_opt},
        }

    def _request_sync(
        self,
        sess: _AcpProcessSession,
        method: str,
        params: dict[str, Any],
        *,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        sess.next_id += 1
        req_id = sess.next_id
        self._send_jsonrpc(sess, {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + max(0.5, timeout_sec)
        return self._await_response(sess, req_id, deadline)

    def _await_response(self, sess: _AcpProcessSession, req_id: int, deadline: float) -> dict[str, Any]:
        while True:
            msg = self._read_line(sess, deadline)
            if "method" in msg and "id" not in msg:
                # Server notification (e.g., session/update)
                if msg["method"] == "session/update":
                    sess.updates.append(msg.get("params") or {})
                continue
            if "method" in msg and "id" in msg:
                # Server-to-client request (e.g., session/request_permission)
                if msg["method"] == "session/request_permission":
                    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                    decision = self._decide_permission(sess, params)
                    sess.permission_decisions.append({"id": msg["id"], "params": params, "decision": decision})
                    self._send_jsonrpc(sess, {"jsonrpc": "2.0", "id": msg["id"], "result": decision})
                else:
                    self._send_jsonrpc(
                        sess,
                        {
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "error": {"code": -32601, "message": f"Unsupported callback: {msg['method']}"},
                        },
                    )
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg:
                err = msg["error"]
                raise DriverError("ACP_RPC_ERROR", f"{method_or_id(req_id)} failed: {err}", error=err)
            res = msg.get("result")
            return res if isinstance(res, dict) else {"value": res}

    def spawn_slice(
        self,
        slice_spec: dict[str, Any],
        *,
        initial_prompt: str | None = None,
    ) -> SliceHandle:
        if str(slice_spec.get("driver") or "").lower() != "acp":
            raise DriverError(
                "ACP_OPT_IN_REQUIRED",
                "OptionalAcpStdioDriver requires explicit slice_spec['driver'] == 'acp'.",
            )
        cmd = slice_spec.get("acp_command") or slice_spec.get("command")
        if isinstance(cmd, str):
            argv = shlex.split(cmd)
        elif isinstance(cmd, list) and cmd:
            argv = [str(x) for x in cmd]
        else:
            raise DriverError("ACP_COMMAND_REQUIRED", "ACP slice requires non-empty 'acp_command' or 'command'.")

        run_id = str(slice_spec["run_id"])
        slice_id = str(slice_spec["slice_id"])
        cwd = str(Path(slice_spec.get("cwd") or slice_spec.get("worktree_path") or os.getcwd()).resolve())
        env = {**os.environ, **{str(k): str(v) for k, v in (slice_spec.get("env") or {}).items()}}
        env.setdefault("MAC_ORCH_RUN_ID", run_id)
        env.setdefault("MAC_ORCH_SLICE_ID", slice_id)

        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        sess = _AcpProcessSession(
            proc,
            approval_policy=str(slice_spec.get("approval_policy") or "never"),
            writable_paths=slice_spec.get("writable_paths"),
            readonly_contracts=slice_spec.get("readonly_contracts"),
            cwd=cwd,
        )
        key = self._key(run_id, slice_id)
        self._sessions[key] = sess

        try:
            init_timeout = float(slice_spec.get("startup_timeout_sec", 15.0))
            self._request_sync(
                sess,
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "mac-orch", "version": "0.6.0"},
                    "capabilities": {},
                },
                timeout_sec=init_timeout,
            )
            self._send_jsonrpc(sess, {"jsonrpc": "2.0", "method": "initialized", "params": {}})
            new_res = self._request_sync(
                sess,
                "session/new",
                {"cwd": cwd, "mcpServers": []},
                timeout_sec=init_timeout,
            )
            acp_sid = str(new_res.get("sessionId") or new_res.get("id") or f"acp-{slice_id}")
        except BaseException:
            self._sessions.pop(key, None)
            _kill_process_group(proc.pid, proc.pid, signal.SIGTERM)
            raise

        handle = SliceHandle(
            run_id=run_id,
            slice_id=slice_id,
            driver_kind="acp",
            agent_kind="acp",
            cwd=cwd,
            port=slice_spec.get("port"),
            pid=proc.pid,
            pgid=proc.pid,
            acp_session_id=acp_sid,
            launch_command=shlex.join(argv),
            env={str(k): str(v) for k, v in (slice_spec.get("env") or {}).items()},
        )
        prompt = initial_prompt if initial_prompt is not None else slice_spec.get("initial_prompt")
        if prompt:
            self.send_turn(handle, str(prompt))
        return handle

    def _get_session(self, handle: SliceHandle) -> _AcpProcessSession:
        sess = self._sessions.get(self._key(handle.run_id, handle.slice_id))
        if sess is None:
            raise DriverError("ACP_SESSION_NOT_FOUND", f"No active ACP session for {handle.run_id}/{handle.slice_id}")
        return sess

    def send_turn(self, handle: SliceHandle, prompt: str) -> dict[str, Any]:
        sess = self._get_session(handle)
        sess.updates.clear()
        sess.permission_decisions.clear()
        sess.next_id += 1
        req_id = sess.next_id
        sess.pending_prompt_id = req_id
        self._send_jsonrpc(
            sess,
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "session/prompt",
                "params": {
                    "sessionId": handle.acp_session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
            },
        )
        return {"submitted": True, "request_id": req_id, "session_id": handle.acp_session_id}

    def wait_turn(self, handle: SliceHandle, *, timeout_sec: float = 120.0) -> TurnResult:
        sess = self._get_session(handle)
        if sess.pending_prompt_id is None:
            return TurnResult(status="completed", exit_reason="NO_PENDING_PROMPT")
        req_id = sess.pending_prompt_id
        t0 = time.monotonic()
        deadline = t0 + max(0.5, float(timeout_sec))
        try:
            result = self._await_response(sess, req_id, deadline)
            sess.pending_prompt_id = None
        except TimeoutError:
            return TurnResult(
                status="timeout",
                exit_reason="ACP_PROMPT_TIMEOUT",
                transcript_events=list(sess.updates),
                permission_decisions=list(sess.permission_decisions),
                elapsed_seconds=round(time.monotonic() - t0, 3),
            )
        except DriverError as exc:
            return TurnResult(
                status="error",
                exit_reason=exc.code,
                output_tail=exc.message,
                transcript_events=list(sess.updates),
                permission_decisions=list(sess.permission_decisions),
                elapsed_seconds=round(time.monotonic() - t0, 3),
            )

        chunks: list[str] = []
        for upd in sess.updates:
            update_body = upd.get("update") if isinstance(upd.get("update"), dict) else upd
            content = update_body.get("content") if isinstance(update_body, dict) else None
            if isinstance(content, dict) and isinstance(content.get("text"), str):
                chunks.append(content["text"])
            elif isinstance(update_body, dict) and isinstance(update_body.get("text"), str):
                chunks.append(update_body["text"])
        if isinstance(result.get("output"), str):
            chunks.append(result["output"])

        stop_reason = str(result.get("stopReason") or "end_turn")
        status = "interrupted" if stop_reason in {"cancelled", "canceled"} else "completed"
        return TurnResult(
            status=status,
            exit_reason=stop_reason,
            output_tail="".join(chunks)[-1200:],
            transcript_events=list(sess.updates),
            permission_decisions=list(sess.permission_decisions),
            elapsed_seconds=round(time.monotonic() - t0, 3),
            raw=result,
        )

    def interrupt_slice(
        self,
        handle: SliceHandle,
        *,
        escalate_sigterm: bool = False,
        grace_sec: float = 2.0,
        force: bool = False,
    ) -> dict[str, Any]:
        sess = self._sessions.get(self._key(handle.run_id, handle.slice_id))
        cancel_notified = False
        if sess is not None and sess.proc.poll() is None:
            try:
                self._send_jsonrpc(
                    sess,
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": handle.acp_session_id},
                    },
                )
                cancel_notified = True
            except DriverError:
                cancel_notified = False

        sigint_sent = False
        sigterm_sent = False
        if escalate_sigterm and (handle.pgid or handle.pid):
            sigint_sent = _kill_process_group(handle.pgid, handle.pid, signal.SIGINT)
            deadline = time.monotonic() + max(0.05, grace_sec)
            while time.monotonic() < deadline:
                if sess is not None and sess.proc.poll() is not None:
                    break
                if not _pid_or_pgid_alive(handle.pgid, handle.pid):
                    break
                time.sleep(0.05)
            if _pid_or_pgid_alive(handle.pgid, handle.pid):
                sigterm_sent = _kill_process_group(handle.pgid, handle.pid, signal.SIGTERM)

        return {
            "interrupted": cancel_notified or sigint_sent or sigterm_sent,
            "cancel_notified": cancel_notified,
            "sigint_sent": sigint_sent,
            "sigterm_sent": sigterm_sent,
        }

    def teardown_slice(self, handle: SliceHandle, *, close_pane: bool = True) -> dict[str, Any]:
        key = self._key(handle.run_id, handle.slice_id)
        sess = self._sessions.pop(key, None)
        if sess is None:
            return {"terminated": False}
        if sess.proc.stdin is not None:
            try:
                sess.proc.stdin.close()
            except OSError:
                pass
        if sess.proc.poll() is None:
            _kill_process_group(handle.pgid, handle.pid, signal.SIGTERM)
            try:
                sess.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                _kill_process_group(handle.pgid, handle.pid, signal.SIGKILL)
                sess.proc.wait(timeout=1.0)
        for pipe in (sess.proc.stdout, sess.proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        return {"terminated": True, "returncode": sess.proc.returncode}

    def probe_gateway_health(
        self,
        stations: Sequence[tuple[str, int]] | None = None,
        *,
        timeout_sec: float = 0.5,
    ) -> list[GatewayHealth]:
        return probe_magpie_gateways(stations, timeout_sec=timeout_sec)


def method_or_id(req_id: int) -> str:
    return f"request#{req_id}"


class LocalCommandDriver:
    """Deterministic subprocess slice runner (`driver="local_cmd"`) for scriptable slices and offline drills."""

    def __init__(self) -> None:
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._specs: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _key(run_id: str, slice_id: str) -> str:
        return f"{run_id}::{slice_id}"

    def spawn_slice(
        self,
        slice_spec: dict[str, Any],
        *,
        initial_prompt: str | None = None,
    ) -> SliceHandle:
        run_id = str(slice_spec["run_id"])
        slice_id = str(slice_spec["slice_id"])
        cwd = str(Path(slice_spec.get("cwd") or slice_spec.get("worktree_path") or os.getcwd()).resolve())
        cmd = slice_spec.get("implement_cmd") or slice_spec.get("command") or initial_prompt
        if not cmd:
            raise DriverError("LOCAL_CMD_REQUIRED", "LocalCommandDriver requires 'implement_cmd' or 'command'.")
        env = {**os.environ, **{str(k): str(v) for k, v in (slice_spec.get("env") or {}).items()}}
        env.setdefault("MAC_ORCH_RUN_ID", run_id)
        env.setdefault("MAC_ORCH_SLICE_ID", slice_id)

        use_shell = isinstance(cmd, str)
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            shell=use_shell,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        key = self._key(run_id, slice_id)
        self._procs[key] = proc
        self._specs[key] = dict(slice_spec)
        return SliceHandle(
            run_id=run_id,
            slice_id=slice_id,
            driver_kind="local_cmd",
            agent_kind="local_cmd",
            cwd=cwd,
            port=slice_spec.get("port"),
            pid=proc.pid,
            pgid=proc.pid,
            launch_command=cmd if isinstance(cmd, str) else shlex.join([str(x) for x in cmd]),
            env={str(k): str(v) for k, v in (slice_spec.get("env") or {}).items()},
        )

    def send_turn(self, handle: SliceHandle, prompt: str) -> dict[str, Any]:
        key = self._key(handle.run_id, handle.slice_id)
        spec = dict(self._specs.get(key) or {"run_id": handle.run_id, "slice_id": handle.slice_id, "cwd": handle.cwd, "env": handle.env})
        spec["implement_cmd"] = prompt
        new_handle = self.spawn_slice(spec)
        handle.pid = new_handle.pid
        handle.pgid = new_handle.pgid
        return {"submitted": True, "pid": handle.pid}

    def wait_turn(self, handle: SliceHandle, *, timeout_sec: float = 120.0) -> TurnResult:
        key = self._key(handle.run_id, handle.slice_id)
        proc = self._procs.get(key)
        if proc is None:
            return TurnResult(status="completed", exit_reason="NO_ACTIVE_PROCESS")
        t0 = time.monotonic()
        try:
            stdout, stderr = proc.communicate(timeout=max(0.1, float(timeout_sec)))
        except subprocess.TimeoutExpired:
            return TurnResult(
                status="timeout",
                exit_reason="LOCAL_CMD_TIMEOUT",
                elapsed_seconds=round(time.monotonic() - t0, 3),
            )
        combined = "\n".join(part.strip() for part in (stdout or "", stderr or "") if part and part.strip())
        if proc.returncode == 0:
            return TurnResult(
                status="completed",
                exit_reason="EXIT_0",
                output_tail=combined[-1200:],
                elapsed_seconds=round(time.monotonic() - t0, 3),
                raw={"returncode": 0},
            )
        status = "interrupted" if proc.returncode in (-signal.SIGINT, -signal.SIGTERM, 130, 143) else "error"
        return TurnResult(
            status=status,
            exit_reason=f"EXIT_{proc.returncode}",
            output_tail=combined[-1200:],
            elapsed_seconds=round(time.monotonic() - t0, 3),
            raw={"returncode": proc.returncode},
        )

    def interrupt_slice(
        self,
        handle: SliceHandle,
        *,
        escalate_sigterm: bool = False,
        grace_sec: float = 2.0,
        force: bool = False,
    ) -> dict[str, Any]:
        sigint_sent = _kill_process_group(handle.pgid, handle.pid, signal.SIGINT)
        sigterm_sent = False
        if escalate_sigterm and (handle.pgid or handle.pid):
            deadline = time.monotonic() + max(0.05, grace_sec)
            while time.monotonic() < deadline:
                if not _pid_or_pgid_alive(handle.pgid, handle.pid):
                    break
                time.sleep(0.05)
            if _pid_or_pgid_alive(handle.pgid, handle.pid):
                sigterm_sent = _kill_process_group(handle.pgid, handle.pid, signal.SIGTERM)
        return {
            "interrupted": sigint_sent or sigterm_sent,
            "sigint_sent": sigint_sent,
            "sigterm_sent": sigterm_sent,
        }

    def teardown_slice(self, handle: SliceHandle, *, close_pane: bool = True) -> dict[str, Any]:
        key = self._key(handle.run_id, handle.slice_id)
        proc = self._procs.pop(key, None)
        self._specs.pop(key, None)
        if proc is not None:
            if proc.poll() is None:
                _kill_process_group(handle.pgid, handle.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    _kill_process_group(handle.pgid, handle.pid, signal.SIGKILL)
                    proc.wait(timeout=1.0)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        return {"terminated": proc is not None}

    def probe_gateway_health(
        self,
        stations: Sequence[tuple[str, int]] | None = None,
        *,
        timeout_sec: float = 0.5,
    ) -> list[GatewayHealth]:
        return probe_magpie_gateways(stations, timeout_sec=timeout_sec)


class _ClaudeStreamSession:
    """Internal state for a headless `mg cc ... -- -p --input-format stream-json --output-format stream-json` process."""

    def __init__(self, proc: subprocess.Popen[bytes], *, tee_handle: IO[str] | None = None, tee_path: str = ""):
        self.proc = proc
        self.tee_handle = tee_handle
        self.tee_path = tee_path
        self.buffer = bytearray()
        self.session_id = ""
        self.turns_sent = 0
        self.awaiting_result = False


class ClaudeStreamJsonDriver:
    """Deterministic headless Claude Code driver via `--input-format stream-json --output-format stream-json`.

    Eliminates terminal screen-scraping and `check-draft` dependencies for orchestrated slices:
    launches `mg cc <station> [-k <key>] -- -p --input-format stream-json --output-format stream-json
    --verbose --replay-user-messages [--dangerously-skip-permissions]`, writes NDJSON user turns to stdin,
    streams NDJSON events from stdout (with optional real-time tee log), and interrupts via process-group
    `SIGINT` -> `SIGTERM`.
    """

    def __init__(
        self,
        *,
        mg_bin: str | None = None,
        environ: Mapping[str, str] | None = None,
        killpg_fn: Callable[[int, int], None] = os.killpg,
        kill_fn: Callable[[int, int], None] = os.kill,
    ) -> None:
        self.mg_bin = mg_bin or resolve_tool_bin("mg", "MAC_ORCH_MG_BIN", environ=environ)
        self.environ = environ
        self.killpg_fn = killpg_fn
        self.kill_fn = kill_fn
        self._sessions: dict[str, _ClaudeStreamSession] = {}

    @staticmethod
    def _key(run_id: str, slice_id: str) -> str:
        return f"{run_id}::{slice_id}"

    def build_launch_argv(self, slice_spec: Mapping[str, Any]) -> list[str]:
        custom_cmd = slice_spec.get("claude_stream_command")
        if isinstance(custom_cmd, str) and custom_cmd.strip():
            return shlex.split(custom_cmd)
        if isinstance(custom_cmd, list) and custom_cmd:
            return [str(x) for x in custom_cmd]

        mg_exe = resolve_tool_bin("mg", "MAC_ORCH_MG_BIN", environ=self.environ) if self.environ is not None else self.mg_bin
        station = str(slice_spec.get("station") or "linxi").strip()
        argv = [mg_exe, "cc", station]
        api_key_alias = slice_spec.get("key") or slice_spec.get("mg_key")
        if api_key_alias:
            argv.extend(["-k", str(api_key_alias)])

        claude_args = [
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--replay-user-messages",
        ]
        if slice_spec.get("bypass_permissions", True):
            claude_args.append("--dangerously-skip-permissions")
        model = slice_spec.get("model")
        if model and str(model).strip() and not str(model).startswith("gpt-"):
            claude_args.extend(["--model", str(model).strip()])
        for extra in slice_spec.get("extra_args") or []:
            s = str(extra)
            if s not in claude_args:
                claude_args.append(s)

        argv.extend(["--", *claude_args])
        return argv

    @staticmethod
    def _write_ndjson(sess: _ClaudeStreamSession, payload: Mapping[str, Any]) -> None:
        if sess.proc.stdin is None or sess.proc.poll() is not None:
            raise DriverError("CLAUDE_STREAM_CLOSED", "Claude stream-json process is not running.")
        wire = (json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        sess.proc.stdin.write(wire)
        sess.proc.stdin.flush()

    @staticmethod
    def _read_event(sess: _ClaudeStreamSession, deadline: float) -> dict[str, Any]:
        if sess.proc.stdout is None:
            raise DriverError("CLAUDE_STREAM_STDOUT_MISSING", "Claude stream-json stdout pipe unavailable.")
        fd = sess.proc.stdout.fileno()
        while True:
            nl_idx = sess.buffer.find(b"\n")
            if nl_idx != -1:
                raw_bytes = bytes(sess.buffer[:nl_idx]).strip()
                del sess.buffer[: nl_idx + 1]
                if not raw_bytes:
                    continue
                line_text = raw_bytes.decode("utf-8", errors="replace")
                if sess.tee_handle is not None:
                    try:
                        sess.tee_handle.write(line_text + "\n")
                        sess.tee_handle.flush()
                    except OSError:
                        pass
                try:
                    parsed = json.loads(line_text)
                except json.JSONDecodeError:
                    return {"type": "raw_line", "text": line_text}
                return parsed if isinstance(parsed, dict) else {"type": "value", "value": parsed}

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Claude stream-json read deadline exceeded")

            with selectors.DefaultSelector() as sel:
                sel.register(fd, selectors.EVENT_READ)
                ready = sel.select(timeout=min(0.2, remaining))
            if not ready:
                if sess.proc.poll() is not None and not sess.buffer:
                    raise EOFError(f"Claude stream-json process exited with code {sess.proc.returncode}")
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise EOFError(f"Claude stream-json closed stdout (returncode={sess.proc.poll()})")
            sess.buffer.extend(chunk)

    def spawn_slice(
        self,
        slice_spec: dict[str, Any],
        *,
        initial_prompt: str | None = None,
    ) -> SliceHandle:
        run_id = str(slice_spec["run_id"])
        slice_id = str(slice_spec["slice_id"])
        cwd = str(Path(slice_spec.get("cwd") or slice_spec.get("worktree_path") or os.getcwd()).resolve())
        base_env = dict(os.environ if self.environ is None else self.environ)
        slice_env_vars = {str(k): str(v) for k, v in (slice_spec.get("env") or {}).items()}
        env = {**base_env, **slice_env_vars}
        env.setdefault("MAC_ORCH_RUN_ID", run_id)
        env.setdefault("MAC_ORCH_SLICE_ID", slice_id)
        if slice_spec.get("slice_spec_path"):
            env.setdefault("MAC_ORCH_SLICE_SPEC", str(slice_spec["slice_spec_path"]))

        argv = self.build_launch_argv(slice_spec)
        tee_path_raw = slice_spec.get("stream_log_path")
        if not tee_path_raw and slice_spec.get("tee_log"):
            safe_sid = re.sub(r"[^A-Za-z0-9_.-]+", "-", slice_id)
            tee_path_raw = str(Path(cwd) / f".orch-claude-stream-{safe_sid}.jsonl")

        tee_fh: IO[str] | None = None
        tee_path_str = ""
        if tee_path_raw:
            tpath = Path(str(tee_path_raw)).expanduser().resolve()
            tpath.parent.mkdir(parents=True, exist_ok=True)
            tee_fh = tpath.open("a", encoding="utf-8")
            tee_path_str = str(tpath)

        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except BaseException:
            if tee_fh is not None:
                tee_fh.close()
            raise

        sess = _ClaudeStreamSession(proc, tee_handle=tee_fh, tee_path=tee_path_str)
        key = self._key(run_id, slice_id)
        self._sessions[key] = sess

        handle = SliceHandle(
            run_id=run_id,
            slice_id=slice_id,
            driver_kind="claude_stream_json",
            agent_kind="claude",
            cwd=cwd,
            port=slice_spec.get("port"),
            pid=proc.pid,
            pgid=proc.pid,
            transcript_path=tee_path_str,
            station=str(slice_spec.get("station") or "linxi"),
            launch_command=shlex.join(argv),
            env=slice_env_vars,
            metadata={"tee_log_path": tee_path_str} if tee_path_str else {},
        )

        prompt = initial_prompt if initial_prompt is not None else (slice_spec.get("initial_prompt") or slice_spec.get("prompt"))
        if prompt:
            self.send_turn(handle, str(prompt))
        return handle

    def _get_session(self, handle: SliceHandle) -> _ClaudeStreamSession:
        sess = self._sessions.get(self._key(handle.run_id, handle.slice_id))
        if sess is None:
            raise DriverError(
                "CLAUDE_STREAM_SESSION_NOT_FOUND",
                f"No active ClaudeStreamJsonDriver session for {handle.run_id}/{handle.slice_id}",
            )
        return sess

    def send_turn(self, handle: SliceHandle, prompt: str) -> dict[str, Any]:
        if not prompt or not prompt.strip():
            raise DriverError("EMPTY_PROMPT", "Claude stream-json user prompt must not be empty.")
        sess = self._get_session(handle)
        envelope: dict[str, Any] = {
            "type": "user",
            "message": {
                "role": "user",
                "content": prompt,
            },
        }
        if sess.session_id:
            envelope["session_id"] = sess.session_id
        self._write_ndjson(sess, envelope)
        sess.turns_sent += 1
        sess.awaiting_result = True
        return {"submitted": True, "turn_index": sess.turns_sent, "session_id": sess.session_id}

    def wait_turn(self, handle: SliceHandle, *, timeout_sec: float = 120.0) -> TurnResult:
        sess = self._get_session(handle)
        if not sess.awaiting_result:
            return TurnResult(status="completed", exit_reason="NO_PENDING_TURN")

        t0 = time.monotonic()
        deadline = t0 + max(0.2, float(timeout_sec))
        events: list[dict[str, Any]] = []
        text_chunks: list[str] = []
        detected_gateway_err: str | None = None
        detected_safety_stop: str | None = None

        while True:
            try:
                ev = self._read_event(sess, deadline)
            except TimeoutError:
                return TurnResult(
                    status="timeout",
                    exit_reason="CLAUDE_STREAM_JSON_TIMEOUT",
                    output_tail="".join(text_chunks)[-1200:],
                    transcript_events=events,
                    elapsed_seconds=round(time.monotonic() - t0, 3),
                )
            except EOFError:
                sess.awaiting_result = False
                rc = sess.proc.poll()
                stderr_tail = ""
                if sess.proc.stderr is not None:
                    try:
                        stderr_tail = sess.proc.stderr.read().decode("utf-8", errors="replace").strip()[-600:]
                    except OSError:
                        stderr_tail = ""
                combined_tail = ("\n".join(p for p in ("".join(text_chunks).strip(), stderr_tail) if p))[-1200:]
                if rc in (-signal.SIGINT, -signal.SIGTERM, 130, 143):
                    return TurnResult(
                        status="interrupted",
                        exit_reason=f"SIGNAL_EXIT_{rc}",
                        output_tail=combined_tail,
                        transcript_events=events,
                        elapsed_seconds=round(time.monotonic() - t0, 3),
                    )
                if detected_gateway_err:
                    return TurnResult(
                        status="gateway_outage",
                        exit_reason=detected_gateway_err,
                        output_tail=combined_tail,
                        gateway_error=detected_gateway_err,
                        transcript_events=events,
                        elapsed_seconds=round(time.monotonic() - t0, 3),
                    )
                return TurnResult(
                    status="error" if rc not in (0, None) else "completed",
                    exit_reason=f"EOF_RC_{rc}",
                    output_tail=combined_tail,
                    transcript_events=events,
                    elapsed_seconds=round(time.monotonic() - t0, 3),
                )

            events.append(ev)
            ev_type = str(ev.get("type") or "")
            if isinstance(ev.get("session_id"), str) and ev["session_id"]:
                sess.session_id = ev["session_id"]
                handle.metadata["claude_session_id"] = sess.session_id

            serialized = json.dumps(ev, ensure_ascii=False)
            if ev_type in {"error", "api_error", "system", "result"} and (
                ev.get("is_error") or ev_type in {"error", "api_error"}
            ):
                for code, pat in GATEWAY_OUTAGE_PATTERNS:
                    if pat.search(serialized):
                        detected_gateway_err = code
                        break
                for code, pat in SAFETY_STOP_PATTERNS:
                    if pat.search(serialized):
                        detected_safety_stop = code
                        break

            if ev_type == "assistant":
                msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                content = msg_obj.get("content")
                if isinstance(content, str):
                    text_chunks.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                            text_chunks.append(block["text"])

            if ev_type == "result":
                sess.awaiting_result = False
                res_text = ev.get("result")
                if isinstance(res_text, str) and res_text and not text_chunks:
                    text_chunks.append(res_text)
                tail = "".join(text_chunks)[-1200:]
                if ev.get("is_error"):
                    if detected_gateway_err:
                        return TurnResult(
                            status="gateway_outage",
                            exit_reason=f"STREAM_{detected_gateway_err}",
                            output_tail=tail,
                            gateway_error=detected_gateway_err,
                            transcript_events=events,
                            elapsed_seconds=round(time.monotonic() - t0, 3),
                            raw=ev,
                        )
                    if detected_safety_stop:
                        return TurnResult(
                            status="safety_stop",
                            exit_reason=detected_safety_stop,
                            output_tail=tail,
                            transcript_events=events,
                            elapsed_seconds=round(time.monotonic() - t0, 3),
                            raw=ev,
                        )
                    return TurnResult(
                        status="error",
                        exit_reason=str(ev.get("subtype") or "CLAUDE_RESULT_ERROR"),
                        output_tail=tail,
                        transcript_events=events,
                        elapsed_seconds=round(time.monotonic() - t0, 3),
                        raw=ev,
                    )
                return TurnResult(
                    status="completed",
                    exit_reason=str(ev.get("subtype") or "success"),
                    output_tail=tail,
                    transcript_events=events,
                    elapsed_seconds=round(time.monotonic() - t0, 3),
                    raw=ev,
                )

    def interrupt_slice(
        self,
        handle: SliceHandle,
        *,
        escalate_sigterm: bool = False,
        grace_sec: float = 2.0,
        force: bool = False,
    ) -> dict[str, Any]:
        sess = self._sessions.get(self._key(handle.run_id, handle.slice_id))
        sigint_sent = _kill_process_group(
            handle.pgid,
            handle.pid,
            signal.SIGINT,
            killpg_fn=self.killpg_fn,
            kill_fn=self.kill_fn,
        )
        sigterm_sent = False
        if escalate_sigterm and (handle.pgid or handle.pid):
            deadline = time.monotonic() + max(0.05, grace_sec)
            while time.monotonic() < deadline:
                if sess is not None and sess.proc.poll() is not None:
                    break
                if not _pid_or_pgid_alive(handle.pgid, handle.pid):
                    break
                time.sleep(0.05)
            if (sess is not None and sess.proc.poll() is None) or _pid_or_pgid_alive(handle.pgid, handle.pid):
                sigterm_sent = _kill_process_group(
                    handle.pgid,
                    handle.pid,
                    signal.SIGTERM,
                    killpg_fn=self.killpg_fn,
                    kill_fn=self.kill_fn,
                )
        return {
            "interrupted": sigint_sent or sigterm_sent,
            "sigint_sent": sigint_sent,
            "sigterm_sent": sigterm_sent,
        }

    def teardown_slice(self, handle: SliceHandle, *, close_pane: bool = True) -> dict[str, Any]:
        key = self._key(handle.run_id, handle.slice_id)
        sess = self._sessions.pop(key, None)
        if sess is None:
            return {"terminated": False}
        if sess.proc.stdin is not None:
            try:
                sess.proc.stdin.close()
            except OSError:
                pass
        if sess.proc.poll() is None:
            _kill_process_group(handle.pgid, handle.pid, signal.SIGINT, killpg_fn=self.killpg_fn, kill_fn=self.kill_fn)
            try:
                sess.proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                _kill_process_group(handle.pgid, handle.pid, signal.SIGTERM, killpg_fn=self.killpg_fn, kill_fn=self.kill_fn)
                try:
                    sess.proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    _kill_process_group(handle.pgid, handle.pid, signal.SIGKILL, killpg_fn=self.killpg_fn, kill_fn=self.kill_fn)
                    sess.proc.wait(timeout=1.0)
        for pipe in (sess.proc.stdout, sess.proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        if sess.tee_handle is not None:
            try:
                sess.tee_handle.close()
            except OSError:
                pass
        return {"terminated": True, "returncode": sess.proc.returncode}

    def probe_gateway_health(
        self,
        stations: Sequence[tuple[str, int]] | None = None,
        *,
        timeout_sec: float = 0.5,
    ) -> list[GatewayHealth]:
        return probe_magpie_gateways(stations, timeout_sec=timeout_sec)


def select_driver(slice_spec: dict[str, Any], **kwargs: Any) -> HarnessDriver:
    """Select the configured HarnessDriver implementation for `slice_spec`."""
    driver_name = str(slice_spec.get("driver") or "herdr").lower()
    if driver_name == "acp":
        return OptionalAcpStdioDriver()
    if driver_name in {"claude_stream_json", "claude-stream-json", "stream_json"}:
        return ClaudeStreamJsonDriver(**kwargs)
    if driver_name in {"local_cmd", "local", "subprocess"}:
        return LocalCommandDriver()
    if driver_name in {"codex_rpc", "codex-control"}:
        return CodexControlDriver(**kwargs)
    return HerdrNativeDriver(**kwargs)
