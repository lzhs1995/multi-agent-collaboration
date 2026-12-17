#!/usr/bin/env python3
"""Explicit spatial naming and read-only topology mapper for Herdr sessions.

Display labels (`workspace.label`, `tab.label`, `pane.label`, `agent.name`) help
humans and agents locate panes across multi-tab / 6+ pane Herdr layouts. They
NEVER replace `socket + pane_id + terminal_id + native_session_id` for security
or routing. This tool never sends text, keys, prompts, shell commands, or stops.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
from datetime import datetime, timezone
import hashlib
import stat
import time
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any

# The installed launcher uses Python isolated mode.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from herdr_endpoint import EndpointError, current_session, failure_code, read_bounded, resolve_endpoint


HERDR_DEFAULT_BIN = "/opt/homebrew/bin/herdr"
SHELL_NAMES = frozenset({"zsh", "-zsh", "bash", "-bash", "sh", "fish", "login"})
KNOWN_AGENT_BINS = {
    "codex": "codex",
    "codex-aarch64-apple-darwin": "codex",
    "codex-x86_64-apple-darwin": "codex",
    "ccc-codex-host": "codex",
    "codex-toolchain-launch": "codex",
    "claude": "claude",
    "claude-code": "claude",
    "agy": "agy",
    "agy.real": "agy",
    "agy-us1": "agy",
    "agy-pro": "agy",
    "antigravity": "agy",
    "antigravity-cli": "agy",
    "grok": "grok",
    "grok-build": "grok",
}
PROFILE_JSON_RE = re.compile(r"/profiles/([A-Za-z0-9._-]+)\.json$")
PROMPT_LINE_RE = re.compile(r"^\s*(?:❯|›)\s*(.*)$")
AGY_PROMPT_RE = re.compile(r"^>(?: (.*))?$")
ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;:]*m")
COMPOSE_BORDER_RE = re.compile(r"^─{4,}$")
CLAUDE_ULTRACODE_BORDER = re.compile(r"─{8,} ultracode ─")
CLAUDE_EMPTY_CURSOR_RE = re.compile(r"(?:\x1b\[0m\x1b\[38;2;153;153;153m)?❯\xa0\x1b\[0m\x1b\[7m \x1b\[0m")
AGY_EMPTY_PROMPT_RE = re.compile(r"^>(?:\x1b\[0m)?(?: ?\x1b\[7m \x1b\[0m)?$")
AGY_FOOTER_RE = re.compile(
    r"(?:Gemini|Claude|GPT) [^\n│|·]+ · [^\n│|·]* · 周配额 (?:[0-9]{1,3}%|-)"
    r"(?: · 5h (?:[0-9]{1,3}%|-) · 上下文 [0-9]{1,3}(?:\.[0-9]+)?%)?"
)
# This is the clipped five-row layout, not a wrapped version of the full HUD.
CLAUDE_57_FOOTER_RE = re.compile(
    r"  \[Opus 5 \(1M context\)\]\n"
    r"  [\w./~+-]+ git:\([\w/.*+↑↓ -]+…\n"
    r"  上下文 [█░]{4} (?:100|[0-9]{1,2})%\n"
    r"  [0-9]+ CLAUDE\.md \| [0-9]+ 规则 \| [0-9]+ MCPs \| [0-9]+ 钩子\n"
    r"  ⏵⏵ bypass permissions on \(shift\+tab to cycle\) · ← [1-9][0-9]* …"
)
ACTIVE_UI_RE = re.compile(
    r"^\s*(?:[✻✽✶✳●⎿⠁-⣿]\s*)?(?:API ?error\b|(?:429|50[234]) cooldown probe\b|"
    r"Retrying in [0-9]+s\b|Running command\b|esc to (?:cancel|interrupt)\b|◐ |"
    r"Signing in\b|Login required\b|Allow command\?|Trust this repository\?|"
    r"Select a model\b|Choose an option\b|[0-9]+[.)] (?:Yes|No|Allow|Continue)\b)",
    re.IGNORECASE,
)
PRE_BORDER_HINT_RE = re.compile(
    r"^\s*(?:new task\? /clear to save [0-9]+(?:\.[0-9]+)?k tokens|"
    r"Jump to bottom \(click\) ↓)\s*$",
    re.IGNORECASE,
)
MODEL_STATUS_RE = re.compile(r"  \[(?:Opus|Sonnet|Haiku)[^\]\n]*\]\s*\|\s*(?:上下文\s*)?\d{1,3}%\s*")
CLAUDE_FOOTER_RE = re.compile(
    r"  \[Opus (?:[0-9]+\.[0-9]+|5 \(1M context\))\] │ [\w./~+-]+ git:\([\w/.*+↑↓ -]+\)"
    r"(?P<timer> │ ⏱️? +(?:[0-9]+h )?[0-9]+m)?\n"
    r"  上下文 [█░]{10} (?:100|[0-9]{1,2})%\n"
    r"  [0-9]+ CLAUDE\.md \| (?:[0-9]+ 规则 \| )?[0-9]+ MCPs \| [0-9]+ 钩子\n"
    r"(?P<tools>  (?P<running>◐ Bash: [^\n|]+ \| )?✓ [A-Za-z]+ ×[0-9]+(?: \| ✓ [A-Za-z]+ ×[0-9]+)*\n"
    r"(?:  ✓ (?:general-purpose|agent): [^\n│|]+ \(<1s\)\n)*)?"
    r"  ⏵⏵ bypass permissions on(?: \(shift\+tab to cycle\))?(?: · [0-9]+ shells?)?(?: · ← [0-9]+ agents?)?"
)


CODEX_PROMPT_RE = re.compile(r"^[›»] (.*)$")
CODEX_STATUS_RE = re.compile(
    r"  [^·\n]+ · [^·\n]+ · Context (?:100|[0-9]{1,2})% (?:used|left)"
    r"(?: · \d+[KM] window)?(?: · Fast)?(?: · Main \[default\])? *"
)
CODEX_WARNINGS = r"⚠ \d+ warnings? · f2 to view"
CODEX_KEYS_RE = re.compile(
    r"(?:  (?:← for agents · )?\? for shortcuts"
    r"(?: +(?:Goal achieved|Pursuing goal) \([0-9dhms ]+\))?"
    rf"(?: +(?:· )?{CODEX_WARNINGS})?| +{CODEX_WARNINGS}) *"
)
# Herdr's visible ANSI rows reset styling between runs. A color channel
# equal to 2 is not the SGR dim attribute.
CODEX_BG = r"\x1b\[48;2;[0-9]{1,3};[0-9]{1,3};[0-9]{1,3}m"
CODEX_PADDING_RE = re.compile(rf"\x1b\[0m{CODEX_BG} +\x1b\[0m")
CODEX_PLACEHOLDER = "Ask Codex to do anything"
CODEX_ARROW = rf"\x1b\[0m\x1b\[1m(?:\x1b\[38;2;\d+;\d+;\d+m)?{CODEX_BG}[›»]"
CODEX_MERGED_LITERAL_RE = re.compile(rf"{CODEX_ARROW}\x1b\[0m{CODEX_BG} {CODEX_PLACEHOLDER} +\x1b\[0m")
CODEX_HINT_RE = re.compile(
    rf"{CODEX_ARROW}"
    rf"\x1b\[0m{CODEX_BG} \x1b\[0m(?P<dim>\x1b\[2m)?{CODEX_BG}"
    rf"{CODEX_PLACEHOLDER}\x1b\[0m{CODEX_BG} +\x1b\[0m"
)


def inspect_codex_composer(raw_lines, lines, index):
    lower = len(lines) - 3
    if (not 0 < index < lower or not CODEX_STATUS_RE.fullmatch(lines[-2])
            or not CODEX_KEYS_RE.fullmatch(lines[-1])
            or not CODEX_PADDING_RE.fullmatch(raw_lines[index - 1])
            or raw_lines[lower] != raw_lines[index - 1]):
        return "unknown", "CODEX_COMPOSER_LAYOUT_UNRECOGNISED"
    continuation = lines[index + 1:lower]
    if continuation:
        if any(row.strip() for row in continuation):
            return "draft", "VISIBLE_CODEX_MULTILINE_INPUT"
        return "unknown", "CODEX_COMPOSER_LAYOUT_UNRECOGNISED"
    body = CODEX_PROMPT_RE.fullmatch(lines[index]).group(1).rstrip()
    if body != CODEX_PLACEHOLDER:
        if body:
            return "draft", "VISIBLE_CODEX_INPUT"
        return "unknown", "CODEX_INPUT_STATE_UNOBSERVED"
    if len(lines[index]) != len(lines[lower]):
        return "unknown", "CODEX_PLACEHOLDER_OR_LITERAL"
    raw_prompt = raw_lines[index]
    hint = CODEX_HINT_RE.fullmatch(raw_prompt)
    if CODEX_MERGED_LITERAL_RE.fullmatch(raw_prompt) or (hint and not hint["dim"]):
        return "draft", "VISIBLE_CODEX_LITERAL_HINT"
    if not hint:
        return "unknown", "CODEX_PLACEHOLDER_OR_LITERAL"
    # The same hint is rendered while the paste-burst buffer holds input.
    return "unknown", "CODEX_PLACEHOLDER_VISIBLE_BUFFER_UNOBSERVED"


def _active_before_composer(rows, width, *, claude):
    """Follow only the trailing status block, inside the existing 18-row window."""
    while rows and (not rows[-1].strip() or PRE_BORDER_HINT_RE.fullmatch(rows[-1])):
        rows.pop()
    if not rows:
        return False
    if not claude:
        return bool(ACTIVE_UI_RE.match(rows[-1]))

    # Word wrapping can leave just a counter on the last line. A clipped
    # retry suffix without its header is insufficient evidence of an idle UI.
    tail = rows[-1].strip()
    if re.fullmatch(r"(?:attempt|ttempt|tempt|empt|mpt|pt|t) \d+/\d+", tail, re.I):
        return True
    counter = re.fullmatch(r"\d+/\d+", tail)
    if counter and (len(rows) == 1 or re.search(r"\battempt\s*$", rows[-2], re.I)):
        return True
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i].rstrip()
        if ACTIVE_UI_RE.match(row):
            return True
        if not row or row.lstrip().startswith(("✓", "✔", "❯", "›", ">")):
            break
        if not i:
            break
        # Indented dialog details, hard line breaks and word wrap can all
        # separate the active header from the bottom of its logical line.
        previous = rows[i - 1].rstrip()
        first_word = row.split(maxsplit=1)[0]
        if not (row[0].isspace() or len(previous) + 1 + len(first_word) > width
                or previous.endswith("·") or (i == len(rows) - 1 and counter)):
            break
    return False


def inspect_pane_compose_draft(screen_text: str) -> dict[str, Any]:
    """Conservative screen observation, not an atomic permission to send.

    Only a completely visible, bordered empty composer is classified empty.
    Unknown renderings must not be used to authorize input. Never echo text.
    """
    def result(state: str, reason: str) -> dict[str, Any]:
        return {"compose_state": state,
                "draft_present": {"empty": False, "draft": True, "unknown": None}[state],
                "reason": reason, "input_sent": False,
                "atomic_send_protection": False}

    if not isinstance(screen_text, str) or not screen_text.strip():
        return result("unknown", "SCREEN_MISSING")
    clean = ANSI_CSI_RE.sub("", screen_text).replace("\r\n", "\n")
    # Unhandled terminal controls can move/hide text; do not guess.
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]", clean):
        return result("unknown", "UNSUPPORTED_TERMINAL_CONTROL")
    raw_lines = screen_text.replace("\r\n", "\n").splitlines()[-18:]
    lines = clean.splitlines()[-18:]
    codex = [i for i, line in enumerate(lines) if CODEX_PROMPT_RE.fullmatch(line)]
    if codex and not any(line.lstrip().startswith("❯") for line in lines[codex[-1]:]):
        if len(codex) != 1:
            return result("unknown", "PROMPT_MISSING_OR_AMBIGUOUS")
        index = codex[0]
        # A legacy bounded composer also uses ›. Let the existing parser
        # check its lower border, other prompts and footer.
        if not (lines[index].startswith("›") and index > 0
                and COMPOSE_BORDER_RE.fullmatch(lines[index - 1].rstrip())):
            return result(*inspect_codex_composer(raw_lines, lines, index))
    borders = [i for i, line in enumerate(lines)
               if COMPOSE_BORDER_RE.fullmatch(line.rstrip())
               or CLAUDE_ULTRACODE_BORDER.fullmatch(line.rstrip())]
    if len(borders) < 2:
        prompts_all = [(i, PROMPT_LINE_RE.match(line)) for i, line in enumerate(lines)]
        prompts_all = [(i, match) for i, match in prompts_all if match is not None]
        if len(prompts_all) != 1:
            return result("unknown", "PROMPT_MISSING_OR_AMBIGUOUS")
        return result("unknown", "COMPOSER_BOUNDS_MISSING_OR_AMBIGUOUS")
    first, last = borders[-2], borders[-1]
    history_markers = [
        i for i in range(first)
        if i in borders[:-2]
        or PROMPT_LINE_RE.match(lines[i]) is not None
        or AGY_PROMPT_RE.match(lines[i]) is not None
    ]
    if history_markers:
        last_hist = history_markers[-1]
        if not any(lines[j].strip() for j in range(last_hist + 1, first)):
            return result("unknown", "COMPOSER_BOUNDS_MISSING_OR_AMBIGUOUS")
    upper, lower = lines[first].rstrip(), lines[last].rstrip()
    if not COMPOSE_BORDER_RE.fullmatch(lower) or len(upper) != len(lower):
        return result("unknown", "COMPOSER_BOUNDS_MISSING")
    claude = any(row.lstrip().startswith("❯") for row in lines[first + 1:last])
    footer = lines[last + 1:]
    if (_active_before_composer(lines[:first], len(lower), claude=claude)
            or any(ACTIVE_UI_RE.match(row) for row in footer)):
        return result("unknown", "ACTIVE_STATUS_OR_DIALOG")
    footer_text = "\n".join(footer)
    prompts = [(i, PROMPT_LINE_RE.match(lines[i])) for i in range(first + 1, last)]
    prompts = [(i, match) for i, match in prompts if match is not None]
    # Visible text is evidence of a draft even if the AGY footer is new.
    # Only the observed quota layout can establish an empty AGY composer.
    if not prompts and COMPOSE_BORDER_RE.fullmatch(upper):
        agy_prompts = [(i, AGY_PROMPT_RE.match(lines[i])) for i in range(first + 1, last)]
        agy_prompts = [(i, match) for i, match in agy_prompts if match is not None]
        if len(agy_prompts) != 1:
            return result("unknown", "PROMPT_MISSING_OR_AMBIGUOUS")
        index, match = agy_prompts[0]
        if (match.group(1) or "").strip():
            return result("draft", "NONEMPTY_PROMPT")
        contents = [lines[i].strip() for i in range(first + 1, last) if i != index]
        if any(contents):
            return result("draft", "MULTILINE_COMPOSER_CONTENT")
        if (contents or not AGY_EMPTY_PROMPT_RE.fullmatch(raw_lines[index])
                or not AGY_FOOTER_RE.fullmatch(footer_text)):
            return result("unknown", "MULTILINE_OR_STALE_COMPOSER")
        return result("empty", "VISIBLE_EMPTY_BOUNDED_COMPOSER")
    if len(prompts) != 1:
        return result("unknown", "PROMPT_MISSING_OR_AMBIGUOUS")
    index, match = prompts[0]
    if match.group(1).strip():
        # Placeholder hints cannot be distinguished reliably from typed text.
        return result("draft", "NONEMPTY_PROMPT")
    contents = [line.strip() for i, line in enumerate(lines[first + 1:last], first + 1)
                if i != index]
    if any(contents):
        return result("draft", "MULTILINE_COMPOSER_CONTENT")
    if len(lower) == 57:
        if (not contents and upper == lower and CLAUDE_EMPTY_CURSOR_RE.fullmatch(raw_lines[index])
                and CLAUDE_57_FOOTER_RE.fullmatch(footer_text)):
            return result("empty", "VISIBLE_EMPTY_BOUNDED_COMPOSER")
        return result("unknown", "NARROW_COMPOSER_UNCONFIRMED")
    simple_footer = all(not line.strip() or MODEL_STATUS_RE.fullmatch(line) for line in footer)
    status = CLAUDE_FOOTER_RE.fullmatch(footer_text)
    # The active empty cursor is a single inverse-video space. Requiring the
    # full raw row also distinguishes a blank that a user typed next to it.
    empty_cursor = CLAUDE_EMPTY_CURSOR_RE.fullmatch(raw_lines[index])
    completed_tools = (status and status["timer"] and status["tools"]
                       and CLAUDE_ULTRACODE_BORDER.fullmatch(upper))
    measured_footer = (lines[index].strip() == "❯" and status
                       and (empty_cursor or completed_tools))
    if empty_cursor and not any(line.strip() for line in footer):
        return result("unknown", "CLAUDE_FOOTER_MISSING")
    if contents or not (simple_footer or measured_footer):
        return result("unknown", "MULTILINE_OR_STALE_COMPOSER")
    return result("empty", "VISIBLE_EMPTY_BOUNDED_COMPOSER")


def check_pane_compose_draft(binary: str, session: str, pane: str, runner=subprocess.run) -> dict[str, Any]:
    """Read-only observation; transport/schema failures remain unknown."""
    report = {"session": session, "pane_id": pane,
              **inspect_pane_compose_draft("")}
    try:
        deadline = time.monotonic() + 8
        endpoint = _endpoint(session, binary, runner, deadline)
        if not re.fullmatch(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+", pane):
            raise ValueError("Expected an exact pane id")
        argv = [*endpoint.prefix, "pane", "read", pane, "--source", "visible", "--raw"]
        if runner is subprocess.run:
            screen = read_bounded(argv, deadline=deadline, limit=128 * 1024, env=endpoint.env)
        else:
            proc = runner(argv, env=endpoint.env, capture_output=True, text=True,
                          timeout=deadline - time.monotonic(), check=False)
            if proc.returncode:
                raise EndpointError("PANE_READ_FAILED")
            screen = proc.stdout.encode()
            if len(screen) > 128 * 1024 or time.monotonic() >= deadline:
                raise EndpointError("PANE_READ_UNAVAILABLE")
        endpoint.verify()
        report.update(inspect_pane_compose_draft(screen.decode("utf-8")))
    except EndpointError as exc:
        report["reason"] = exc.code
    except (OSError, ValueError, subprocess.TimeoutExpired):
        report["reason"] = "PANE_READ_UNAVAILABLE"
    return report


def compose_check_exit_code(report: dict[str, Any]) -> int:
    return {"empty": 0, "draft": 2, "unknown": 3}.get(report.get("compose_state"), 3)


class RosterError(ValueError):
    def __init__(self, code: str, message: str, **details: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def resolve_herdr_bin() -> str:
    if os.path.isfile(HERDR_DEFAULT_BIN) and os.access(HERDR_DEFAULT_BIN, os.X_OK):
        return HERDR_DEFAULT_BIN
    return "herdr"


def detect_herdr_caller_env(environ: dict[str, str] | None = None) -> dict[str, Any]:
    """Detect whether the current process is inside a Herdr-managed pane.

    Supports both standard `HERDR_ENV=1` and panes started with `HERDR_ENV=0 mg ...`
    where `HERDR_PANE_ID` and live `HERDR_SOCKET_PATH` remain inherited.
    """
    env = os.environ if environ is None else environ
    pane_id = str(env.get("HERDR_PANE_ID") or "").strip()
    socket_path = str(env.get("HERDR_SOCKET_PATH") or "").strip()
    herdr_env = str(env.get("HERDR_ENV") or "").strip()
    socket_live = bool(socket_path) and Path(socket_path).is_socket()
    inside = (herdr_env == "1" and bool(pane_id)) or (bool(pane_id) and socket_live)
    return {
        "inside_herdr": inside,
        "herdr_env_flag": herdr_env,
        "herdr_env_suppressed": inside and herdr_env != "1",
        "pane_id": pane_id or None,
        "tab_id": env.get("HERDR_TAB_ID") or None,
        "workspace_id": env.get("HERDR_WORKSPACE_ID") or None,
        "socket_path": socket_path or None,
    }


def sanitize_label(text: str, max_chars: int = 34) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        raise RosterError("EMPTY_LABEL", "Display label must not be empty.")
    chars = list(cleaned)
    if len(chars) > max_chars:
        return "".join(chars[: max_chars - 1]).rstrip() + "…"
    return cleaned


def sanitize_agent_code(name: str) -> str:
    cleaned = str(name or "").strip()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", cleaned):
        raise RosterError(
            "INVALID_AGENT_CODE",
            "Agent short name must match Herdr's exact rule: [a-z][a-z0-9_-]{0,31}.",
            agent_name=name,
        )
    return cleaned


def short_pane_id(pane_id: str) -> str:
    return pane_id.split(":", 1)[1] if ":" in pane_id else pane_id


def derive_spatial_codes(
    area: dict[str, Any] | None, pane_rects: list[dict[str, Any]]
) -> dict[str, str]:
    """Derive human-readable spatial coordinates (LU, LD, CU, RM, RD, etc.) from 2D rects."""
    if not pane_rects:
        return {}
    if len(pane_rects) == 1:
        return {str(pane_rects[0]["pane_id"]): "FULL"}

    items = []
    for entry in pane_rects:
        pid = str(entry["pane_id"])
        rect = entry.get("rect") or {}
        x = float(rect.get("x", 0))
        y = float(rect.get("y", 0))
        w = max(1.0, float(rect.get("width", 1)))
        h = max(1.0, float(rect.get("height", 1)))
        items.append({"pane_id": pid, "x": x, "y": y, "w": w, "h": h, "cx": x + w / 2.0, "cy": y + h / 2.0})

    items.sort(key=lambda it: (it["x"], it["cx"], it["y"]))
    columns: list[list[dict[str, Any]]] = []
    for item in items:
        placed = False
        for col in columns:
            ref_x0 = min(c["x"] for c in col)
            ref_x1 = max(c["x"] + c["w"] for c in col)
            overlap = min(ref_x1, item["x"] + item["w"]) - max(ref_x0, item["x"])
            min_w = min(ref_x1 - ref_x0, item["w"])
            if overlap > 0.45 * min_w:
                col.append(item)
                placed = True
                break
        if not placed:
            columns.append([item])

    columns.sort(key=lambda col: sum(c["cx"] for c in col) / len(col))
    for col in columns:
        col.sort(key=lambda c: (c["y"], c["cy"], c["x"]))

    num_cols = len(columns)
    col_names_map = {1: [""], 2: ["L", "R"], 3: ["L", "C", "R"]}
    row_names_map = {1: [""], 2: ["U", "D"], 3: ["U", "M", "D"]}

    codes: dict[str, str] = {}
    use_grid_fallback = num_cols > 3 or any(len(col) > 3 for col in columns)
    for c_idx, col in enumerate(columns):
        num_rows = len(col)
        for r_idx, item in enumerate(col):
            if use_grid_fallback:
                code = f"C{c_idx + 1}R{r_idx + 1}"
            else:
                c_tag = col_names_map[num_cols][c_idx]
                r_tag = row_names_map[num_rows][r_idx]
                code = f"{c_tag}{r_tag}" or "FULL"
            codes[item["pane_id"]] = code

    seen: dict[str, int] = {}
    for pid, code in list(codes.items()):
        seen[code] = seen.get(code, 0) + 1
    if any(count > 1 for count in seen.values()):
        idx_seen: dict[str, int] = {}
        for pid, code in list(codes.items()):
            if seen[code] > 1:
                idx_seen[code] = idx_seen.get(code, 0) + 1
                codes[pid] = f"{code}{idx_seen[code]}"
    return codes


def format_pane_label(
    *,
    tab_index: int,
    spatial_code: str,
    pane_id: str,
    role_tag: str,
    duty: str,
    max_chars: int = 34,
) -> str:
    p_short = short_pane_id(pane_id)
    prefix = f"[T{tab_index}·{spatial_code}|{p_short}] {role_tag.strip()}"
    duty_clean = str(duty or "").strip()
    full = f"{prefix} · {duty_clean}" if duty_clean else prefix
    return sanitize_label(full, max_chars=max_chars)


def infer_process_kind(process_info: dict[str, Any] | None) -> dict[str, Any]:
    """Inspect `pane process-info` to detect wrapped/Magpie/AGY agents vs idle shells."""
    if not isinstance(process_info, dict):
        return {"inferred_kind": None, "is_shell_only": False, "summary": None, "launcher_hint": None}
    procs = process_info.get("foreground_processes")
    if not isinstance(procs, list) or not procs:
        return {"inferred_kind": None, "is_shell_only": False, "summary": None, "launcher_hint": None}

    names: list[str] = []
    kinds: set[str] = set()
    hints: set[str] = set()
    shell_only = True
    for proc in procs:
        if not isinstance(proc, dict):
            shell_only = False
            continue
        argv = proc.get("argv")
        if argv is None:
            argv = []
        if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
            # Removing malformed tokens could turn an ordinary argument into a command.
            shell_only = False
            continue
        name = os.path.basename(str(proc.get("name") or ""))
        commands = [os.path.basename(value) for value in (proc.get("argv0"), *argv[:1])
                    if isinstance(value, str) and value]
        candidates = [name, *commands] if name else commands.copy()
        command = commands[-1] if commands else name
        args = argv[1:]
        python = re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", command)
        if python or command in ("node", "bun", "bash", "zsh", "sh", "fish"):
            # Only skip flags known to take no value. Never parse eval or -c text.
            index = 0
            while python and index < len(args) and re.fullmatch(r"-[IBEsSu]+", args[index]):
                index += 1
            if index < len(args) and args[index] == "--":
                index += 1
            if index < len(args) and not args[index].startswith("-"):
                command = os.path.basename(args[index])
                candidates.append(command)
                args = args[index + 1:]
        if (not candidates or any(c not in SHELL_NAMES for c in candidates)
                or any(arg not in ("-l", "-i", "-il", "-li", "--login") for arg in argv[1:])):
            shell_only = False
        for candidate in candidates:
            if len(names) < 3 and candidate and candidate not in names:
                names.append(candidate)

        # A complete executable name takes precedence over a truncated process name.
        # Different positive identities are ambiguous even within one process.
        observed = {KNOWN_AGENT_BINS[c.lower()] for c in (*commands, command) if c.lower() in KNOWN_AGENT_BINS}
        if command == "mg" and args and args[0] in ("cc", "cx"):
            observed.add("claude" if args[0] == "cc" else "codex")
            if len(args) > 1 and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", args[1]):
                hints.add(args[1])
        if observed:
            if name.lower() in KNOWN_AGENT_BINS:
                observed.add(KNOWN_AGENT_BINS[name.lower()])
            kinds.update(observed)
            for flag, value in zip(args, args[1:]):
                if flag == "--":
                    break
                if flag == "--settings" and (match := PROFILE_JSON_RE.search(value)):
                    hints.add(match.group(1))

    inferred = next(iter(kinds)) if len(kinds) == 1 else None
    return {
        "inferred_kind": inferred,
        "is_shell_only": shell_only and not kinds,
        "summary": "+".join(names) if names else None,
        "launcher_hint": next(iter(hints)) if inferred and len(hints) == 1 else None,
    }


LIVENESS_SCHEMA = "herdr-roster-liveness-v1"
LIVE_ACTIONS = {
    "DEAD_SHELL_ONLY": "circuit_break_and_escalate",
    "NEEDS_HUMAN_GATE": "human_action_required",
    "API_RETRY_OR_ABORTED": "circuit_break_and_escalate",
    "ARTIFACT_READY_NOTICE_MISSING": "inspect_artifact",
    "STALE_WORKING_SUSPECT": "stop_wait_and_report",
    "HEALTHY_WORKING": "bounded_wait",
    "SILENT_IDLE_OR_RECOVERABLE": "bounded_checkin_candidate",
}
LIVE_ERRORS = re.compile(
    r"(?P<API_ERROR>API ?error\b)|(?P<COOLDOWN>(?:429|50[234]) cooldown probe\b)|"
    r"(?P<RETRY>Retrying in \d+(?:\.\d+)?s\b)|(?P<LIMIT>rate limit\b|overloaded\b)|"
    r"(?P<DISCONNECT>stream disconnected\b|ECONNREFUSED\b|turn aborted\b)|"
    r"(?P<OTHER_CLIENT>This conversation is open in another app\b)", re.I)
LIVE_GATES = re.compile(
    r"(?P<LOGIN>Signing in\b|Login required\b|Sign in to\b)|"
    r"(?P<TRUST>Trust this (?:repository|folder)\?|Hooks need review\b|Do you trust\b)|"
    r"(?P<APPROVAL>Allow command\?|Do you want to (?:proceed|allow)|Approval required\b|"
    r"Permission required\b|Select (?:a )?model\s*$|Choose an option\b|\d+[.)] (?:Yes|No|Allow|Continue)\b)", re.I)
MODEL_MENU_FOOTER = re.compile(
    r"Enter to set as default\s*·\s*s to use this session only\s*·\s*Esc to cancel", re.I)
LIVE_BUSY = re.compile(
    r"(?P<AGY_CANCEL>esc to cancel\b)|(?P<INTERRUPT>esc to interrupt\b)|"
    r"(?P<RUNNING>(?:\d+/\d+ steps · )?Running(?: command| \()|◐ |Working\b|Thinking\b|"
    r"(?:\[\d{2}:\d{2}:\d{2}\] )?\d+[smh] timer running|\d+ task\(s\) · /tasks)", re.I)


def _endpoint(session, binary, runner, deadline=None):
    return resolve_endpoint(session, runner=None if runner is subprocess.run else runner,
                            herdr_bin=binary, deadline=deadline)


def _read_liveness_command(argv, *, deadline, limit, env=None):
    try:
        return read_bounded(argv, deadline=deadline, limit=limit, env=env)
    except EndpointError as exc:
        raise RosterError(exc.code, str(exc)) from exc


def _instant(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})", value):
        raise ValueError("Expected RFC3339 timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _artifact_facts(path, started):
    facts = dict(kind="not_requested", bytes=None, mtime_ns=None, fresh=None)
    if path is None:
        return facts
    try:
        info = path.lstat()
    except FileNotFoundError:
        return dict(facts, kind="missing")
    except OSError:
        return dict(facts, kind="unavailable")
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        return dict(facts, kind="invalid")
    fresh = None if started is None else info.st_mtime_ns >= int(started.timestamp() * 1_000_000_000)
    return dict(kind="old" if fresh is False else "candidate", bytes=info.st_size,
                mtime_ns=info.st_mtime_ns, fresh=fresh)


def _live_frame(text):
    """Use one frame. Never include the composer or its continuation in progress."""
    compose = inspect_pane_compose_draft(text)
    rows = ANSI_CSI_RE.sub("", text).splitlines()
    if (not any(row.strip() for row in rows) or len(rows) > 30
            or compose["reason"] == "UNSUPPORTED_TERMINAL_CONTROL"):
        raise RosterError("INVALID_FRAME", "Incomplete terminal observation")
    borders = [i for i, row in enumerate(rows) if COMPOSE_BORDER_RE.fullmatch(row.rstrip())
               or CLAUDE_ULTRACODE_BORDER.fullmatch(row.rstrip())]
    # A timer or task strip can add a third horizontal rule below AGY's prompt.
    frames = [(a, b) for a, b in zip(borders, borders[1:])
              if a + 1 < b and re.match(r"^\s*[›»❯>]", rows[a + 1])]
    width = None
    if frames:
        first, last = frames[-1]
        width = len(rows[last].rstrip())
        body, footer = rows[:first], rows[last + 1:]
    else:
        # Unbounded Codex prompts and partial frames have no trustworthy footer.
        stop = next((i for i, row in enumerate(rows) if re.match(r"^\s*[›»❯>]", row)), len(rows))
        body, footer = rows[:stop], []
    clean = []
    fenced = False
    for index, row in enumerate(body):
        line = row.strip()
        if line.startswith(('~~~', chr(96) * 3)):
            fenced = not fenced
            continue
        if not fenced and line and not PRE_BORDER_HINT_RE.fullmatch(line):
            # The indented directory belongs to the preceding trust question.
            # Keep the question in the active tail and the path out of progress.
            if index and re.match(r"^[ \t]+(?:~|\.{1,2})?/", row):
                question = body[index - 1].lstrip(" \t✻✽✶✳●○⎿⚠")
                gate = LIVE_GATES.match(question)
                if gate and gate.lastgroup == "TRUST":
                    continue
            # Join only a full-width line in a diagnostic, never a completed response.
            if (width and clean and len(clean[-1]) % width == 0
                    and not re.match(r"[✓✔●✻✽✶✳❯>]", line)
                    and LIVE_ERRORS.match(clean[-1].lstrip("✻✽✶✳●○⎿⚠ "))):
                clean[-1] += line
            else:
                clean.append(line)
    # An error can wrap across rows. Count only the trailing diagnostic
    # block, ending at a later response or completed tool.
    active = len(clean) - 1
    while active > 0 and re.match(r"^(?:[·…] |(?:attempt|ttempt|tempt|empt|mpt|pt|t) \d+/\d+|retry the |in \d+s|\d+/\d+$|to retry|\(https?://)", clean[active], re.I):
        active -= 1
    errors, gates, busy, progress = set(), set(), set(), []
    # A selection arrow can look like a prompt and truncate the body. Check
    # only the live footer outside the composer, even if the title scrolled off.
    tail = next((row.strip() for row in reversed(footer if frames else rows) if row.strip()), "")
    if MODEL_MENU_FOOTER.fullmatch(tail):
        gates.add("MODEL_MENU")
    for i, line in enumerate(clean + footer):
        # Only the active tail and footer may assert a local failure. A peer's
        # status quoted in a completed reply is not a local diagnostic.
        value = re.sub(r"^\s*[✻✽✶✳●○⎿⚠⠁-⣿]*\s*", "", line)
        error, gate, activity = LIVE_ERRORS.match(value), LIVE_GATES.match(value), LIVE_BUSY.match(value)
        if i >= active:
            if error:
                errors.add(error.lastgroup)
            if gate:
                gates.add(gate.lastgroup)
        if activity and i >= len(clean) - 8:
            busy.add(activity.lastgroup)
        if (i >= len(clean) or error or gate or activity or not value
                or re.match(r"(?:[›»❯>─]|\[.*\] │|上下文 |⏵|\? for shortcuts|\d+[smh]\b|\d+:\d+|Account\b)", value)
                or re.search(r"\S+@\S+|(?:周配额|Context \d+%|esc to interrupt)", value)):
            continue
        progress.append(value)
    digest = hashlib.sha256("\n".join(progress).encode()).hexdigest() if progress else None
    return dict(screen_hash=digest, lines_examined=len(rows), error_signatures=sorted(errors),
                human_gate_signatures=sorted(gates), busy_signatures=sorted(busy),
                compose_state=compose["compose_state"], compose_reason=compose["reason"])


def _checked(condition, code="TARGET_CHANGED"):
    if not condition:
        raise RosterError(code, "Inconsistent observation")


def _foreground(info, pane):
    processes = info["foreground_processes"]
    pgid, shell = info["foreground_process_group_id"], info["shell_pid"]
    _checked(info["pane_id"] == pane and isinstance(processes, list) and processes
             and all(type(n) is int and n > 0 for n in (pgid, shell)), "PROCESS_UNKNOWN")
    # Helpers can share the group with the CLI. Never select a helper by list order.
    leaders = [p for p in processes if p["pid"] == pgid]
    _checked(len(leaders) == 1, "PROCESS_UNKNOWN")
    hint = infer_process_kind({"foreground_processes": leaders})
    kind = hint["inferred_kind"]
    if hint["is_shell_only"] and pgid == shell and len(processes) == 1:
        kind = "shell"
    return dict(foreground_kind=kind if kind in ("codex", "claude", "agy", "shell") else "other",
                pid=pgid, foreground_process_group_id=pgid, shell_pid=shell)


def _live_identity(report, before, after, agents):
    target = report["target"]
    pane, terminal = target["pane_id"], before["terminal_id"]
    _checked(isinstance(terminal, str) and re.fullmatch(r"[\w.-]+", terminal))
    for p in (before, after):
        _checked(p["pane_id"] == pane and p["terminal_id"] == terminal)
        _checked(p["scroll"]["offset_from_bottom"] == 0, "VIEWPORT_SCROLLED")
    _checked(all(before.get(k) == after.get(k) for k in ("agent_session", "agent_status", "agent")))
    _checked(isinstance(agents, list))
    matches = [a for a in agents if a["pane_id"] == pane]
    _checked(len(matches) <= 1)
    agent = matches[0] if matches else {}
    status = before.get("agent_status", "unknown")
    _checked(status in ("idle", "working", "done", "blocked", "unknown"))
    if agent:
        _checked(agent["terminal_id"] == terminal and agent["agent_status"] == status)
    report.update(registered_in_agent_list=bool(agent), agent_status=status)
    target["terminal_id"] = terminal
    for key, source in (("revision", after), ("state_change_seq", agent)):
        if type(source.get(key)) is int:
            report[key] = source[key]
    kind = report["process"]["foreground_kind"]
    if kind == "shell":
        _checked(not agent and status == "unknown" and not before.get("agent"))
        return
    _checked(kind in ("codex", "claude", "agy"), "IDENTITY_UNCONFIRMED")
    # Some CLIs omit native IDs. Keep process diagnostics available without
    # inferring an ID from a name or treating missing evidence as a match.
    for source in (before, agent):
        _checked(source.get("agent", kind) == kind)
        if "agent_session" not in source:
            continue
        native = source["agent_session"]
        _checked(isinstance(native, dict) and native.get("kind") == "id"
                 and isinstance(native.get("value"), str) and re.fullmatch(r"[\w.:-]+", native["value"]),
                 "IDENTITY_UNCONFIRMED")
        _checked(native.get("agent", kind) == kind and target["native_session_id"] in (None, native["value"]))
        target["native_session_id"] = native["value"]


def _previous_observation(path, report):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError
            raw = f.read(16385)
        if len(raw) > 16384:
            raise ValueError
        previous = json.loads(raw)
        if (previous["schema"] != LIVENESS_SCHEMA or previous["state"] not in (*LIVE_ACTIONS, "UNKNOWN")
                or previous["read_only"] is not True or previous["input_sent"] is not False
                or previous["target"] != report["target"] or previous["process"] != report["process"]
                or previous["registered_in_agent_list"] != report["registered_in_agent_list"]
                or _instant(previous["observed_at"]) >= _instant(report["observed_at"])):
            raise ValueError
        return previous
    except (OSError, KeyError, ValueError, TypeError, RecursionError) as exc:
        raise RosterError("INVALID_BASELINE", "Cannot compare observations") from exc


def _diagnose(report, previous, threshold):
    """Order terminal evidence before progress. No state here authorizes input."""
    status = report["agent_status"]
    artifact = report["artifact_status"]
    if report["process"]["foreground_kind"] == "shell":
        return "DEAD_SHELL_ONLY"
    if report["human_gate_signatures"] or status == "blocked" and not report["error_signatures"]:
        return "NEEDS_HUMAN_GATE"
    if report["error_signatures"]:
        return "API_RETRY_OR_ABORTED"
    if previous and (previous["state"] in ("NEEDS_HUMAN_GATE", "API_RETRY_OR_ABORTED", "DEAD_SHELL_ONLY")
                     or "PRIOR_STOP" in previous["errors"]):
        report["errors"].append("PRIOR_STOP")
        return "UNKNOWN"
    if artifact["fresh"] is True:
        return "ARTIFACT_READY_NOTICE_MISSING"
    if artifact["kind"] in ("invalid", "unavailable"):
        return "UNKNOWN"
    if (status == "idle" and report["registered_in_agent_list"] and report["target"]["native_session_id"]
            and not report["busy_signatures"]):
        if report["compose_state"] == "empty" and artifact["kind"] != "candidate":
            return "SILENT_IDLE_OR_RECOVERABLE"
    if status != "working" or not report["screen_hash"]:
        return "UNKNOWN"
    progress = report["progress"]
    if not previous or previous["agent_status"] != "working":
        progress.update(last_progress_at=report["observed_at"], evidence="first_observation", elapsed_s=0)
        return "HEALTHY_WORKING"
    _checked(previous["state"] in ("HEALTHY_WORKING", "STALE_WORKING_SUSPECT")
             and re.fullmatch(r"[0-9a-f]{64}", previous["screen_hash"] or ""), "INVALID_BASELINE")
    old = previous["artifact_status"]
    requested = artifact["kind"] != "not_requested"
    _checked(requested == (old["kind"] != "not_requested"), "INVALID_BASELINE")
    changed = report["screen_hash"] != previous["screen_hash"]
    file_changed = any(artifact[k] != old[k] for k in ("bytes", "mtime_ns")) if requested else None
    last = previous["progress"]["last_progress_at"]
    _checked(_instant(last) <= _instant(previous["observed_at"]), "INVALID_BASELINE")
    if changed or file_changed:
        last = report["observed_at"]
    elapsed = int((_instant(report["observed_at"]) - _instant(last)).total_seconds())
    progress.update(comparable=True, elapsed_s=elapsed, screen_changed=changed, artifact_changed=file_changed,
                    last_progress_at=last, evidence="progress" if changed or file_changed else "unchanged")
    return "STALE_WORKING_SUSPECT" if elapsed >= threshold else "HEALTHY_WORKING"


def collect_liveness(session, pane, *, artifact=None, task_started_at=None, baseline=None,
                     stale_after_seconds=180, runner=None, now=None, herdr_bin=None):
    """One bounded read-only probe, with no controller state or automatic follow-up."""
    deadline = time.monotonic() + 8
    run = runner or _read_liveness_command
    def status_call(argv, *, env, **kwargs):
        raw = run(argv, deadline=deadline, limit=1024 * 1024, env=env)
        return subprocess.CompletedProcess(argv, 0, raw)

    def read(*args, screen=False):
        limit = 128 * 1024 if screen else 1024 * 1024
        endpoint.verify()
        raw = run([*endpoint.prefix, *args], deadline=deadline, limit=limit, env=endpoint.env)
        endpoint.verify()
        _checked(len(raw) <= limit, "LIMIT_EXCEEDED")
        _checked(time.monotonic() < deadline, "TIMEOUT")
        text = raw.decode("utf-8")
        return text if screen else json.loads(text)

    target = dict(session=session, pane_id=pane, socket=None, terminal_id=None, native_session_id=None)
    started = _instant(task_started_at) if task_started_at else None
    observed = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    report = dict(schema=LIVENESS_SCHEMA, observed_at=observed, target=target,
                  registered_in_agent_list=None, agent_status="unknown", revision=None, state_change_seq=None,
                  process=dict(foreground_kind="unknown", pid=None, foreground_process_group_id=None, shell_pid=None),
                  screen_source="visible", lines_examined=0, screen_hash=None, error_signatures=[],
                  human_gate_signatures=[], busy_signatures=[], artifact_status=_artifact_facts(artifact, started),
                  compose_state="unknown", compose_reason="SOURCE_UNAVAILABLE",
                  progress=dict(comparable=False, elapsed_s=None, screen_changed=None, artifact_changed=None,
                                last_progress_at=None, evidence="insufficient"),
                  state="UNKNOWN", recommended_action="confirm_target", read_only=True, input_sent=False,
                  atomic_send_protection=False, errors=[])
    try:
        endpoint = resolve_endpoint(session, runner=status_call, deadline=deadline,
                                    herdr_bin=herdr_bin or resolve_herdr_bin())
        target["socket"] = endpoint.socket
        before = read("pane", "get", pane)["result"]["pane"]
        _checked(before["pane_id"] == pane)
        _checked(before["scroll"]["offset_from_bottom"] == 0, "VIEWPORT_SCROLLED")
        agents = read("agent", "list")["result"]["agents"]
        info = read("pane", "process-info", "--pane", pane)["result"]["process_info"]
        report["process"] = _foreground(info, pane)
        text = read("pane", "read", pane, "--source", "visible", "--ansi", "--raw", "--lines", "30", screen=True)
        after = read("pane", "get", pane)["result"]["pane"]
        _live_identity(report, before, after, agents)
        report.update(_live_frame(text))
        previous = _previous_observation(baseline, report) if baseline else None
        state = _diagnose(report, previous, stale_after_seconds)
        report.update(state=state, recommended_action=LIVE_ACTIONS.get(state, "reconcile_or_stop"))
    except EndpointError as exc:
        report["errors"].append("TARGET_CHANGED" if exc.code in {
            "SESSION_MISMATCH", "SERVER_CHANGED", "SERVER_INCOMPATIBLE"} else exc.code)
    except RosterError as exc:
        report["errors"].append(exc.code)
    except (subprocess.TimeoutExpired, TimeoutError):
        report["errors"].append("TIMEOUT")
    except (KeyError, TypeError, ValueError, OSError, AttributeError, RecursionError, OverflowError):
        report["errors"].append("SOURCE_UNAVAILABLE")
    return report


def _liveness_cli(parser, args):
    if (not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", args.session)
            or not re.fullmatch(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+", args.pane)
            or args.stale_after_seconds < 180
            or any(path and not path.is_absolute() for path in (args.artifact, args.baseline))):
        parser.error("Expected exact identifiers, absolute paths and a threshold of at least 180 seconds")
    if args.task_started_at is not None:
        try:
            _instant(args.task_started_at)
        except ValueError:
            parser.error("Expected RFC3339 task start")
        if not args.artifact:
            parser.error("--task-started-at requires --artifact")
    result = collect_liveness(args.session, args.pane, artifact=args.artifact, task_started_at=args.task_started_at,
                              baseline=args.baseline, stale_after_seconds=args.stale_after_seconds)
    print(json.dumps(result, ensure_ascii=False))
    return 3 if result["state"] == "UNKNOWN" else 0


def collect_session_snapshot(
    session: str, *, herdr_bin: str | None = None, runner=subprocess.run, endpoint=None
) -> dict[str, Any]:
    endpoint = endpoint or _endpoint(session, herdr_bin or resolve_herdr_bin(), runner)
    if endpoint.session != session:
        raise RosterError("SESSION_MISMATCH", "Snapshot session changed")

    def call_json(args: list[str]) -> dict[str, Any]:
        endpoint.verify()
        proc = runner(endpoint.prefix + args, env=endpoint.env, capture_output=True, text=True, timeout=10, check=False)
        endpoint.verify()
        if proc.returncode != 0:
            raise RosterError(
                "HERDR_CALL_FAILED",
                f"Herdr command failed for session {session}: {' '.join(args)}",
                returncode=proc.returncode,
                stderr=(proc.stderr or "")[:400],
            )
        return json.loads(proc.stdout)

    server = endpoint.status["server"]
    workspaces_raw = []
    try:
        workspaces_raw = call_json(["workspace", "list"])["result"].get("workspaces") or []
    except (RosterError, KeyError, AssertionError):
        workspaces_raw = []

    tabs = call_json(["tab", "list"])["result"]["tabs"]
    panes = call_json(["pane", "list"])["result"]["panes"]
    agents = call_json(["agent", "list"])["result"]["agents"]
    agent_by_pane = {row["pane_id"]: row for row in agents if isinstance(row, dict) and row.get("pane_id")}

    panes_by_tab: dict[str, list[dict[str, Any]]] = {}
    for p in panes:
        panes_by_tab.setdefault(p["tab_id"], []).append(p)

    spatial_by_pane: dict[str, str] = {}
    tab_ordinal_by_id: dict[str, int] = {}
    sorted_tabs = sorted(tabs, key=lambda t: (t.get("number") or 999, t["tab_id"]))
    for idx, tab in enumerate(sorted_tabs, start=1):
        tid = tab["tab_id"]
        tab_ordinal_by_id[tid] = idx
        t_panes = panes_by_tab.get(tid, [])
        if t_panes:
            lay = call_json(["pane", "layout", "--pane", t_panes[0]["pane_id"]])["result"]["layout"]
            spatial_by_pane.update(derive_spatial_codes(lay.get("area"), lay.get("panes") or []))

    enriched_panes = []
    for p in panes:
        pid = p["pane_id"]
        arow = agent_by_pane.get(pid) or {}
        native = p.get("agent_session") or arow.get("agent_session") or {}
        native_sid = native.get("value") if native.get("kind") == "id" else None
        detected_agent = p.get("agent") or arow.get("agent")
        status_str = p.get("agent_status") or arow.get("agent_status") or "unknown"
        proc_obs = None
        if not detected_agent or status_str == "unknown":
            try:
                pinfo = call_json(["pane", "process-info", "--pane", pid])["result"].get("process_info")
                proc_obs = infer_process_kind(pinfo)
            except (RosterError, KeyError, ValueError):
                proc_obs = {"inferred_kind": None, "is_shell_only": False, "summary": None, "launcher_hint": None}

        effective_kind = detected_agent or (proc_obs or {}).get("inferred_kind") or native.get("agent")
        if not effective_kind and (proc_obs or {}).get("is_shell_only"):
            effective_kind = "shell"

        enriched_panes.append(
            {
                "pane_id": pid,
                "tab_id": p["tab_id"],
                "tab_index": tab_ordinal_by_id.get(p["tab_id"], 1),
                "workspace_id": p["workspace_id"],
                "spatial": spatial_by_pane.get(pid, "?"),
                "terminal_id": p.get("terminal_id"),
                "detected_agent": detected_agent,
                "effective_kind": effective_kind or "unknown",
                "agent_name": arow.get("name"),
                "pane_label": p.get("label"),
                "terminal_title": p.get("terminal_title_stripped") or p.get("terminal_title"),
                "agent_status": status_str,
                "native_session_id": native_sid,
                "cwd": p.get("cwd"),
                "recognized_by_herdr_agent_list": pid in agent_by_pane,
                "process_observation": proc_obs,
            }
        )

    enriched_panes.sort(key=lambda row: (row["tab_index"], row["pane_id"]))
    return {
        "schema": "herdr-roster-snapshot-v1",
        "session": session,
        "socket": server.get("socket"),
        "server_version": server.get("version"),
        "workspaces": [
            {
                "workspace_id": w["workspace_id"],
                "label": w.get("label"),
                "tab_count": w.get("tab_count", 0),
                "pane_count": w.get("pane_count", 0),
            }
            for w in workspaces_raw
            if isinstance(w, dict) and w.get("workspace_id")
        ],
        "tabs": [
            {
                "tab_id": t["tab_id"],
                "tab_index": tab_ordinal_by_id[t["tab_id"]],
                "number": t.get("number"),
                "label": t.get("label"),
                "pane_count": t.get("pane_count", 0),
                "agent_status": t.get("agent_status", "unknown"),
            }
            for t in sorted_tabs
        ],
        "panes": enriched_panes,
        "input_sent": False,
    }


def render_markdown_map(snapshots: list[dict[str, Any]]) -> str:
    lines = ["# Herdr Multi-Agent Explicit Topology Map", ""]
    for snap in snapshots:
        audit = audit_snapshot(snap)
        if audit["issues"]:
            lines.append(f"> **ROSTER_UNINITIALIZED** · {snap['session']} · "
                         f"{len(audit['issues'])} naming or recognition issues.")
            for command in audit["quick_set_templates"]:
                lines.append(f"> `{command}`")
            lines.append("")
        ws_desc = ", ".join(f"{w['workspace_id']}={w.get('label') or '-'}" for w in snap.get("workspaces") or [])
        ws_part = f" · space `{ws_desc}`" if ws_desc else ""
        lines.append(
            f"## Session `{snap['session']}` ({len(snap['tabs'])} Tabs / {len(snap['panes'])} Panes{ws_part} · socket `{snap['socket']}`)"
        )
        tab_labels = {t["tab_id"]: f"T{t['tab_index']}:{t.get('label') or t['tab_id']}" for t in snap["tabs"]}
        lines.append("")
        lines.append("| Tab | Pos | Pane | Agent Code | Kind | Status | Explicit Label / Title | Native SID |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for p in snap["panes"]:
            sid_short = (p["native_session_id"] or "-")[:8]
            display = str(p["pane_label"] or p["terminal_title"] or "-").replace("|", "\\|")
            ag_code = p["agent_name"] or "-"
            lines.append(
                f"| `{tab_labels.get(p['tab_id'], p['tab_id'])}` | **{p['spatial']}** | `{p['pane_id']}` | `{ag_code}` | `{p['effective_kind']}` | `{p['agent_status']}` | {display} | `{sid_short}` |"
            )
        lines.append("")
    return "\n".join(lines)


def audit_snapshot(snap: dict[str, Any]) -> dict[str, Any]:
    """Check labels against the same geometry used by apply."""
    issues = []
    commands = []
    prefix = ["herdr-roster", "quick-set", "--session", snap["session"], "--dry-run"]

    def report(code, target, *options):
        issues.append({"code": code, "target": target})
        if options:
            commands.append(shlex.join([*prefix, *options]))

    workspaces = {w["workspace_id"]: w for w in snap["workspaces"]}
    for wid in sorted(workspaces.keys() | {p["workspace_id"] for p in snap["panes"]}):
        if wid not in workspaces:
            report("WORKSPACE_METADATA_UNAVAILABLE", wid)
        elif (workspaces[wid].get("label") or "").strip().lower() in {"", "cnm"}:
            report("WORKSPACE_LABEL_MISSING", wid, "--workspace-id", wid, "--workspace", "Project")

    active = [p for p in snap["panes"] if p["effective_kind"] != "shell"]
    active_tabs = {p["tab_id"] for p in active}
    for tab in snap["tabs"]:
        label = (tab.get("label") or "").strip()
        if tab["tab_id"] in active_tabs and (not label or label.isdecimal()):
            report("TAB_LABEL_MISSING", tab["tab_id"], "--tab",
                   f"{tab['tab_id']}=T{tab['tab_index']}-Team")

    for pane in active:
        pid = pane["pane_id"]
        short_id = short_pane_id(pid)
        tab = pane["tab_index"]
        prefix_label = f"[T{tab}·{pane['spatial']}|{short_id}] "
        label = pane.get("pane_label") or ""
        if pane["spatial"] == "?":
            report("PANE_LAYOUT_UNAVAILABLE", pid)
        elif not (label.startswith(prefix_label) and label[len(prefix_label):].strip()):
            report("PANE_LABEL_MISSING_OR_STALE", pid, "--pane", f"{pid}:ROLE-CLI:Duty")
        if pane["recognized_by_herdr_agent_list"]:
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", pane.get("agent_name") or ""):
                report("AGENT_NAME_MISSING_OR_INVALID", pid, "--agent",
                       f"{pid}=t{tab}-agent-{short_id.lower()}")
        elif pane["native_session_id"] or pane["detected_agent"] or pane["effective_kind"] in KNOWN_AGENT_BINS.values():
            report("AGENT_UNRECOGNIZED_BY_HERDR", pid)

    return {"session": snap["session"], "status": "ROSTER_UNINITIALIZED" if issues else "OK",
            "issues": issues, "quick_set_templates": commands, "input_sent": False}


def quick_set_manifest(snap, caller, args):
    socket = snap["socket"]
    panes = {p["pane_id"]: p for p in snap["panes"]}
    if (not caller["inside_herdr"] or not socket or not caller["socket_path"]
            or os.path.realpath(socket) != os.path.realpath(caller["socket_path"])
            or caller["pane_id"] not in panes):
        raise RosterError("OTHER_SESSION", "Run quick-set from the target Herdr session.")
    entry = {"session": snap["session"], "expect_socket": socket, "verify_live_panes": True,
             "tabs": [], "panes": []}
    if args.workspace_id and not args.workspace:
        raise RosterError("WORKSPACE_LABEL_MISSING", "--workspace-id requires --workspace LABEL.")
    if args.workspace is not None:
        label = sanitize_label(args.workspace, 20)
        if label.lower() == "cnm":
            raise RosterError("DEFAULT_WORKSPACE_LABEL", "Choose a project label for this workspace.")
        entry["workspace_id"] = args.workspace_id or panes[caller["pane_id"]]["workspace_id"]
        entry["workspace_label"] = label

    tabs = set()
    for item in args.tab:
        tid, sep, label = item.partition("=")
        if not sep or not label.strip() or label.strip().isdecimal() or tid in tabs:
            raise RosterError("INVALID_TAB_SPEC", "Supply one TAB_ID=LABEL per target tab.", value=item)
        entry["tabs"].append({"tab_id": tid, "label": label})
        tabs.add(tid)

    specs = {}
    for item in args.pane:
        match = re.fullmatch(r"([^:]+:[^:]+):([^:]+):([^:]+)(?::([^:]+))?", item)
        if not match:
            raise RosterError("INVALID_PANE_SPEC", "Expected PANE_ID:ROLE:DUTY[:CODE].", value=item)
        pid, role, duty, code = match.groups()
        if pid in specs or not role.strip() or not duty.strip():
            raise RosterError("INVALID_PANE_SPEC", "Supply one non-empty role and duty per pane.", pane_id=pid)
        specs[pid] = {"pane_id": pid, "role_tag": role, "duty": duty}
        if code:
            specs[pid]["agent_name"] = sanitize_agent_code(code)

    for item in args.agent:
        pid, sep, code = item.partition("=")
        spec = specs.setdefault(pid, {"pane_id": pid})
        if not sep or "agent_name" in spec:
            raise RosterError("INVALID_AGENT_SPEC", "Supply one PANE_ID=CODE per named agent.", value=item)
        spec["agent_name"] = sanitize_agent_code(code)

    for pid, spec in specs.items():
        pane = panes.get(pid)
        if not pane or not pane["terminal_id"]:
            raise RosterError("PANE_IDENTITY_UNAVAILABLE", "No verified terminal for this pane.", pane_id=pid)
        if "role_tag" in spec and pane["spatial"] == "?":
            raise RosterError("PANE_LAYOUT_UNAVAILABLE", "Refresh the layout before naming this pane.", pane_id=pid)
        if "agent_name" in spec and not pane["recognized_by_herdr_agent_list"]:
            raise RosterError("AGENT_UNRECOGNIZED_BY_HERDR", "The Herdr server must recognize this agent before naming it.", pane_id=pid)
        spec.update(expect_terminal_id=pane["terminal_id"], expect_native_session_id=pane["native_session_id"])
        entry["panes"].append(spec)
    if not (args.workspace or args.tab or specs):
        raise RosterError("EMPTY_QUICK_SET", "Supply a workspace, tab, pane or agent label.")
    return {"schema": "herdr-roster-manifest-v1", "sessions": [entry]}


def apply_roster_manifest(
    manifest: dict[str, Any],
    *,
    dry_run: bool = False,
    herdr_bin: str | None = None,
    runner=subprocess.run,
) -> dict[str, Any]:
    """Validate pinned terminal/session identities and apply UI-only labels."""
    if not isinstance(manifest, dict) or manifest.get("schema") != "herdr-roster-manifest-v1":
        raise RosterError("INVALID_MANIFEST_SCHEMA", "Expected schema 'herdr-roster-manifest-v1'.")
    sessions_spec = manifest.get("sessions")
    if not isinstance(sessions_spec, list) or not sessions_spec:
        raise RosterError("EMPTY_MANIFEST", "Manifest requires a non-empty 'sessions' list.")

    binary = herdr_bin or resolve_herdr_bin()
    planned_commands: list[list[str]] = []
    executed_commands: list[list[str]] = []
    session_reports = []

    verified_actions = []
    for entry in sessions_spec:
        session = entry.get("session")
        if not isinstance(session, str) or not session:
            raise RosterError("INVALID_SESSION_NAME", "Session entry lacks a valid session name.")
        endpoint = _endpoint(session, binary, runner)
        snap = collect_session_snapshot(session, herdr_bin=binary, runner=runner, endpoint=endpoint)
        if entry.get("expect_socket") and os.path.normpath(entry["expect_socket"]) != os.path.normpath(
            snap["socket"] or ""
        ):
            raise RosterError(
                "SOCKET_MISMATCH",
                f"Socket mismatch for {session}",
                expected=entry["expect_socket"],
                actual=snap["socket"],
            )

        workspaces_by_id = {w["workspace_id"]: w for w in snap.get("workspaces") or []}
        tabs_by_id = {t["tab_id"]: t for t in snap["tabs"]}
        panes_by_id = {p["pane_id"]: p for p in snap["panes"]}
        code_owners = {p["agent_name"]: p["pane_id"] for p in snap["panes"] if p.get("agent_name")}
        cmds: list[list[str]] = []

        ws_label = entry.get("workspace_label")
        if ws_label:
            clean_ws = sanitize_label(ws_label, max_chars=20)
            target_ws_ids = sorted({p["workspace_id"] for p in snap["panes"] if p.get("workspace_id")})
            if "workspace_id" in entry:
                wid = entry["workspace_id"]
                if wid not in workspaces_by_id:
                    raise RosterError("WORKSPACE_NOT_FOUND", f"Workspace {wid} missing in session {session}.")
                target_ws_ids = [wid]
            for wid in target_ws_ids:
                if (workspaces_by_id.get(wid) or {}).get("label") != clean_ws:
                    cmds.append([binary, "--session", session, "workspace", "rename", wid, clean_ws])

        for t_spec in entry.get("tabs") or []:
            tid = t_spec.get("tab_id")
            if tid not in tabs_by_id:
                raise RosterError("TAB_NOT_FOUND", f"Tab {tid} missing in session {session}.")
            new_tlabel = sanitize_label(t_spec["label"], max_chars=20)
            if tabs_by_id[tid].get("label") != new_tlabel:
                cmds.append([binary, "--session", session, "tab", "rename", tid, new_tlabel])

        for p_spec in entry.get("panes") or []:
            pid = p_spec.get("pane_id")
            if pid not in panes_by_id:
                raise RosterError("PANE_NOT_FOUND", f"Pane {pid} missing in session {session}.")
            live_p = panes_by_id[pid]
            if p_spec.get("expect_terminal_id") and live_p["terminal_id"] != p_spec["expect_terminal_id"]:
                raise RosterError(
                    "TERMINAL_MISMATCH",
                    f"Terminal changed on {session} {pid}; refusing to rename.",
                    expected=p_spec["expect_terminal_id"],
                    actual=live_p["terminal_id"],
                )
            expected_sid = p_spec.get("expect_native_session_id")
            if (expected_sid or entry.get("verify_live_panes")) and live_p["native_session_id"] != expected_sid:
                raise RosterError(
                    "NATIVE_SESSION_MISMATCH",
                    f"Native session changed on {session} {pid}; refusing to rename.",
                    expected=expected_sid,
                    actual=live_p["native_session_id"],
                )

            if "label" in p_spec and p_spec["label"]:
                new_plabel = sanitize_label(p_spec["label"], max_chars=36)
            elif "role_tag" in p_spec:
                new_plabel = format_pane_label(
                    tab_index=live_p["tab_index"],
                    spatial_code=live_p["spatial"],
                    pane_id=pid,
                    role_tag=p_spec["role_tag"],
                    duty=p_spec.get("duty", ""),
                    max_chars=36,
                )
            elif p_spec.get("agent_name"):
                new_plabel = live_p.get("pane_label")
            else:
                raise RosterError("EMPTY_PANE_SPEC", f"No label, role or agent name supplied for {pid}.")
            if live_p.get("pane_label") != new_plabel:
                cmds.append([binary, "--session", session, "pane", "rename", pid, new_plabel])

            agent_code = p_spec.get("agent_name")
            if entry.get("verify_live_panes") and agent_code:
                if not live_p["recognized_by_herdr_agent_list"]:
                    raise RosterError("AGENT_UNRECOGNIZED_BY_HERDR", f"Agent registration changed on {pid}.")
                if code_owners.setdefault(agent_code, pid) != pid:
                    raise RosterError("AGENT_NAME_IN_USE", f"Agent short name already assigned: {agent_code}.")
            if agent_code and live_p["recognized_by_herdr_agent_list"]:
                clean_code = sanitize_agent_code(agent_code)
                if live_p.get("agent_name") != clean_code:
                    cmds.append([binary, "--session", session, "agent", "rename", pid, clean_code])

        planned_commands.extend(cmds)
        verified_actions.append((endpoint, cmds))
        session_reports.append(
            {
                "session": session,
                "pane_count": len(snap["panes"]),
                "planned_updates": len(cmds),
            }
        )

    if not dry_run:
        for endpoint, cmds in verified_actions:
            for argv in cmds:
                endpoint.verify()
                proc = runner(argv, env=endpoint.env, capture_output=True, text=True, timeout=10, check=False)
                endpoint.verify()
                if proc.returncode != 0:
                    raise RosterError(
                        "RENAME_FAILED",
                        f"Metadata rename command failed in {endpoint.session}",
                        argv=argv,
                        returncode=proc.returncode,
                        stderr=(proc.stderr or "")[:400],
                    )
                executed_commands.append(argv)

    return {
        "schema": "herdr-roster-apply-result-v1",
        "ok": True,
        "dry_run": dry_run,
        "input_sent": False,
        "sessions": session_reports,
        "planned_command_count": len(planned_commands),
        "executed_command_count": len(executed_commands),
        "planned_commands": planned_commands,
    }


def _host_capacity():
    """Observe free bytes and swap. Never run cleanup or create a reservation."""
    stats = {"available_bytes": None, "swap_total_bytes": None, "swap_used_bytes": None}
    try:
        space = os.statvfs("/System/Volumes/Data" if sys.platform == "darwin" else "/")
        stats["available_bytes"] = space.f_bavail * space.f_frsize
    except OSError:
        pass
    try:
        if sys.platform == "darwin":
            value = read_bounded(["/usr/sbin/sysctl", "-n", "vm.swapusage"],
                                 deadline=time.monotonic() + 2, limit=4096).decode()
            units = {suffix: 1024 ** i for i, suffix in enumerate(("", "K", "M", "G", "T"))}
            for key in ("total", "used"):
                match = re.search(rf"\b{key}\s*=\s*(\d+(?:\.\d+)?)\s*([KMGT]?)B?\b", value)
                if match:
                    stats[f"swap_{key}_bytes"] = int(float(match[1]) * units[match[2]])
        elif sys.platform.startswith("linux"):
            with open("/proc/meminfo", encoding="ascii") as stream:
                memory = dict(re.findall(r"^(SwapTotal|SwapFree):\s+(\d+) kB", stream.read(16384), re.M))
            total, free = int(memory["SwapTotal"]), int(memory["SwapFree"])
            stats.update(swap_total_bytes=total * 1024, swap_used_bytes=(total - free) * 1024)
    except (OSError, ValueError, KeyError, OverflowError, subprocess.SubprocessError, EndpointError):
        pass
    return stats


def _doctor_object(pairs):
    obj = dict(pairs)
    _checked(len(obj) == len(pairs), "DUPLICATE_KEY")
    return obj


def _probe_cmux():
    raw = read_bounded(["cmux", "--json", "--id-format", "both", "identify"],
                       deadline=time.monotonic() + 4, limit=65536)
    data = json.loads(raw, object_pairs_hook=_doctor_object)
    _checked(isinstance(data, dict) and data.get("app") == "cmux", "INVALID_RESPONSE")
    caller = data.get("caller")
    _checked(isinstance(caller, dict), "CALLER_UNBOUND")
    _checked(caller.get("surface_type") == "terminal" and caller.get("is_browser_surface") is False,
             "CALLER_NOT_TERMINAL")
    for kind in ("workspace", "surface"):
        ref = caller.get(kind + "_ref")
        identity = caller.get(kind + "_id")
        expected = os.environ.get(f"CMUX_{kind.upper()}_ID")
        _checked(isinstance(ref, str) and re.fullmatch(kind + r":[0-9]+", ref), "INVALID_RESPONSE")
        _checked(isinstance(identity, str) and re.fullmatch(
            r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", identity), "INVALID_RESPONSE")
        _checked(expected, "CALLER_UNBOUND")
        _checked(expected.lower() == identity.lower(), "CALLER_IDENTITY_MISMATCH")


def _probe_ps():
    raw = read_bounded(["/bin/ps", "-p", "1", "-o", "pid="], deadline=time.monotonic() + 3, limit=256)
    _checked(raw.strip() == b"1", "INVALID_RESPONSE")


def _probe_disk_lock():
    """Mirror the admission gate's append access without creating files or reaping leases."""
    import fcntl

    path = Path.home() / ".local/state/agent-goal-disk/admission.lock"
    try:
        info = path.lstat()
        _checked(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid(), "INVALID_LOCK")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise EndpointError("LOCK_MISSING") from None
    try:
        _checked(os.path.samestat(info, os.fstat(fd)), "LOCK_CHANGED")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise EndpointError("LOCK_BUSY") from None
        _checked(os.path.samestat(info, path.lstat()), "LOCK_CHANGED")
    finally:
        os.close(fd)


