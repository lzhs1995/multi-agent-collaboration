#!/usr/bin/env python3
"""PreToolUse guidance for direct Herdr terminal commands. No state is written."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time


POLL = ("Use herdr agent wait on the registered target with --timeout 30000. "
        "For a single read-only diagnosis, use herdr-roster liveness --session SESSION --pane PANE.")
UNREGISTERED = "Herdr has not recognized the target. The pane read may proceed."
FALLBACK = "Registered target: prefer the draft check and herdr agent prompt. Protected terminal fallback may proceed."
UNKNOWN = "Herdr roster unavailable or target ambiguous. Continuing with the sender's existing draft checks."
NAME = "Name the destination first. Run herdr-roster audit in its session and use the suggested herdr-roster quick-set command."
NAME_ADVISORY = "Destination naming is incomplete. Passing the task; its session owner can run herdr-roster audit and quick-set."


def targets_caller_session(session):
    if session is None:
        return True
    # Herdr selects an explicit session independently of inherited socket overrides.
    inherited = os.environ.get("HERDR_SOCKET_PATH")
    if inherited:
        from pathlib import Path
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "herdr"
        directory = config if session == "default" else config / "sessions" / session
        try:
            return (directory / "herdr.sock").samefile(inherited)
        except OSError:
            return False
    return session == os.environ.get("HERDR_SESSION")


def shell_commands(payload):
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreToolUse":
        return []
    tool = payload.get("tool_name", "")
    args = payload.get("tool_input")
    if tool == "functions.exec":
        source = args.get("code", args.get("source")) if isinstance(args, dict) else args
        if not isinstance(source, str) or "herdr" not in source or "exec_command" not in source:
            return []
        from cmux_submission_inputs import _js_commands
        _, commands = _js_commands(source)
        return [command for command in commands if isinstance(command, str)]
    if not isinstance(tool, str) or tool.split(".")[-1] not in {"Bash", "exec_command", "shell_command", "shell"}:
        return []
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return []
    if not isinstance(args, dict):
        return []
    command = args.get("cmd", args.get("command", ""))
    if isinstance(command, list) and all(isinstance(item, str) for item in command):
        if len(command) == 3 and os.path.basename(command[0]) in {"bash", "zsh", "sh"} and command[1] in {"-c", "-lc"}:
            return [command[2]]
        return [shlex.join(command)]
    return [command] if isinstance(command, str) else []


def split_session(args):
    """Mirror Herdr's global argument scan before dispatch to a subcommand."""
    session = None
    remaining = []
    tokens = iter(args)
    for token in tokens:
        if token == "--":
            remaining.append(token)
            remaining.extend(tokens)
            break
        if token == "--session":
            session = next(tokens, "")
        elif token.startswith("--session="):
            session = token.partition("=")[2]
        else:
            remaining.append(token)
    if session is not None and (session in {".", ".."} or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", session)):
        return None, []
    return session, remaining


def pane_read_target(args):
    """Find the pane after any leading read options, before shell redirections."""
    tokens = iter(args)
    for token in tokens:
        option, equals, _ = token.partition("=")
        if option in {"--source", "--lines", "--format"}:
            if not equals and next(tokens, None) is None:
                return None
        elif token in {"--raw", "--ansi"}:
            continue
        elif token.startswith("-"):
            return None
        else:
            return token
    return None


def _commands_with_delay(command):
    """A sleep delays the next iteration even when the read comes first."""
    from cmux_agent_panel_guard import _shell_launch_segments

    slept = False
    depth = 0
    loop = []
    # Buffer only the current outer loop. Its condition and nested statements
    # repeat together, but its sleep must not affect later independent commands.
    for segment in _shell_launch_segments(command):
        # Match reserved words before shlex removes quotes.
        while match := re.match(r"\s*(while|until|for|done|do|if|then|elif|else|!)(?=\s|$)", segment):
            keyword = match[1]
            segment = segment[match.end():]
            if keyword in {"while", "until", "for"}:
                depth += 1
                if keyword == "for":  # The variable and word list are data.
                    segment = ""
                    break
            elif keyword == "done" and depth:
                depth -= 1
                if not depth:
                    delayed = slept or any(os.path.basename(argv[0]) == "sleep" for argv in loop)
                    for argv in loop:
                        yield argv, delayed
                    loop.clear()
        args = shlex.split(segment)
        while args and args[0] == "command":
            args.pop(0)
        if not args:
            continue
        if depth:
            loop.append(args)
        else:
            slept |= os.path.basename(args[0]) == "sleep"
            yield args, slept
    # An incomplete loop gives no evidence of a subsequent iteration.
    for args in loop:
        slept |= os.path.basename(args[0]) == "sleep"
        yield args, slept


def operations(command):
    """Find literal CLI invocations, without running shell expansions or parsing message bodies."""
    if "herdr" not in command or "<<" in command:
        return []
    calls = []
    for args, slept in _commands_with_delay(command):
        binary = os.path.basename(args.pop(0))
        if binary != "herdr":
            continue
        session, args = split_session(args)
        if len(args) < 3:
            continue
        group, verb, target = args[:3]
        if (group, verb) == ("pane", "read"):
            target = pane_read_target(args[2:])
        if not target or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_:-]*", target):
            continue
        if slept and group in {"agent", "pane"} and verb == "read":
            calls.append((session, target, "read"))
        if len(args) > 3 and (group, verb) in {("agent", "prompt"), ("pane", "send-text")}:
            if args[3].lstrip().startswith("[TASK:"):
                calls.append((session, target, "task"))
            if verb == "send-text":
                calls.append((session, target, "send-text"))
    return calls


