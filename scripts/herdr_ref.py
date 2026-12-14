#!/usr/bin/env python3
"""herdr-ref: copy, pick, resolve, and hot-reload Herdr pane references across ALL Herdr sessions.

Subcommands (stdlib only, read-only Herdr socket calls except reload-all/toast, zero model tokens):
  copy        copy one-line reference of focused/target pane (bound to prefix+y / ctrl+alt+y)
  pick        interactive multi-select popup across current Herdr (all tabs) or ALL running Herdrs (g)
  resolve     resolve pasted refs (@pC [...], @herdr-targets[...]{...}) or short codes (@pC, @LU, @CM, @FULL)
  reload-all  validate config.toml and hot-reload EVERY running Herdr session server + attached client

Exit codes: 0 ok, 1 cancelled, 2 usage/Herdr error, 3 unresolved or ambiguous reference.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable, Sequence

sys.dont_write_bytecode = True
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from herdr_endpoint import Endpoint, EndpointError, current_session, resolve_endpoint

HERDR_DEFAULT_BIN = "/opt/homebrew/bin/herdr"
LABEL_RE = re.compile(r"^\[(?P<tab>T\d+)·(?P<pos>[A-Za-z0-9]{1,8})\|(?P<code>p[0-9A-Za-z]+)\]")
ROLE_CLI = (
    ("-CX", "codex"),
    ("-CC", "claude"),
    ("AGY", "agy"),
    ("-GK", "grok"),
    ("SH", "shell"),
)
GROUP_RE = re.compile(r"^t(?P<tab>\d+)-(?P<cli>codex|claude|agy|grok|shell)$", re.IGNORECASE)
POSITION_TOKEN_RE = re.compile(r"^(?:[LRC][UDM]?|FULL)$", re.IGNORECASE)
PANE_FIELD_RE = re.compile(r"\bpane=(?P<pane>[\w]+:[\w]+)")
SESSION_FIELD_RE = re.compile(r"\bsession=(?P<session>[A-Za-z0-9_.-]+)")
BLOCK_RE = re.compile(r"@herdr-targets\[(?P<attrs>[^\]]*)\]\{(?P<body>.*?)\}", re.DOTALL)


class RefError(Exception):
    def __init__(self, code: str, message: str, candidates: Sequence["PaneRef"] = ()):
        super().__init__(message)
        self.code = code
        self.message = message
        self.candidates = list(candidates)


@dataclass
class PaneRef:
    session: str
    tab_id: str
    pane_id: str
    code: str
    pos: str
    cli: str
    agent: str
    label: str
    tab_label: str = ""
    tab_mark: str = ""

    def line(self) -> str:
        safe_label = self.label.replace('"', "'")
        return (
            f'@{self.code} [session={self.session} tab={self.tab_id} pane={self.pane_id} pos={self.pos or "?"} '
            f'cli={self.cli} agent={self.agent or "-"} label="{safe_label}"]'
        )


def resolve_herdr_bin(environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    cand_env = env.get("HERDR_BIN_PATH")
    for candidate in (cand_env, HERDR_DEFAULT_BIN, shutil.which("herdr")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "herdr"


def list_running_sessions(*, herdr_bin: str | None = None, runner: Callable[..., Any] = subprocess.run) -> list[str]:
    """Return all currently running Herdr session names via `herdr session list`."""
    binary = herdr_bin or resolve_herdr_bin()
    try:
        proc = runner([binary, "session", "list"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RefError("HERDR_UNAVAILABLE", f"{binary} session list: {exc}") from exc
    if proc.returncode != 0:
        raise RefError("HERDR_UNAVAILABLE", f"{binary} session list exited {proc.returncode}: {(proc.stderr or '')[:300]}")
    sessions: list[str] = []
    for idx, line in enumerate((proc.stdout or "").splitlines()):
        parts = line.split()
        if len(parts) < 2:
            continue
        if idx == 0 and parts[0] == "name" and parts[1] == "status":
            continue
        name, status = parts[0], parts[1]
        if status == "running":
            sessions.append(name)
    return sessions


def _cli_from(agent_kind: str | None, label: str) -> str:
    if agent_kind:
        return str(agent_kind)
    upper = label.upper()
    role_segment = upper.split("]", 1)[-1].split("·", 1)[0]
    for marker, cli in ROLE_CLI:
        if marker in role_segment:
            return cli
    return "shell" if not label else "unknown"


def _fallback_label(p: dict[str, Any]) -> str:
    raw_label = str(p.get("label") or "").strip()
    if raw_label:
        return raw_label
    title = str(p.get("terminal_title_stripped") or p.get("terminal_title") or "").strip()
    cwd = str(p.get("foreground_cwd") or p.get("cwd") or "").strip()
    cwd_tail = Path(cwd).name if cwd else ""
    agent = str(p.get("agent") or "shell")
    if title and cwd_tail and cwd_tail not in title:
        return f"({agent} · {title} · {cwd_tail})"
    if title:
        return f"({agent} · {title})"
    if cwd_tail:
        return f"({agent} · {cwd_tail})"
    return f"({agent} · {p.get('pane_id', 'pane')})"


def _resolve(session, binary, runner) -> Endpoint:
    try:
        return resolve_endpoint(session, runner=None if runner is subprocess.run else runner, herdr_bin=binary)
    except EndpointError as exc:
        raise RefError("HERDR_UNAVAILABLE", f"Endpoint check failed ({exc.code})") from exc


def _call(endpoint: Endpoint, runner, *args):
    try:
        endpoint.verify()
        proc = runner([*endpoint.prefix, *args], env=endpoint.env, capture_output=True,
                      text=True, timeout=10, check=False)
        endpoint.verify()
        return proc
    except (EndpointError, OSError, subprocess.SubprocessError) as exc:
        raise RefError("HERDR_UNAVAILABLE", f"Herdr call failed ({exc})") from exc


def collect_panes(session: str, *, herdr_bin: str | None = None, runner: Callable[..., Any] = subprocess.run,
                  endpoint: Endpoint | None = None) -> list[PaneRef]:
    """Join `pane list`, `agent list` and `tab list` into PaneRef rows (read-only socket calls)."""
    endpoint = endpoint or _resolve(session, herdr_bin or resolve_herdr_bin(), runner)
    if session and session != endpoint.session:
        raise RefError("SESSION_MISMATCH", "The selected endpoint belongs to another session")

    def call(*args: str) -> dict[str, Any]:
        argv = [*endpoint.prefix, *args]
        proc = _call(endpoint, runner, *args)
        if proc.returncode != 0:
            raise RefError("HERDR_UNAVAILABLE", f"{' '.join(argv)} exited {proc.returncode}: {(proc.stderr or '')[:300]}")
        try:
            return json.loads(proc.stdout or "{}").get("result") or {}
        except json.JSONDecodeError as exc:
            raise RefError("HERDR_UNAVAILABLE", f"{' '.join(argv)} returned non-JSON output") from exc

    panes = call("pane", "list").get("panes") or []
    names = {a.get("pane_id"): a.get("name") or "" for a in call("agent", "list").get("agents") or []}
    tabs = {t.get("tab_id"): t.get("label") or "" for t in call("tab", "list").get("tabs") or []}
    rows: list[PaneRef] = []
    for p in panes:
        pane_id = str(p.get("pane_id") or "")
        raw_label = str(p.get("label") or "").strip()
        m = LABEL_RE.match(raw_label)
        display_label = _fallback_label(p)
        rows.append(
            PaneRef(
                session=endpoint.session,
                tab_id=str(p.get("tab_id") or ""),
                pane_id=pane_id,
                code=m.group("code") if m else pane_id.split(":")[-1],
                pos=m.group("pos").upper() if m else "",
                cli=_cli_from(p.get("agent"), raw_label),
                agent=str(names.get(pane_id) or ""),
                label=display_label,
                tab_label=str(tabs.get(p.get("tab_id")) or ""),
                tab_mark=m.group("tab") if m else "",
            )
        )
    return rows


def collect_all_sessions_panes(
    *,
    preferred_session: str = "",
    herdr_bin: str | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> list[PaneRef]:
    sessions = list_running_sessions(herdr_bin=herdr_bin, runner=runner)
    if preferred_session and preferred_session in sessions:
        sessions = [preferred_session, *[s for s in sessions if s != preferred_session]]
    all_rows: list[PaneRef] = []
    for s in sessions:
        try:
            all_rows.extend(collect_panes(s, herdr_bin=herdr_bin, runner=runner))
        except RefError:
            continue
    return all_rows


def current_tab(explicit: str | None, rows: Sequence[PaneRef], environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    tab = explicit or env.get("HERDR_ACTIVE_TAB_ID") or env.get("HERDR_TAB_ID") or ""
    if tab:
        return str(tab)
    pane = env.get("HERDR_ACTIVE_PANE_ID") or env.get("HERDR_PANE_ID") or ""
    return next((r.tab_id for r in rows if r.pane_id == pane), "")


def _one(token: str, matches: list[PaneRef], what: str) -> PaneRef:
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise RefError("NOT_FOUND", f"{token}: no pane matches {what}")
    raise RefError("AMBIGUOUS", f"{token}: {len(matches)} panes match {what}", matches)


def resolve_token(
    token: str,
    rows: Sequence[PaneRef],
    tab: str,
    *,
    session_loader: Callable[[str], list[PaneRef]] | None = None,
) -> list[PaneRef]:
    """Resolve one token. Supports cross-session refs containing session=<name>."""
    raw = token.strip()
    sess_match = SESSION_FIELD_RE.search(raw)
    target_rows = rows
    if sess_match and session_loader is not None:
        ref_sess = sess_match.group("session")
        if not rows or rows[0].session != ref_sess:
            target_rows = session_loader(ref_sess)

    pane_field = PANE_FIELD_RE.search(raw)
    if pane_field:
        target_pane = pane_field.group("pane")
        return [_one(raw, [r for r in target_rows if r.pane_id == target_pane], target_pane)]

    key = raw.lstrip("@").strip().rstrip(",，;；")
    if not key:
        raise RefError("NOT_FOUND", f"{token!r}: empty reference")
    if "/" in key and ":" in key:  # session/w1:p1 shorthand
        ref_sess, pane_part = key.split("/", 1)
        if session_loader is not None:
            target_rows = session_loader(ref_sess)
        return [_one(raw, [r for r in target_rows if r.pane_id == pane_part], key)]
    if ":" in key:
        return [_one(raw, [r for r in target_rows if r.pane_id == key], key)]
    group = GROUP_RE.match(key)
    if group:
        mark, cli = f"T{group.group('tab')}", group.group("cli").lower()
        found = [r for r in target_rows if r.tab_mark.upper() == mark and r.cli == cli]
        if not found:
            raise RefError("NOT_FOUND", f"{token}: no {cli} pane carries a [{mark}·…] label")
        return found
    if POSITION_TOKEN_RE.match(key):
        pos_upper = key.upper()
        if not tab:
            raise RefError("TAB_REQUIRED", f"{token}: position codes need --tab or HERDR_TAB_ID")
        return [_one(raw, [r for r in target_rows if r.tab_id == tab and r.pos.upper() == pos_upper], f"pos={pos_upper} in tab {tab}")]
    if re.fullmatch(r"p[0-9A-Za-z]+", key):
        # Prefer current tab if unique there when session has multiple tabs, else require uniqueness across session.
        exact_session = [r for r in target_rows if r.code == key or r.pane_id.endswith(":" + key)]
        if len(exact_session) > 1 and tab:
            in_tab = [r for r in exact_session if r.tab_id == tab]
            if len(in_tab) == 1:
                return in_tab
        return [_one(raw, exact_session, key)]
    return [_one(raw, [r for r in target_rows if r.agent == key], f"agent name {key}")]


def split_tokens(texts: Sequence[str]) -> list[str]:
    """Expand pasted @herdr-targets blocks and free text into individual reference tokens."""
    tokens: list[str] = []
    for text in texts:
        rest = text
        for block in BLOCK_RE.finditer(text):
            attrs = block.group("attrs")
            block_sess_m = SESSION_FIELD_RE.search(attrs)
            block_sess = block_sess_m.group("session") if block_sess_m else ""
            for line in block.group("body").splitlines():
                line_s = line.strip()
                if not line_s:
                    continue
                parts = [seg.strip() for seg in line_s.split("|")]
                first = parts[0]
                line_sess_m = SESSION_FIELD_RE.search(line_s)
                eff_sess = line_sess_m.group("session") if line_sess_m else block_sess
                if first:
                    if eff_sess and "/" not in first and "session=" not in first:
                        tokens.append(f"pane={first} session={eff_sess}")
                    else:
                        tokens.append(first)
            rest = rest.replace(block.group(0), " ")
        for line_ref in re.finditer(r"@p[0-9A-Za-z]+\s*\[[^\]]*\]", rest):
            tokens.append(line_ref.group(0))
            rest = rest.replace(line_ref.group(0), " ")
        tokens.extend(
            t for t in re.findall(r"@?[A-Za-z0-9_./:-]+", rest)
            if t.startswith("@") or ":" in t or t == rest.strip()
        )
    return tokens


def format_block(default_session: str, rows: Sequence[PaneRef]) -> str:
    unique_sessions = sorted({r.session for r in rows if r.session})
    multi_session = len(unique_sessions) > 1
    header_sess = "multi" if multi_session else (unique_sessions[0] if unique_sessions else (default_session or "default"))
    widths = [
        max((len(f"{r.session}/{r.pane_id}" if multi_session else r.pane_id) for r in rows), default=0),
        max((len(r.pos or "?") for r in rows), default=0),
        max((len(r.cli) for r in rows), default=0),
        max((len(r.agent or "-") for r in rows), default=0),
    ]
    lines = [f"@herdr-targets[session={header_sess}]{{"]
    for r in rows:
        id_cell = f"{r.session}/{r.pane_id}" if multi_session else r.pane_id
        cells = [id_cell, f"pos={r.pos or '?'}", r.cli, r.agent or "-"]
        pads = [widths[0], widths[1] + 4, widths[2], widths[3]]
        lines.append("  " + " | ".join(c.ljust(w) for c, w in zip(cells, pads)) + f" | {r.label}")
    lines.append("}")
    return "\n".join(lines)


def to_clipboard(text: str, *, runner: Callable[..., Any] = subprocess.run) -> bool:
    for candidate in ("/usr/bin/pbcopy", shutil.which("pbcopy")):
        if candidate and os.path.isfile(candidate):
            return runner([candidate], input=text, text=True, check=False).returncode == 0
    return False


def _cell_width(text: str) -> int:
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _clip(text: str, width: int) -> str:
    out, used = "", 0
    for ch in text:
        w = _cell_width(ch)
        if used + w > width:
            break
        out, used = out + ch, used + w
    return out


def _order_session_rows(rows: Sequence[PaneRef], active_tab: str) -> list[PaneRef]:
    if not active_tab:
        return list(rows)
    in_tab = [r for r in rows if r.tab_id == active_tab]
    other_tabs = [r for r in rows if r.tab_id != active_tab]
    return [*in_tab, *other_tabs]


def pick_interactive(
    session_rows: Sequence[PaneRef],
    tab: str,
    *,
    global_loader: Callable[[], list[PaneRef]] | None = None,
) -> list[PaneRef] | None:
    """curses multi-select:
    - Default mode='session': ALL tabs in current Herdr session (current tab sorted first with ★)
    - 't': toggle 'tab' (current tab only) <-> 'session' (all tabs in current Herdr)
    - 'g': toggle 'global' (ALL running Herdr sessions on this Mac!)
    - 1-9 or Space: toggle checkmark; 'a': select/clear all visible
    - Enter: copy checked rows (or highlighted cursor row if none checked!)
    - Esc / q: cancel
    """
    import curses
    import locale

    locale.setlocale(locale.LC_ALL, "")
    ordered_session = _order_session_rows(session_rows, tab)
    cached_global: list[PaneRef] | None = None
    state: dict[str, Any] = {
        "mode": "session",  # "session" | "tab" | "global"
        "cursor": 0,
        "scroll": 0,
        "chosen": set(),  # set of (session, pane_id)
    }

    def key_of(r: PaneRef) -> tuple[str, str]:
        return (r.session, r.pane_id)

    def visible() -> list[PaneRef]:
        nonlocal cached_global
        mode = state["mode"]
        if mode == "tab" and tab:
            return [r for r in ordered_session if r.tab_id == tab]
        if mode == "global":
            if cached_global is None:
                cached_global = global_loader() if global_loader is not None else list(ordered_session)
            return cached_global
        return ordered_session

    def draw(scr: Any) -> None:
        scr.erase()
        height, width = scr.getmaxyx()
        rows = visible()
        mode = state["mode"]
        sess_name = ordered_session[0].session if ordered_session else "default"
        if mode == "tab":
            scope = f"仅当前Tab({tab}, {len(rows)}项)"
        elif mode == "global":
            scope = f"全机所有Herdr({len(rows)}项)"
        else:
            scope = f"本Herdr全部Tab({sess_name}, {len(rows)}项)"
        header = f"herdr-ref [{scope}] | Space/1-9勾选 Enter复制(未勾则拷当前行) t切本Tab g切全机Herdr a全选 q取消"
        list_h = max(1, height - 2)
        if state["cursor"] < state["scroll"]:
            state["scroll"] = state["cursor"]
        elif state["cursor"] >= state["scroll"] + list_h:
            state["scroll"] = state["cursor"] - list_h + 1
        try:
            scr.addstr(0, 0, _clip(header, max(1, width - 1)), curses.A_BOLD)
            window = rows[state["scroll"] : state["scroll"] + list_h]
            for offset, r in enumerate(window):
                idx = state["scroll"] + offset
                mark = "[x]" if key_of(r) in state["chosen"] else "[ ]"
                star = "*" if (r.tab_id == tab and mode != "global") else " "
                prefix_id = f"{r.session}/{r.pane_id}" if mode == "global" else f"{r.tab_id}:{r.code}"
                text = f"{idx + 1:>2}{star}{mark} {prefix_id:<18} ({r.pos or '?':<4}) {r.cli:<6} {r.agent or '-':<15} {r.label}"
                attr = curses.A_REVERSE if idx == state["cursor"] else curses.A_NORMAL
                scr.addstr(offset + 2, 0, _clip(text, max(1, width - 1)), attr)
        except curses.error:
            pass
        scr.refresh()

    def loop(scr: Any) -> list[PaneRef] | None:
        curses.curs_set(0)
        while True:
            rows = visible()
            state["cursor"] = min(state["cursor"], max(0, len(rows) - 1))
            draw(scr)
            key = scr.getch()
            if key in (27, ord("q")):
                return None
            if key in (10, 13, curses.KEY_ENTER):
                picked = [r for r in rows if key_of(r) in state["chosen"]]
                if not picked and rows:
                    picked = [rows[state["cursor"]]]
                return picked
            if key == ord("t"):
                state["mode"] = "tab" if state["mode"] != "tab" else "session"
                state["cursor"] = 0
                state["scroll"] = 0
            elif key == ord("g"):
                state["mode"] = "global" if state["mode"] != "global" else "session"
                state["cursor"] = 0
                state["scroll"] = 0
            elif key == ord("a"):
                vis_keys = {key_of(r) for r in rows}
                if vis_keys and vis_keys.issubset(state["chosen"]):
                    state["chosen"] -= vis_keys
                else:
                    state["chosen"] |= vis_keys
            elif key in (curses.KEY_UP, ord("k")):
                state["cursor"] = max(0, state["cursor"] - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                state["cursor"] = min(max(0, len(rows) - 1), state["cursor"] + 1)
            elif key == ord(" ") or ord("1") <= key <= ord("9"):
                idx = state["cursor"] if key == ord(" ") else key - ord("1")
                if 0 <= idx < len(rows):
                    state["chosen"] ^= {key_of(rows[idx])}

    return curses.wrapper(loop)


def _emit(text: str, args: argparse.Namespace) -> None:
    print(text)
    if not args.no_clipboard and not to_clipboard(text + "\n"):
        print("herdr-ref: pbcopy unavailable; text printed only", file=sys.stderr)


def cmd_copy(args: argparse.Namespace, rows: list[PaneRef], *, endpoint: Endpoint, runner) -> int:
    pane = args.pane or os.environ.get("HERDR_ACTIVE_PANE_ID") or os.environ.get("HERDR_PANE_ID") or ""
    if not pane:
        raise RefError("PANE_REQUIRED", "copy needs --pane or HERDR_ACTIVE_PANE_ID (set by a [[keys.command]] binding)")
    ref = _one(pane, [r for r in rows if r.pane_id == pane], pane)
    _emit(ref.line(), args)
    if args.notify:
        _call(endpoint, runner, "notification", "show", f"已复制 @{ref.code} ({ref.session})",
              "--body", ref.label or ref.pane_id, "--position", "bottom-right")
    return 0


def cmd_pick(
    args: argparse.Namespace,
    rows: list[PaneRef],
    *,
    session: str = "",
    runner: Callable[..., Any] = subprocess.run,
) -> int:
    tab = current_tab(args.tab, rows)
    if args.all_sessions:
        base_rows = collect_all_sessions_panes(preferred_session=session, runner=runner)
    elif args.tab_only and tab:
        base_rows = [r for r in rows if r.tab_id == tab]
    elif args.all_tabs:
        base_rows = _order_session_rows(rows, tab)
    else:
        base_rows = _order_session_rows(rows, tab)

    if args.non_interactive:
        scope = [r for r in rows if r.tab_id == tab] if (args.tab and not args.all_tabs and not args.all_sessions) else base_rows
        try:
            picks = [scope[int(n) - 1] for n in str(args.select or "").split(",") if n.strip()]
        except (ValueError, IndexError) as exc:
            raise RefError("BAD_SELECTION", f"--select {args.select!r} is outside 1..{len(scope)}") from exc
    else:
        picks = pick_interactive(
            rows,
            tab,
            global_loader=lambda: collect_all_sessions_panes(preferred_session=session, runner=runner),
        )
        if picks is None:
            return 1
    if not picks:
        raise RefError("NOTHING_SELECTED", "no pane selected")
    _emit(format_block(session or (rows[0].session if rows else "default"), picks), args)
    return 0


def cmd_resolve(
    args: argparse.Namespace,
    rows: list[PaneRef],
    *,
    session: str = "",
    runner: Callable[..., Any] = subprocess.run,
) -> int:
    tab = current_tab(args.tab, rows)
    cache: dict[str, list[PaneRef]] = {}
    if session:
        cache[session] = rows

    def load_session(sess_name: str) -> list[PaneRef]:
        if sess_name not in cache:
            cache[sess_name] = collect_panes(sess_name, runner=runner)
        return cache[sess_name]

    resolved: list[PaneRef] = []
    errors: list[dict[str, Any]] = []
    for token in split_tokens(args.tokens):
        try:
            for r in resolve_token(token, rows, tab, session_loader=load_session):
                if r not in resolved:
                    resolved.append(r)
        except RefError as exc:
            errors.append(
                {
                    "token": token,
                    "code": exc.code,
                    "message": exc.message,
                    "candidates": [asdict(c) for c in exc.candidates],
                }
            )
    if args.json:
        print(json.dumps({"tab": tab, "targets": [asdict(r) for r in resolved], "errors": errors}, ensure_ascii=False, indent=2))
    else:
        for r in resolved:
            print(f"{r.session}\t{r.pane_id}\t{r.agent or '-'}\t{r.cli}\t{r.label}")
        for e in errors:
            print(f"herdr-ref: {e['code']}: {e['message']}", file=sys.stderr)
            for c in e["candidates"]:
                print(f"  candidate {c['session']}/{c['pane_id']} {c['label']}", file=sys.stderr)
    return 3 if errors else 0


def cmd_reload_all(args: argparse.Namespace, *, runner: Callable[..., Any] = subprocess.run) -> int:
    """Validate config.toml and reload every running Herdr session (server + attached clients)."""
    binary = resolve_herdr_bin()
    chk = runner([binary, "config", "check"], capture_output=True, text=True, timeout=10, check=False)
    if chk.returncode != 0:
        raise RefError("CONFIG_INVALID", f"herdr config check failed: {(chk.stderr or chk.stdout or '')[:400]}")
    sessions = list_running_sessions(herdr_bin=binary, runner=runner)
    results: list[dict[str, Any]] = []
    failed = 0
    for s in sessions:
        try:
            endpoint = _resolve(s, binary, runner)
            proc = _call(endpoint, runner, "server", "reload-config")
        except RefError as exc:
            failed += 1
            results.append({"session": s, "applied": False, "diagnostics": [exc.message], "returncode": 2})
            continue
        ok = False
        diag: list[Any] = []
        if proc.returncode == 0:
            try:
                payload = json.loads(proc.stdout or "{}").get("result") or {}
                ok = payload.get("status") == "applied"
                diag = payload.get("diagnostics") or []
            except json.JSONDecodeError:
                ok = False
        if not ok or diag:
            failed += 1
        results.append({"session": s, "applied": ok, "diagnostics": diag, "returncode": proc.returncode})
    if getattr(args, "json", False):
        print(json.dumps({"config_check": "ok", "reloaded_count": len(results) - failed, "total_running": len(results), "sessions": results}, ensure_ascii=False, indent=2))
    else:
        for item in results:
            status_str = "APPLIED" if item["applied"] and not item["diagnostics"] else f"FAILED({item['diagnostics']})"
            print(f"{item['session']}\t{status_str}")
    return 2 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    session_opt = argparse.ArgumentParser(add_help=False)
    session_opt.add_argument(
        "--session",
        default=argparse.SUPPRESS,
        help="Herdr session (default: HERDR_SESSION or the inherited socket)",
    )
    parser = argparse.ArgumentParser(prog="herdr-ref", description=__doc__.split("\n\n")[0], parents=[session_opt])
    sub = parser.add_subparsers(dest="command", required=True)

    p_copy = sub.add_parser("copy", help="copy a one-line reference of one pane", parents=[session_opt])
    p_copy.add_argument("--pane", help="pane id such as w1:pC (default: HERDR_ACTIVE_PANE_ID)")
    p_copy.add_argument("--notify", action="store_true", help="show a Herdr toast after copying")

    p_pick = sub.add_parser("pick", help="multi-select panes and copy an @herdr-targets block", parents=[session_opt])
    p_pick.add_argument("--all-tabs", action="store_true", help="list every tab in current Herdr (default in UI)")
    p_pick.add_argument("--tab-only", action="store_true", help="restrict list to current tab only")
    p_pick.add_argument("--all-sessions", action="store_true", help="list panes across ALL running Herdr sessions")
    p_pick.add_argument("--tab", help="tab id (default: HERDR_ACTIVE_TAB_ID / HERDR_TAB_ID)")
    p_pick.add_argument("--non-interactive", action="store_true", help="select by row numbers instead of the UI")
    p_pick.add_argument("--select", help="comma-separated 1-based rows for --non-interactive")

    p_res = sub.add_parser("resolve", help="resolve pasted refs or short codes to exact panes", parents=[session_opt])
    p_res.add_argument("tokens", nargs="+", help="@pC, @LU, @CM, @FULL, @t2-codex, w1:pB, stata/w1:p1, or pasted blocks")
    p_res.add_argument("--tab", help="tab id for position codes (default: HERDR_TAB_ID)")
    p_res.add_argument("--json", action="store_true", help="emit JSON")

    p_rel = sub.add_parser("reload-all", help="validate config.toml and hot-reload all running Herdr sessions")
    p_rel.add_argument("--json", action="store_true", help="emit JSON")

    for p in (p_copy, p_pick):
        p.add_argument("--no-clipboard", action="store_true", help="print only, do not call pbcopy")
    p_res.set_defaults(no_clipboard=True)
    p_rel.set_defaults(no_clipboard=True)
    return parser


def main(argv: Sequence[str] | None = None, *, runner: Callable[..., Any] = subprocess.run) -> int:
    args = build_parser().parse_args(argv)
    args.session = getattr(args, "session", None)
    try:
        if args.command == "reload-all":
            return cmd_reload_all(args, runner=runner)
        endpoint = _resolve(args.session, resolve_herdr_bin(), runner)
        session = endpoint.session
        rows = collect_panes(session, runner=runner, endpoint=endpoint)
        if args.command == "copy":
            return cmd_copy(args, rows, endpoint=endpoint, runner=runner)
        if args.command == "pick":
            return cmd_pick(args, rows, session=session, runner=runner)
        return cmd_resolve(args, rows, session=session, runner=runner)
    except RefError as exc:
        print(f"herdr-ref: {exc.code}: {exc.message}", file=sys.stderr)
        for c in exc.candidates:
            print(f"  candidate {c.session}/{c.pane_id} {c.label}", file=sys.stderr)
        return 3 if exc.code in {"NOT_FOUND", "AMBIGUOUS", "TAB_REQUIRED"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