def _capability(probe):
    try:
        probe()
        return {"status": "OK"}
    except (EndpointError, RosterError) as exc:
        code = exc.code
    except PermissionError:
        code = "CALLER_ACCESS_DENIED"
    except FileNotFoundError:
        code = "COMMAND_MISSING"
    except subprocess.TimeoutExpired:
        code = "TIMEOUT"
    except (ValueError, TypeError, RecursionError):
        code = "INVALID_RESPONSE"
    except (OSError, RuntimeError, subprocess.SubprocessError):
        code = "SOURCE_UNAVAILABLE"
    return {"status": code}


def _caller_registration(endpoint, pane_id, panes, agents):
    from herdr_registry import RegistryError, caller_identity

    if pane_id not in agents:
        return "PANE_UNRECOGNIZED"
    try:
        identity = caller_identity(endpoint, {"pane": panes, "agent": agents}, pane_id)
    except RegistryError as exc:
        if str(exc) in {"INCONSISTENT_SNAPSHOT", "CALLER_IDENTITY_MISMATCH"}:
            return "CALLER_IDENTITY_MISMATCH"
        return "IDENTITY_UNCONFIRMED"
    except (KeyError, TypeError, AttributeError):
        return "IDENTITY_UNCONFIRMED"
    name = identity["agent_name"]
    if name in (None, ""):
        return "MISSING_NAME"
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
        return "INVALID_NAME"
    if sum(row.get("name") == name for row in agents.values()) != 1:
        return "AMBIGUOUS_NAME"
    return "REGISTERED"