def roster_rows(session, group, deadline):
    from herdr_roster import resolve_herdr_bin

    argv = [resolve_herdr_bin()]
    if session is not None:
        argv.extend(("--session", session))
    argv.extend((group, "list"))
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    raw = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         check=True, timeout=remaining, stdin=subprocess.DEVNULL)
    rows = json.loads(raw.stdout)["result"][group + "s"]
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("unexpected roster response")
    return rows


def evaluate(payload, query=roster_rows):
    """Return an action and operator message. Missing live evidence only issues a warning."""
    deadline = time.monotonic() + 0.5
    try:
        calls = [call for command in shell_commands(payload) for call in operations(command)]
    except (ValueError, RecursionError):
        return "allow", ""
    cache = {}
    warnings = []

    def rows(session, group):
        key = session, group
        if key not in cache:
            if time.monotonic() >= deadline:
                raise TimeoutError
            cache[key] = query(session, group, deadline)
            if time.monotonic() >= deadline:
                raise TimeoutError
        return cache[key]

    for session, target, op in calls:
        try:
            agents = [a for a in rows(session, "agent")
                      if target in (a.get("pane_id"), a.get("name"), a.get("terminal_id"))]
            if len(agents) > 1:
                raise ValueError("ambiguous target")
            if op == "read":
                if agents:
                    return "deny", POLL
                warnings.append(UNREGISTERED)
            elif op == "send-text":
                if agents:
                    warnings.append(FALLBACK)
            else:
                pane_id = agents[0]["pane_id"] if agents else target
                pane = next(p for p in rows(session, "pane") if p["pane_id"] == pane_id)
                workspace = next(w for w in rows(session, "workspace")
                                 if w["workspace_id"] == pane["workspace_id"])
                label = (workspace.get("label") or "").strip().lower()
                if not (pane.get("label") or "").strip() or label in {"", "cnm"}:
                    if targets_caller_session(session):
                        return "deny", NAME
                    warnings.append(NAME_ADVISORY)
        except (KeyError, ValueError, TypeError, AttributeError, StopIteration, OSError, subprocess.SubprocessError):
            warnings.append(UNKNOWN)
    if warnings:
        return "warn", " ".join(dict.fromkeys(warnings))
    return "allow", ""


def main():
    try:
        payload = json.load(sys.stdin)
    except (ValueError, RecursionError):
        return 0
    action, reason = evaluate(payload)
    if action == "deny":
        if payload["tool_name"] == "Bash":
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                              "permissionDecision": "deny", "permissionDecisionReason": reason}}))
            return 0
        print(reason, file=sys.stderr)
        return 2
    if action == "warn":
        print(reason, file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
