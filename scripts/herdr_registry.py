"""Owner-approved Herdr display names. Never register agents or send terminal input."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

from collaboration_profile import ProfileError, verify_target
from herdr_endpoint import EndpointError, current_session, read_bounded, resolve_endpoint


MAX_BYTES = 1024 * 1024
WRITE_PEAK = 2 * MAX_BYTES
FLOOR_BYTES = 20_000_000_000
META = {"recorded_at", "last_verified_at", "stale"}
ENTRY = META | {"source", "session", "endpoint", "pane_id", "terminal_id", "native_session_id",
                "expected_cli", "revision", "pane_label", "agent_name"}
FIELDS = {"pane_label": ("pane", "label"), "agent_name": ("agent", "name")}


class RegistryError(Exception):
    pass


def _require(condition, code):
    if not condition:
        raise RegistryError(code)


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _metadata(row):
    _require(row["stale"] is False, "STALE_REGISTRY")
    times = []
    for key in ("recorded_at", "last_verified_at"):
        value = row[key]
        _require(isinstance(value, str) and re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value), "INVALID_TIMESTAMP")
        times.append(datetime.fromisoformat(value[:-1] + "+00:00"))
    _require(times[0] <= times[1] <= datetime.now(timezone.utc), "INVALID_TIMESTAMP")


def _unique(rows, field):
    values = [row[field] for row in rows]
    _require(len(values) == len(set(values)), "TARGET_NOT_UNIQUE")


def _validate(data):
    _require(isinstance(data, dict) and set(data) == META | {"schema_version", "entries"}
             and type(data["schema_version"]) is int and data["schema_version"] == 1
             and isinstance(data["entries"], list) and data["entries"], "INVALID_REGISTRY")
    _metadata(data)
    sessions = {}
    for row in data["entries"]:
        _require(isinstance(row, dict) and set(row) == ENTRY and row["source"] == "owner_verified",
                 "INVALID_ENTRY")
        _metadata(row)
        end = row["endpoint"]
        _require(isinstance(end, dict) and set(end) == {"transport", "socket", "device", "inode"}
                 and end["transport"] == "herdr" and isinstance(end["socket"], str)
                 and os.path.isabs(end["socket"]) and len(os.fsencode(end["socket"])) < 104
                 and all(type(end[k]) is int and end[k] >= 0 for k in ("device", "inode")),
                 "INVALID_ENDPOINT")
        for key in ("session", "terminal_id", "native_session_id", "expected_cli"):
            _require(isinstance(row[key], str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,160}", row[key]),
                     "INVALID_IDENTITY")
        _require(type(row["revision"]) is int and row["revision"] >= 0, "INVALID_REVISION")
        pid, label, name = row["pane_id"], row["pane_label"], row["agent_name"]
        _require(isinstance(pid, str) and re.fullmatch(r"w[0-9A-Za-z]+:p[0-9A-Za-z]+", pid), "INVALID_PANE")
        _require(isinstance(label, str) and 0 < len(label) <= 36 and label.isprintable()
                 and label == " ".join(label.split()) and re.fullmatch(
                     r"\[T[1-9][0-9]*·[A-Z0-9]+\|" + pid.split(":")[1] + r"\] .+", label), "INVALID_LABEL")
        _require(isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name), "INVALID_AGENT_NAME")
        sessions.setdefault(row["session"], []).append(row)
    for group in sessions.values():
        for field in ("pane_id", "terminal_id", "native_session_id", *FIELDS):
            _unique(group, field)


def _capacity(path):
    # Keep dry-run independent of local disk tools. A live reservation holds an
    # exclusive flock until its child exits. Never unlink or refresh a lease.
    reserved = 0
    state = Path.home() / ".local/state/agent-goal-disk"
    if state.exists():
        for item in state.iterdir():
            if not item.match("write-*.json"):
                continue
            try:
                with item.open("rb") as lease:
                    try:
                        fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        peak = json.loads(lease.read(4096))["peak_bytes"]
                        _require(type(peak) is int and peak >= 0, "RESERVE_UNKNOWN")
                        reserved += peak
            except FileNotFoundError:
                continue
    ancestor = next(p for p in path.parents if p.exists())
    for volume in (ancestor, Path("/System/Volumes/Data")):
        if volume.exists():
            space = os.statvfs(volume)
            _require(space.f_bavail * space.f_frsize - reserved - WRITE_PEAK >= FLOOR_BYTES, "LOW_SPACE")


def _private(info, mode):
    _require(info.st_uid == os.getuid() and info.st_mode == mode, "REGISTRY_PERMISSIONS")


@contextmanager
def _locked(directory):
    # Directory locks serialize registry replacements and same-endpoint writers
    # even if two callers supplied different registry paths. Herdr has no CAS.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RegistryError("WRITER_BUSY") from exc
        yield fd
    finally:
        os.close(fd)


def _distinct(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs), "DUPLICATE_KEY")
    return obj


def _read(path):
    try:
        _private(path.parent.lstat(), stat.S_IFDIR | 0o700)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        _private(info, stat.S_IFREG | 0o600)
        _require(info.st_nlink == 1 and info.st_size <= MAX_BYTES, "INVALID_REGISTRY")
        raw = stream.read(MAX_BYTES + 1)
    _require(len(raw) <= MAX_BYTES, "LIMIT_EXCEEDED")
    data = json.loads(raw, object_pairs_hook=_distinct)
    _validate(data)
    return data


def _registry_bytes(data):
    _validate(data)
    raw = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()
    _require(len(raw) <= MAX_BYTES, "LIMIT_EXCEEDED")
    return raw


def _save(path, before, data, directory_fd):
    raw = _registry_bytes(data)
    _capacity(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".roster-")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
        _require(os.path.samestat(os.fstat(directory_fd), path.parent.lstat()) and _read(path) == before,
                 "REGISTRY_CHANGED")
        os.replace(tmp, path)
        os.fsync(directory_fd)
        _require(_read(path) == data, "REGISTRY_CHANGED")
    finally:
        Path(tmp).unlink(missing_ok=True)


def _endpoint(ep):
    return dict(transport="herdr", socket=ep.socket, device=ep.device, inode=ep.inode)


def _call(ep, runner, *args):
    ep.verify()
    argv = [*ep.prefix, *args]
    if runner is None:
        raw = read_bounded(argv, deadline=time.monotonic() + 8, limit=MAX_BYTES, env=ep.env)
    else:
        proc = runner(argv, env=ep.env, check=False, capture_output=True, text=True, timeout=8)
        _require(proc.returncode == 0, "HERDR_CALL_FAILED")
        raw = proc.stdout
    ep.verify()
    result = json.loads(raw, object_pairs_hook=_distinct)["result"]
    _require(isinstance(result, dict), "INVALID_LIVE_RESPONSE")
    return result


def _snapshot(ep, runner):
    rows = {}
    for kind in ("pane", "agent"):
        items = _call(ep, runner, kind, "list")[kind + "s"]
        _require(isinstance(items, list) and all(isinstance(r, dict) for r in items), "INVALID_LIVE_RESPONSE")
        _unique(items, "pane_id")
        rows[kind] = {r["pane_id"]: r for r in items}
    return rows


def _identity(row):
    sid = row.get("agent_session")
    cli = row.get("agent")
    _require(isinstance(sid, dict) and sid.get("kind") == "id" and sid.get("value")
             and cli and cli not in ("shell", "unknown") and sid.get("agent", cli) == cli
             and not row.get("launch_pending"), "INCOMPLETE_IDENTITY")
    _require(type(row.get("revision")) is int and row["revision"] >= 0, "INVALID_REVISION")
    return dict(pane_id=row["pane_id"], terminal_id=row["terminal_id"], native_session_id=sid["value"],
                expected_cli=cli, revision=row["revision"])


def _observe(ep, snapshot, pid):
    _require(all(pid in group for group in snapshot.values()), "TARGET_MISSING")
    pane, agent = snapshot["pane"][pid], snapshot["agent"][pid]
    identity = _identity(agent)
    _require(identity == _identity(pane), "INCONSISTENT_SNAPSHOT")
    return dict(**identity, session=ep.session, endpoint=_endpoint(ep), pane_label=pane.get("label"),
                agent_name=agent.get("name"))


def _plan(ep, snapshot, entries):
    plan = []
    for entry in entries:
        pid = entry["pane_id"]
        _require(entry["endpoint"] == _endpoint(ep) and entry["session"] == ep.session, "SERVER_CHANGED")
        live = _observe(ep, snapshot, pid)
        verify_target(entry, {"result": {"agent": snapshot["agent"][pid]}}, live["endpoint"])
        _require(live["expected_cli"] == entry["expected_cli"], "CLI_CHANGED")
        _require(live["revision"] == entry["revision"], "STALE_REVISION")
        for field, (kind, key) in FIELDS.items():
            _require(live[field] in (None, "", entry[field]), "LABEL_CONFLICT")
            for other, row in snapshot[kind].items():
                if other != pid:
                    _require(row.get("terminal_id") != entry["terminal_id"] and
                             (row.get("agent_session") or {}).get("value") != entry["native_session_id"],
                             "TARGET_NOT_UNIQUE")
                    _require(row.get(key) != entry[field], "LABEL_IN_USE")
            if not live[field]:
                plan.append(dict(pane_id=pid, field=field, value=entry[field]))
    return plan


def _record(ep, runner, path, before, panes, report):
    _require(panes and len(set(panes)) == len(panes), "PANES_REQUIRED")
    snapshot = _snapshot(ep, runner)
    entries = [dict(**_observe(ep, snapshot, pid), source="owner_verified", stale=False,
                    recorded_at=_now(), last_verified_at=_now()) for pid in panes]
    prior = before["entries"] if before else []
    rest = [row for row in prior if row["session"] != ep.session or row["pane_id"] not in panes]
    data = dict(schema_version=1, recorded_at=before["recorded_at"] if before else entries[0]["recorded_at"],
                last_verified_at=_now(), stale=False, entries=rest + entries)
    _validate(data)
    _require(not _plan(ep, snapshot, entries), "LABEL_MISSING")
    _capacity(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _locked(path.parent) as directory_fd:
        _require(_read(path) == before, "REGISTRY_CHANGED")
        _require(not _plan(ep, _snapshot(ep, runner), entries), "LABEL_CHANGED")
        _save(path, before, data, directory_fd)
    report.update(recorded=list(panes), registry_written=True)


def caller_identity(ep, snapshot, pane):
    """Require a unique live binding for the caller across both lists."""
    live = _observe(ep, snapshot, pane)
    _require(all(isinstance(live[key], str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,160}", live[key])
                 for key in ("expected_cli", "native_session_id", "terminal_id")), "INCOMPLETE_IDENTITY")
    thread = os.environ.get("CODEX_THREAD_ID")
    if live["expected_cli"] == "codex" or thread is not None:
        _require(thread and live["expected_cli"] == "codex" and live["native_session_id"] == thread,
                 "CALLER_IDENTITY_MISMATCH")
    for rows in snapshot.values():
        for other, row in rows.items():
            if other != pane:
                _require(row.get("terminal_id") != live["terminal_id"] and
                         (row.get("agent_session") or {}).get("value") != live["native_session_id"],
                         "TARGET_NOT_UNIQUE")
    return live


def _caller_registry(ep, snapshot, before, pane, name):
    """Build a single entry from the observed identity and an owner-supplied short name."""
    live = caller_identity(ep, snapshot, pane)
    _require(live["expected_cli"] == "codex", "CALLER_IDENTITY_MISMATCH")
    # Only the short name may be absent. Validate the original label as-is.
    live["agent_name"] = name
    rows = list(before["entries"]) if before else []
    now = _now()
    for row in rows:
        if row["session"] == ep.session and row["pane_id"] == pane:
            _require(all(row[k] == v for k, v in live.items()), "REGISTRY_CONFLICT")
            break
    else:
        row = dict(**live, source="owner_verified", stale=False, recorded_at=now, last_verified_at=now)
        rows.append(row)
    data = dict(schema_version=1, recorded_at=before["recorded_at"] if before else now,
                last_verified_at=now, stale=False, entries=rows)
    # Reject oversized first-time records before any rename can be attempted.
    _registry_bytes(data)
    return data, [dict(row)]


def _reconcile(ep, runner, path, before, apply, exclusive, report, *, caller=None):
    data = before
    if caller is None:
        entries = [dict(row) for row in data["entries"] if row["session"] == ep.session]
        _require(entries, "SESSION_NOT_RECORDED")
        snapshot = _snapshot(ep, runner)
    else:
        snapshot = _snapshot(ep, runner)
        data, entries = _caller_registry(ep, snapshot, before, *caller)
    pending = _plan(ep, snapshot, entries)
    report.update(planned=pending, unchanged=[row["pane_id"] for row in entries
                  if not any(op["pane_id"] == row["pane_id"] for op in pending)])
    if not apply:
        return
    _capacity(path)
    if not pending:
        return
    _require(exclusive is True, "EXCLUSIVE_WINDOW_REQUIRED")
    if before is None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    targets = {row["pane_id"]: row for row in entries}
    with _locked(Path(ep.socket).parent), _locked(path.parent) as directory_fd:
        for i, action in enumerate(pending):
            _capacity(path)
            _require(_read(path) == before, "REGISTRY_CHANGED")
            _require(_plan(ep, _snapshot(ep, runner), entries) == pending[i:], "PLAN_CHANGED")
            pid, field = action["pane_id"], action["field"]
            kind, key = FIELDS[field]
            row = targets[pid]
            report["unconfirmed"] = action
            reply = _call(ep, runner, kind, "rename", pid, row[field])[kind]
            # In Herdr 0.9.5 neither set_manual_label nor set_agent_name
            # increments terminal.revision. Any change is unattributed.
            evidence = _identity(reply)
            _require(all(evidence[k] == row[k] for k in evidence) and reply.get(key) == row[field],
                     "RENAME_UNCONFIRMED")
            _require(_plan(ep, _snapshot(ep, runner), entries) == pending[i + 1:], "READBACK_CHANGED")
            row["last_verified_at"] = _now()
            report["completed"].append(action)
            report["unconfirmed"] = None
        rows = [targets.get(r["pane_id"], r) if r["session"] == ep.session else r for r in data["entries"]]
        _save(path, before, dict(data, entries=rows, last_verified_at=_now()), directory_fd)
        report["registry_written"] = True


def _run(session, registry_path, herdr_bin, runner, *, apply=False, exclusive=False, panes=None, caller=None):
    path = (Path(registry_path) if registry_path is not None else
            Path.home() / ".local/state/multi-agent-collaboration/herdr/roster-registry.json")
    report = dict(session=session, registry=str(path), ok=False, errors=[], read_only=not apply,
                  input_sent=False, registry_written=False, planned=[], completed=[], unconfirmed=None,
                  unchanged=[])
    try:
        _require(path.is_absolute() and ".." not in path.parts, "INVALID_REGISTRY_PATH")
        _require(not exclusive or apply, "EXCLUSIVE_REQUIRES_APPLY")
        if caller is not None:
            pane, _ = caller
            _require(pane and pane == os.environ.get("HERDR_PANE_ID"), "CALLER_PANE_MISMATCH")
            _require(session and session == current_session() and
                     (session == "default" or session == os.environ.get("HERDR_SESSION")),
                     "CALLER_SESSION_MISMATCH")
            _require(type(apply) is bool and type(exclusive) is bool, "INVALID_MODE")
        before = _read(path)
        if panes is None and caller is None:
            _require(before, "REGISTRY_MISSING")
        ep = resolve_endpoint(session, runner=runner, herdr_bin=herdr_bin)
        if caller is not None:
            inherited = os.environ.get("HERDR_SOCKET_PATH")
            _require(ep.session == session and (not inherited or inherited == ep.socket), "SERVER_CHANGED")
        if panes is None:
            _reconcile(ep, runner, path, before, apply, exclusive, report, caller=caller)
        else:
            _record(ep, runner, path, before, panes, report)
        report["ok"] = True
    except (EndpointError, RegistryError, ProfileError) as exc:
        report["errors"].append(str(exc))
    except (ValueError, TypeError, KeyError, RecursionError, AttributeError):
        report["errors"].append("INVALID_DATA")
    except (OSError, subprocess.SubprocessError):
        report["errors"].append("IO_ERROR")
    return report


def record_registry(session, panes, *, registry_path=None, herdr_bin=None, runner=None):
    """Explicit owner opt-in for already named, registered targets only."""
    return _run(session, registry_path, herdr_bin, runner, apply=True, panes=list(panes))


def reconcile(session, *, apply=False, exclusive=False, registry_path=None, herdr_bin=None, runner=None):
    """Exclusive asserts the caller holds the naming window. It cannot provide server CAS."""
    return _run(session, registry_path, herdr_bin, runner, apply=apply, exclusive=exclusive)


def ensure_caller_name(session, pane, name, *, apply=False, exclusive=False, registry_path=None,
                       herdr_bin=None, runner=None):
    """Preview or fill only the current pane's empty short name in an owner-controlled window."""
    return _run(session, registry_path, herdr_bin, runner, apply=apply, exclusive=exclusive,
                caller=(pane, name))