def doctor(session, *, herdr_bin=None, runner=None, caller=False):
    """Read endpoint and registration metadata. No pane text or naming operations."""
    report = dict(schema="herdr-roster-doctor-v1", session=session, read_only=True, input_sent=False,
                  socket=None, protocol=None, server_version=None, roster_status="UNKNOWN",
                  pane_count=None, unrecognized_panes=[], errors=[], **_host_capacity())
    errors = report["errors"]
    if report["available_bytes"] is None:
        errors.append("DISK_UNAVAILABLE")
    if report["swap_total_bytes"] is None or report["swap_used_bytes"] is None:
        errors.append("SWAP_UNAVAILABLE")
    if caller:
        pane_id = os.environ.get("HERDR_PANE_ID", "")
        report.update(pane=None, registration="UNKNOWN", delivery="UNTESTED", checks={})
        host_errors = len(errors)
    deadline = time.monotonic() + 8

    def query(*args):
        endpoint.verify()
        argv = [*endpoint.prefix, *args]
        if runner is None:
            raw = read_bounded(argv, deadline=deadline, limit=1024 * 1024, env=endpoint.env)
        else:
            proc = runner(argv, env=endpoint.env, timeout=deadline - time.monotonic(),
                          capture_output=True, text=True, check=False)
            if proc.returncode:
                raise EndpointError(failure_code(getattr(proc, "stderr", None)))
            raw = proc.stdout
        endpoint.verify()
        _checked(time.monotonic() < deadline, "TIMEOUT")
        return json.loads(raw, object_pairs_hook=_doctor_object)["result"]

    def indexed(kind):
        rows = query(kind, "list")[kind + "s"]
        _checked(isinstance(rows, list), "INVALID_LIST")
        result = {}
        for row in rows:
            pid = row["pane_id"]
            _checked(isinstance(pid, str) and re.fullmatch(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+", pid), "INVALID_PANE")
            _checked(pid not in result, "TARGET_NOT_UNIQUE")
            result[pid] = row
        return result

    try:
        if caller:
            _checked(pane_id and current_session(), "CALLER_CONTEXT_MISSING")
            _checked(re.fullmatch(r"w[A-Za-z0-9]+:p[A-Za-z0-9]+", pane_id), "INVALID_PANE")
            _checked(current_session() == session, "CALLER_SESSION_MISMATCH")
            report["pane"] = pane_id
        endpoint = resolve_endpoint(session, runner=runner, deadline=deadline,
                                    herdr_bin=herdr_bin or resolve_herdr_bin())
        if caller and os.environ.get("HERDR_SOCKET_PATH"):
            _checked(os.environ["HERDR_SOCKET_PATH"] == endpoint.socket, "SERVER_CHANGED")
        report.update(socket=endpoint.socket, protocol=endpoint.protocol, server_version=endpoint.version)
        if not endpoint.version:
            errors.append("SERVER_VERSION_UNKNOWN")
        panes, agents = indexed("pane"), indexed("agent")
        _checked(agents.keys() <= panes.keys(), "INCONSISTENT_SNAPSHOT")
        report["pane_count"] = len(panes)
        if caller:
            report["registration"] = _caller_registration(endpoint, pane_id, panes, agents)
        unnamed = False
        # The caller check needs no process information from unrelated panes.
        for pid, pane in (() if caller else panes.items()):
            agent = agents.get(pid)
            if agent is not None:
                if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", agent.get("name") or ""):
                    unnamed = True
                continue
            info = query("pane", "process-info", "--pane", pid)["process_info"]
            _checked(info.get("pane_id") == pid, "TARGET_CHANGED")
            observed = infer_process_kind(info)
            if observed["is_shell_only"] and not pane.get("agent"):
                continue
            report["unrecognized_panes"].append(dict(
                pane_id=pid, foreground_kind=observed["inferred_kind"] or "unknown",
                reason="AGENT_UNRECOGNIZED_BY_HERDR" if observed["inferred_kind"] else "UNKNOWN_PROCESS"))
        # This summary covers agent registrations only. Full spatial checks belong to audit.
        if not caller:
            report["roster_status"] = "ROSTER_UNINITIALIZED" if unnamed or report["unrecognized_panes"] else "OK"
    except (EndpointError, RosterError) as exc:
        errors.append(exc.code)
    except PermissionError:
        errors.append("CALLER_ACCESS_DENIED")
    except subprocess.TimeoutExpired:
        errors.append("TIMEOUT")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        errors.append("SOURCE_UNAVAILABLE")
    if caller:
        checks = report["checks"]
        checks["herdr"] = {"status": errors[host_errors] if len(errors) > host_errors else "OK"}
        for key, probe in (("cmux", _probe_cmux), ("ps", _probe_ps), ("disk", _probe_disk_lock)):
            checks[key] = _capability(probe)
            if checks[key]["status"] != "OK":
                errors.append(key.upper() + "_" + checks[key]["status"])
        checks["disk"]["scope"] = "admission_lock_only"
        report["rc"] = 3 if errors else 0 if report["registration"] == "REGISTERED" else 4
    return report


def discover_live_sessions(herdr_bin: str | None = None, runner=subprocess.run) -> list[str]:
    found = []
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "herdr"
    if (base / "herdr.sock").is_socket():
        found.append("default")
    sessions_dir = base / "sessions"
    if sessions_dir.is_dir():
        for child in sorted(sessions_dir.iterdir()):
            if child.is_dir() and (child / "herdr.sock").is_socket():
                found.append(child.name)
    live = []
    binary = herdr_bin or resolve_herdr_bin()
    for name in found:
        try:
            _endpoint(name, binary, runner)
        except EndpointError:
            continue
        live.append(name)
    return live


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    for sub_name in ("map", "snapshot"):
        p_map = sub.add_parser(sub_name, help="Inspect 2D spatial layout and explicit naming across Herdr sessions")
        target = p_map.add_mutually_exclusive_group(required=False)
        target.add_argument("--session", help="Specific local Herdr session name")
        target.add_argument("--all", action="store_true", help="All live local Herdr sessions")
        p_map.add_argument("--format", choices=("markdown", "json"), default="markdown")

    p_env = sub.add_parser("caller-env", help="Detect Herdr caller context even when HERDR_ENV=0 was passed")
    p_env.add_argument("--json", action="store_true", default=True)

    p_draft = sub.add_parser("check-draft", help="Read-only check whether a target pane has unsubmitted user text in its prompt")
    p_draft.add_argument("--session", required=True, help="Exact Herdr session; no implicit default")
    p_draft.add_argument("--pane", required=True, help="Exact pane_id such as w1:pC")

    p_live = sub.add_parser("liveness", help="Diagnose a single pane without sending or waiting", allow_abbrev=False)
    p_live.add_argument("--session", required=True)
    p_live.add_argument("--pane", required=True)
    p_live.add_argument("--json", action="store_true", help="JSON is always emitted")
    p_live.add_argument("--artifact", type=Path)
    p_live.add_argument("--task-started-at", metavar="RFC3339")
    p_live.add_argument("--baseline", type=Path)
    p_live.add_argument("--stale-after-seconds", type=int, default=180)

    for command, help_text in (("doctor", "Inspect the existing server and host without reading screen text"),
                               ("record-registry", "Record approved labels of named panes after identity checks"),
                               ("reconcile", "Plan restoration of missing names, with no input to panes")):
        tool = sub.add_parser(command, help=help_text, allow_abbrev=False)
        tool.add_argument("--session", required=True)
        tool.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
        if command == "doctor":
            tool.add_argument("--caller", action="store_true", help="Check this sender's registration and local capabilities")
        else:
            tool.add_argument("--registry", type=Path, help="Absolute registry path in a private directory")
        if command == "record-registry":
            tool.add_argument("--pane", action="append", required=True, help="Approved pane id, repeat as needed")
        if command == "reconcile":
            tool.add_argument("--ensure-caller-name", metavar="CODE",
                              help="Only fill this caller's missing, owner-approved agent name")
            mode = tool.add_mutually_exclusive_group()
            mode.add_argument("--dry-run", action="store_true", help="Read-only preview (default)")
            mode.add_argument("--apply", action="store_true", help="Restore missing values only")
            tool.add_argument("--exclusive", action="store_true",
                              help="Confirm you already control the naming window. Requires --apply")

    p_audit = sub.add_parser("audit", help="Check workspace, tab, spatial pane and agent labels")
    p_audit.add_argument("--session", help="Herdr session (defaults to the caller session)")

    p_quick = sub.add_parser("quick-set", help="Set selected labels in the caller's Herdr session")
    p_quick.add_argument("--session", help="Herdr session (defaults to the caller session)")
    p_quick.add_argument("--workspace", metavar="LABEL", help="Label for the caller's workspace")
    p_quick.add_argument("--workspace-id", help="Select a workspace in this session for --workspace")
    p_quick.add_argument("--tab", action="append", default=[], metavar="TAB_ID=LABEL")
    p_quick.add_argument("--pane", action="append", default=[], metavar="PANE_ID:ROLE:DUTY[:CODE]")
    p_quick.add_argument("--agent", action="append", default=[], metavar="PANE_ID=CODE")
    p_quick.add_argument("--dry-run", action="store_true")

    p_apply = sub.add_parser("apply", help="Apply validated UI-only workspace/tab/pane/agent labels from a manifest")
    p_apply.add_argument("--manifest", required=True, type=Path)
    p_apply.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "liveness":
        return _liveness_cli(p_live, args)
    try:
        if args.command == "doctor":
            report = doctor(args.session, caller=args.caller)
            if args.json:
                print(json.dumps(report, ensure_ascii=False))
            else:
                for key, value in report.items():
                    print(f"{key} = {json.dumps(value, ensure_ascii=False)}")
            return report["rc"] if args.caller else 3 if report["errors"] else 0
        if args.command in ("reconcile", "record-registry"):
            from herdr_registry import ensure_caller_name, reconcile, record_registry
            if args.registry and not args.registry.is_absolute():
                parser.error("--registry requires an absolute path")
            options = dict(herdr_bin=resolve_herdr_bin(), registry_path=args.registry)
            if args.command == "reconcile":
                if args.exclusive and not args.apply:
                    parser.error("--exclusive requires --apply")
                options.update(apply=args.apply, exclusive=args.exclusive)
                if args.ensure_caller_name is not None:
                    result = ensure_caller_name(args.session, os.environ.get("HERDR_PANE_ID"),
                                                args.ensure_caller_name, **options)
                else:
                    result = reconcile(args.session, **options)
            else:
                result = record_registry(args.session, args.pane, **options)
            print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
            return 0 if result["ok"] else 3
        if args.command == "caller-env":
            info = detect_herdr_caller_env()
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0 if info["inside_herdr"] else 1
        if args.command == "check-draft":
            report = check_pane_compose_draft(resolve_herdr_bin(), args.session, args.pane)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return compose_check_exit_code(report)
        if args.command in {"audit", "quick-set"}:
            session = current_session(args.session) or "default"
            snap = collect_session_snapshot(session)
            if args.command == "audit":
                report = audit_snapshot(snap)
                print(json.dumps(report, indent=2, ensure_ascii=False))
                return 4 if report["issues"] else 0
            manifest = quick_set_manifest(snap, detect_herdr_caller_env(), args)
            result = apply_roster_manifest(manifest, dry_run=args.dry_run)
            print(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if args.command in ("map", "snapshot"):
            if args.all:
                names = discover_live_sessions()
            elif args.session:
                names = [args.session]
            else:
                names = [current_session() or "default"]
            snaps = [collect_session_snapshot(n) for n in names]
            if args.format == "json":
                print(json.dumps({"schema": "herdr-roster-map-v1", "sessions": snaps, "input_sent": False}, ensure_ascii=False, indent=2))
            else:
                print(render_markdown_map(snaps))
            return 0
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        result = apply_roster_manifest(manifest, dry_run=args.dry_run)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (EndpointError, RosterError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        code = exc.code if isinstance(exc, (EndpointError, RosterError)) else type(exc).__name__
        details = exc.details if isinstance(exc, RosterError) else {}
        print(
            json.dumps(
                {"ok": False, "error": {"code": code, "message": str(exc), **details}, "input_sent": False},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
