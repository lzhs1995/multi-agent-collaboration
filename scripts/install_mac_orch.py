#!/usr/bin/env python3
"""Explicit, human-gated installer & verifier for `mac-orch` (`~/.local/bin/mac-orch`).

Never runs automatically on import or test discovery. Separates three distinct
evidence layers per anti-blackbox engineering rules:
1. `source_present`: `scripts/mac_orch.py` exists in the repository/release tree.
2. `file_written` (`已写文件`): `<bin_dir>/mac-orch` wrapper exists and points to target `mac_orch.py`.
3. `entrypoint_smoke_passed` (`真实入口实测`): `<bin_dir>/mac-orch rollback-info --json` executes end-to-end with exit 0.

Modes:
  --check     Read-only inspection of current installation & smoke state (default; 0 writes)
  --dry-run   Print planned wrapper script, target path, and lock path (0 writes)
  --apply     Acquire `~/.local/state/multi-agent-collaboration/install.lock`, write wrapper
              atomically, and run end-to-end entrypoint smoke check (requires explicit human
              confirmation when targeting the live user `$HOME`)
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
from typing import Any, Callable, Mapping, Sequence


AGENT_ENV_MARKERS: tuple[str, ...] = (
    "HERDR_ENV",
    "HERDR_PANE_ID",
    "CLAUDECODE",
    "CODEX_SANDBOX",
    "CODEX_CI",
    "ANTIGRAVITY_CLI",
    "MAC_ORCH_SLICE_ID",
)


class InstallError(RuntimeError):
    """Raised when installation preconditions or human-authorization gates fail."""

    def __init__(self, code: str, message: str, **details: Any):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_wrapper_script(mac_orch_script: Path, *, python_bin: str | None = None) -> str:
    py_exe = python_bin or sys.executable
    return (
        "#!/bin/sh\n"
        "# Installed by scripts/install_mac_orch.py (mac-orch v0.6.0)\n"
        f"exec {shlex.quote(str(py_exe))} -I -B {shlex.quote(str(mac_orch_script.resolve()))} \"$@\"\n"
    )


def _probe_entrypoint_smoke(
    wrapper_path: Path,
    *,
    home_dir: Path,
    timeout_sec: float = 10.0,
) -> dict[str, Any]:
    if not wrapper_path.is_file() or not os.access(wrapper_path, os.X_OK):
        return {
            "entrypoint_smoke_passed": False,
            "returncode": None,
            "reason": "WRAPPER_MISSING_OR_NOT_EXECUTABLE",
        }
    env = dict(os.environ)
    env["HOME"] = str(home_dir)
    try:
        proc = subprocess.run(
            [str(wrapper_path), "rollback-info", "--json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "entrypoint_smoke_passed": False,
            "returncode": None,
            "reason": f"SMOKE_EXEC_ERROR:{exc}",
        }

    if proc.returncode != 0:
        return {
            "entrypoint_smoke_passed": False,
            "returncode": proc.returncode,
            "reason": (proc.stderr or proc.stdout or "").strip()[:300] or f"EXIT_{proc.returncode}",
        }
    try:
        parsed = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {
            "entrypoint_smoke_passed": False,
            "returncode": proc.returncode,
            "reason": "INVALID_JSON_STDOUT",
        }
    ok = isinstance(parsed, dict) and "rollback_script" in parsed
    return {
        "entrypoint_smoke_passed": ok,
        "returncode": proc.returncode,
        "reason": "OK" if ok else "UNEXPECTED_JSON_PAYLOAD",
    }


def check_installation(
    *,
    home_dir: Path,
    bin_dir: Path,
    source_script: Path,
    python_bin: str | None = None,
) -> dict[str, Any]:
    """Read-only inspection: never creates directories, lock files, or wrappers."""
    source_resolved = source_script.resolve()
    source_present = source_resolved.is_file()
    wrapper_path = bin_dir / "mac-orch"
    expected_content = build_wrapper_script(source_resolved, python_bin=python_bin).encode("utf-8")

    file_written = wrapper_path.is_file() and not wrapper_path.is_symlink()
    actual_sha256: str | None = None
    points_to_source = False
    if file_written:
        raw = wrapper_path.read_bytes()
        actual_sha256 = _sha256_bytes(raw)
        points_to_source = str(source_resolved) in raw.decode("utf-8", errors="replace")

    smoke = (
        _probe_entrypoint_smoke(wrapper_path, home_dir=home_dir)
        if file_written
        else {
            "entrypoint_smoke_passed": False,
            "returncode": None,
            "reason": "WRAPPER_NOT_INSTALLED",
        }
    )

    if file_written and points_to_source and smoke["entrypoint_smoke_passed"]:
        status = "INSTALLED_AND_VERIFIED"
    elif file_written:
        status = "FILE_WRITTEN_NEEDS_VERIFICATION"
    else:
        status = "NOT_INSTALLED"

    return {
        "schema": "mac-orch-install-check-v1",
        "mode": "check",
        "status": status,
        "source_script": str(source_resolved),
        "source_present": source_present,
        "target_wrapper": str(wrapper_path),
        "lock_path": str(home_dir / ".local/state/multi-agent-collaboration/install.lock"),
        "evidence_layers": {
            "source_present": source_present,
            "file_written": file_written,
            "points_to_this_source": points_to_source,
            "entrypoint_smoke_passed": bool(smoke["entrypoint_smoke_passed"]),
        },
        "expected_wrapper_sha256": _sha256_bytes(expected_content),
        "actual_wrapper_sha256": actual_sha256,
        "smoke": smoke,
    }


def _verify_human_install_authorization(
    *,
    target_home: Path,
    real_home: Path,
    approval_file: str | Path | None,
    sandbox_yes: bool,
    environ: Mapping[str, str],
    stdin_isatty: bool,
    stdout_isatty: bool,
    input_fn: Callable[[str], str] = input,
) -> str:
    """Enforce explicit human authorization when writing into the real user HOME."""
    targeting_real_home = target_home.resolve() == real_home.resolve()
    if not targeting_real_home and sandbox_yes:
        return "SANDBOX_ISOLATED_HOME_APPROVED"

    if approval_file:
        ap = Path(approval_file).expanduser().resolve()
        if not ap.is_file():
            raise InstallError("APPROVAL_FILE_MISSING", f"Approval file does not exist: {ap}")
        doc = json.loads(ap.read_text(encoding="utf-8"))
        if (
            isinstance(doc, dict)
            and doc.get("approved_by_human") is True
            and doc.get("action") == "install_mac_orch"
            and Path(str(doc.get("target_home") or "")).expanduser().resolve() == target_home.resolve()
        ):
            return f"HUMAN_APPROVAL_FILE:{ap}"
        raise InstallError("INVALID_APPROVAL_FILE", f"Approval file lacks valid human install grant: {ap}")

    active_agent_vars = [k for k in AGENT_ENV_MARKERS if str(environ.get(k) or "").strip()]
    if active_agent_vars or not (stdin_isatty and stdout_isatty):
        raise InstallError(
            "HUMAN_APPROVAL_REQUIRED",
            "Refusing unattended/agent `--apply` into live HOME; run interactively in a human terminal or supply a user-signed `--approval-file`.",
            agent_env=active_agent_vars,
        )

    reply = input_fn(f"Type INSTALL mac-orch to install wrapper into {target_home / '.local/bin/mac-orch'}: ").strip()
    if reply != "INSTALL mac-orch":
        raise InstallError("HUMAN_CONFIRMATION_DECLINED", "Interactive confirmation did not match 'INSTALL mac-orch'.")
    return "INTERACTIVE_HUMAN_TTY_CONFIRMED"


def apply_installation(
    *,
    home_dir: Path,
    bin_dir: Path,
    source_script: Path,
    python_bin: str | None = None,
    approval_file: str | Path | None = None,
    sandbox_yes: bool = False,
    real_home: Path | None = None,
    environ: Mapping[str, str] | None = None,
    stdin_isatty: bool | None = None,
    stdout_isatty: bool | None = None,
    input_fn: Callable[[str], str] = input,
) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    actual_real_home = (real_home or Path(os.path.expanduser("~"))).resolve()
    source_resolved = source_script.resolve()
    if not source_resolved.is_file():
        raise InstallError("SOURCE_SCRIPT_MISSING", f"Cannot find mac_orch.py at {source_resolved}")

    auth_mode = _verify_human_install_authorization(
        target_home=home_dir,
        real_home=actual_real_home,
        approval_file=approval_file,
        sandbox_yes=sandbox_yes,
        environ=env,
        stdin_isatty=sys.stdin.isatty() if stdin_isatty is None else stdin_isatty,
        stdout_isatty=sys.stdout.isatty() if stdout_isatty is None else stdout_isatty,
        input_fn=input_fn,
    )

    lock_path = home_dir / ".local/state/multi-agent-collaboration/install.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    wrapper_path = bin_dir / "mac-orch"
    wrapper_bytes = build_wrapper_script(source_resolved, python_bin=python_bin).encode("utf-8")

    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        fd, tmp_name = tempfile.mkstemp(dir=str(bin_dir), prefix=".mac-orch.", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as out_fh:
                out_fh.write(wrapper_bytes)
                out_fh.flush()
                os.fchmod(out_fh.fileno(), 0o755)
                os.fsync(out_fh.fileno())
            os.replace(tmp_path, wrapper_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    file_written = wrapper_path.is_file() and wrapper_path.read_bytes() == wrapper_bytes
    smoke = _probe_entrypoint_smoke(wrapper_path, home_dir=home_dir)
    verified = bool(file_written and smoke["entrypoint_smoke_passed"])
    return {
        "schema": "mac-orch-install-receipt-v1",
        "mode": "apply",
        "status": "INSTALLED_AND_VERIFIED" if verified else "FILE_WRITTEN_SMOKE_FAILED",
        "authorization": auth_mode,
        "lock_path": str(lock_path),
        "source_script": str(source_resolved),
        "target_wrapper": str(wrapper_path),
        "wrapper_sha256": _sha256_bytes(wrapper_bytes),
        "evidence_layers": {
            "file_written": file_written,
            "entrypoint_smoke_passed": bool(smoke["entrypoint_smoke_passed"]),
        },
        "smoke": smoke,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Read-only check of wrapper and entrypoint smoke (default)")
    mode.add_argument("--dry-run", action="store_true", help="Print planned wrapper and lock path without writing")
    mode.add_argument("--apply", action="store_true", help="Atomically install wrapper under install.lock")
    p.add_argument("--home", default=None, help="Target HOME directory (default: current HOME)")
    p.add_argument("--bin-dir", default=None, help="Target bin directory (default: <home>/.local/bin)")
    p.add_argument(
        "--source-script",
        default=str(Path(__file__).resolve().with_name("mac_orch.py")),
        help="Path to target scripts/mac_orch.py",
    )
    p.add_argument("--python-bin", default=sys.executable, help="Python interpreter for wrapper exec line")
    p.add_argument("--approval-file", default=None, help="Path to user-signed JSON approval receipt")
    p.add_argument(
        "--yes",
        action="store_true",
        help="Confirm non-interactive installation ONLY when --home points to an isolated non-live sandbox directory",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    home_dir = Path(args.home).expanduser().resolve() if args.home else Path.home().resolve()
    bin_dir = Path(args.bin_dir).expanduser().resolve() if args.bin_dir else (home_dir / ".local/bin")
    source_script = Path(args.source_script).expanduser().resolve()

    try:
        if args.dry_run:
            wrapper_text = build_wrapper_script(source_script, python_bin=args.python_bin)
            payload = {
                "schema": "mac-orch-install-dry-run-v1",
                "mode": "dry-run",
                "source_script": str(source_script),
                "target_wrapper": str(bin_dir / "mac-orch"),
                "lock_path": str(home_dir / ".local/state/multi-agent-collaboration/install.lock"),
                "wrapper_preview": wrapper_text,
                "wrapper_sha256": _sha256_bytes(wrapper_text.encode("utf-8")),
                "writes_performed": False,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        if args.apply:
            receipt = apply_installation(
                home_dir=home_dir,
                bin_dir=bin_dir,
                source_script=source_script,
                python_bin=args.python_bin,
                approval_file=args.approval_file,
                sandbox_yes=bool(args.yes),
            )
            print(json.dumps(receipt, ensure_ascii=False, indent=2))
            return 0 if receipt["status"] == "INSTALLED_AND_VERIFIED" else 1

        report = check_installation(
            home_dir=home_dir,
            bin_dir=bin_dir,
            source_script=source_script,
            python_bin=args.python_bin,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    except InstallError as exc:
        print(
            json.dumps(
                {"status": "BLOCKED", "code": exc.code, "message": exc.message, "details": exc.details},
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
