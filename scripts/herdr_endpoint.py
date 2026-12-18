"""Select an existing local Herdr endpoint. No attach, start, rename or retry."""
from __future__ import annotations

from dataclasses import dataclass, field
import errno
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import time
from typing import Any


# Darwin sockaddr_un.sun_path[104] must also fit the terminating NUL.
SUN_PATH_BYTES = 104
JSON_LIMIT = 1024 * 1024
STDERR_CLASSIFY_LIMIT = 4096


class EndpointError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def failure_code(stderr) -> str:
    """Classify bounded diagnostics from a failed command, never returning its text."""
    if not isinstance(stderr, (bytes, str)):
        return "SOURCE_UNAVAILABLE"
    sample = stderr[:STDERR_CLASSIFY_LIMIT]
    if isinstance(sample, bytes):
        sample = sample.decode("utf-8", "replace")
    sample = sample.lower()
    for pattern, code in (
        (r"operation not permitted|permission ?denied|eperm|eacces|(?:errno|os error) (?:1|13)",
         "CALLER_ACCESS_DENIED"),
        (r"connection refused|econnrefused", "CONNECTION_REFUSED"),
        (r"no such file or directory|enoent|socket missing", "SOCKET_MISSING"),
        (r"timed out|timeout|etimedout", "TIMEOUT"),
        (r"server[ _]not[ _]running", "SERVER_NOT_RUNNING"),
    ):
        if re.search(r"\b(?:" + pattern + r")\b", sample):
            return code
    return "SOURCE_UNAVAILABLE"


def _os_failure(exc, fallback):
    if isinstance(exc, PermissionError) or exc.errno in (errno.EPERM, errno.EACCES):
        return "CALLER_ACCESS_DENIED"
    if exc.errno == errno.ETIMEDOUT:
        return "TIMEOUT"
    if exc.errno == errno.ECONNREFUSED:
        return "CONNECTION_REFUSED"
    return fallback


def read_bounded(argv, *, deadline, limit, env=None):
    """Drain both pipes under one deadline. Keep only the first 4 KiB of private stderr."""
    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        return seconds

    remaining()
    data = bytearray()
    diagnostic = bytearray()
    try:
        with subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, bufsize=0) as child:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(child.stdout, selectors.EVENT_READ)
                    selector.register(child.stderr, selectors.EVENT_READ)
                    while selector.get_map():
                        ready = selector.select(remaining())
                        if not ready:
                            raise subprocess.TimeoutExpired(argv, 0)
                        for key, _ in ready:
                            out = key.fileobj is child.stdout
                            size = min(65536, limit + 1 - len(data)) if out else 65536
                            chunk = os.read(key.fd, size)
                            if not chunk:
                                selector.unregister(key.fileobj)
                            elif out:
                                data.extend(chunk)
                                if len(data) > limit:
                                    raise EndpointError("LIMIT_EXCEEDED")
                            elif len(diagnostic) < STDERR_CLASSIFY_LIMIT:
                                diagnostic.extend(chunk[:STDERR_CLASSIFY_LIMIT - len(diagnostic)])
                rc = child.wait(timeout=remaining())
            finally:
                if child.poll() is None:
                    child.kill()
    except PermissionError:
        raise EndpointError("CALLER_ACCESS_DENIED") from None
    if rc:
        raise EndpointError(failure_code(bytes(diagnostic)))
    return bytes(data)


def _session(name: str) -> str:
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_.-]{0,63}", name)
            or name in (".", "..")):
        raise EndpointError("INVALID_SESSION_SELECTOR")
    return name


def _absolute(raw: str) -> Path:
    if (not isinstance(raw, str) or not raw.startswith("/") or raw.startswith("//")
            or any(c in raw for c in "\0\n\r") or ".." in Path(raw).parts or str(Path(raw)) != raw):
        raise EndpointError("INVALID_SOCKET_PATH")
    return Path(raw)


def _inherited(raw: str) -> tuple[str, Path]:
    path = _absolute(raw)
    if path.name == "herdr.sock":
        if path.parent.parent.name == "sessions" and path.parent.parent.parent.name == "herdr":
            name = _session(path.parent.name)
            if name != "default":
                return name, path.parents[3]
        elif path.parent.name == "herdr":
            return "default", path.parent.parent
    raise EndpointError("UNVERIFIED_SOCKET_LAYOUT")


def current_session(explicit=None, environ=None) -> str:
    env = os.environ if environ is None else environ
    if explicit is not None:
        return _session(explicit)
    name = env.get("HERDR_SESSION")
    if env.get("HERDR_SOCKET_PATH"):
        inherited, _ = _inherited(env["HERDR_SOCKET_PATH"])
        if name and name != inherited:
            raise EndpointError("SESSION_SELECTOR_CHANGED")
        return inherited
    return _session(name) if name else ""


def _path(root, session):
    base = root / "herdr"
    if session != "default":
        base = base / "sessions" / session
    return str(base / "herdr.sock")


def _socket_identity(path: str) -> tuple[int, int]:
    if len(os.fsencode(path)) >= SUN_PATH_BYTES:
        raise EndpointError("SOCKET_PATH_TOO_LONG")
    try:
        info = os.lstat(path)
        # macOS itself aliases /tmp and /var. Never create or follow a user shortcut.
        expected = path
        if sys.platform == "darwin" and path.startswith(("/tmp/", "/var/")):
            expected = "/private" + path
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
                or os.path.realpath(path) != expected):
            raise EndpointError("UNVERIFIED_SOCKET")
    except FileNotFoundError as exc:
        raise EndpointError("SOCKET_MISSING") from exc
    except OSError as exc:
        raise EndpointError(_os_failure(exc, "SOCKET_UNAVAILABLE")) from None
    return info.st_dev, info.st_ino


@dataclass(frozen=True)
class Endpoint:
    session: str
    socket: str
    device: int
    inode: int
    protocol: int
    version: str | None
    prefix: list[str]
    env: dict[str, str] = field(repr=False)
    status: dict[str, Any] = field(repr=False)

    def verify(self) -> None:
        if _socket_identity(self.socket) != (self.device, self.inode):
            raise EndpointError("SERVER_CHANGED")


def _select_root(session, env):
    inherited = env.get("HERDR_SOCKET_PATH")
    candidate = None
    if inherited:
        name, root = _inherited(inherited)
        if name == session:
            candidate = root
    configured = env.get("XDG_CONFIG_HOME")
    if configured is None and env.get("HOME"):
        configured = str(_absolute(env["HOME"]) / ".config")
    if configured is None:
        if candidate is None:
            raise EndpointError("CONFIG_ROOT_UNKNOWN")
        return candidate
    root = _absolute(configured)
    if candidate is None or candidate == root:
        return root

    # --session overrides HERDR_SOCKET_PATH. A matching inherited root can
    # rescue a long HOME, but two distinct sockets with the same name cannot.
    available = {}
    failures = set()
    for base in (candidate, root):
        try:
            available[base] = _socket_identity(_path(base, session))
        except EndpointError as exc:
            if exc.code not in ("SOCKET_PATH_TOO_LONG", "SOCKET_MISSING"):
                raise
            failures.add(exc.code)
    if not available:
        raise EndpointError("SOCKET_PATH_TOO_LONG" if "SOCKET_PATH_TOO_LONG" in failures else "SOCKET_MISSING")
    if len(set(available.values())) > 1:
        raise EndpointError("AMBIGUOUS_ENDPOINT")
    return next(iter(available))


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise EndpointError("INVALID_STATUS")
    return result


def _status(argv, env, runner, deadline):
    try:
        if runner is None or runner is subprocess.run:
            raw = read_bounded(argv, env=env, deadline=deadline, limit=JSON_LIMIT)
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise EndpointError("TIMEOUT")
            result = runner(argv, env=env, timeout=remaining, capture_output=True, text=True, check=False)
            if result.returncode:
                raise EndpointError(failure_code(getattr(result, "stderr", None)))
            raw = result.stdout
            if isinstance(raw, str):
                raw = raw.encode()
            if len(raw) > JSON_LIMIT:
                raise EndpointError("LIMIT_EXCEEDED")
        if time.monotonic() >= deadline:
            raise EndpointError("TIMEOUT")
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except subprocess.TimeoutExpired as exc:
        raise EndpointError("TIMEOUT") from exc
    except OSError as exc:
        raise EndpointError(_os_failure(exc, "SOURCE_UNAVAILABLE")) from None
    except subprocess.SubprocessError:
        raise EndpointError("SOURCE_UNAVAILABLE") from None
    except (ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise EndpointError("INVALID_STATUS") from exc


def resolve_endpoint(session, env=None, runner=None, deadline=None, *, herdr_bin=None) -> Endpoint:
    """Pin selector, config root and socket across a single read-only status call."""
    deadline = time.monotonic() + 8 if deadline is None else deadline
    child = dict(os.environ if env is None else env)
    session = current_session(session, child)
    if not session:
        raise EndpointError("SESSION_REQUIRED")
    root = _select_root(session, child)
    socket = _path(root, session)
    device, inode = _socket_identity(socket)
    child.pop("HERDR_SOCKET_PATH", None)
    child.pop("HERDR_SESSION", None)
    child["XDG_CONFIG_HOME"] = str(root)
    prefix = [herdr_bin or "herdr", "--session", session]
    status = _status([*prefix, "status", "--json"], child, runner, deadline)
    if not isinstance(status, dict) or not all(isinstance(status.get(k), dict) for k in ("client", "server")):
        raise EndpointError("INVALID_STATUS")
    client, server = status["client"], status["server"]
    if server.get("running") is not True or server.get("status") != "running":
        raise EndpointError("SERVER_NOT_RUNNING")
    accepted = ("default", None) if session == "default" else (session,)
    if any("session" not in part or part["session"] not in accepted for part in (client, server)):
        raise EndpointError("SESSION_MISMATCH")
    if server.get("socket") != socket:
        raise EndpointError("SERVER_CHANGED")
    protocol = server.get("protocol")
    if (type(protocol) is not int or protocol <= 0 or type(client.get("protocol")) is not int
            or protocol != client["protocol"] or server.get("compatible") is not True
            or server.get("endpoint_compatible") is not True):
        raise EndpointError("SERVER_INCOMPATIBLE")
    version = server.get("version")
    if version is not None and not isinstance(version, str):
        raise EndpointError("INVALID_STATUS")
    endpoint = Endpoint(session, socket, device, inode, protocol, version, prefix, child, status)
    endpoint.verify()
    return endpoint
