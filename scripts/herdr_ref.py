#!/usr/bin/env python3
"""herdr-ref: copy, pick and resolve Herdr pane references without typing pane labels.

Subcommands (stdlib only, read-only Herdr CLI calls, zero model tokens):
  copy     one-line reference of one pane (default: HERDR_ACTIVE_PANE_ID from a [[keys.command]] binding)
  pick     interactive multi-select of panes in the current tab, copied as an @herdr-targets block
  resolve  turn pasted refs or short codes (@pC, @LU, @t2-codex, @herdr-targets{...}) into exact panes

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

HERDR_DEFAULT_BIN = "/opt/homebrew/bin/herdr"
LABEL_RE = re.compile(r"^\[(?P<tab>T\d+)·(?P<pos>[A-Z]{1,3})\|(?P<code>p[0-9A-Za-z]+)\]")
ROLE_CLI = (("-CX", "codex"), ("-CC", "claude"), ("AGY", "agy"))
GROUP_RE = re.compile(r"^t(?P<tab>\d+)-(?P<cli>codex|claude|agy)$", re.IGNORECASE)
POSITION_TOKEN_RE = re.compile(r"^[LRC][UD]?$")
PANE_FIELD_RE = re.compile(r"\bpane=(?P<pane>[\w]+:[\w]+)")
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
        return (
            f'@{self.code} [session={self.session} tab={self.tab_id} pane={self.pane_id} pos={self.pos or "?"} '
            f'cli={self.cli} agent={self.agent or "-"} label="{self.label}"]'
        )


def resolve_herdr_bin(environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    for candidate in (env.get("HERDR_BIN_PATH"), HERDR_DEFAULT_BIN, shutil.which("herdr")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return "herdr"


def current_session(explicit: str | None = None, environ: dict[str, str] | None = None) -> str:
    """Session name from --session, HERDR_SESSION, or the sessions/<name>/herdr.sock socket path."""
    env = os.environ if environ is None else environ
    if explicit:
        return explicit
    if env.get("HERDR_SESSION"):
        return str(env["HERDR_SESSION"])
    sock = Path(str(env.get("HERDR_SOCKET_PATH") or ""))
    if sock.name == "herdr.sock" and sock.parent.parent.name == "sessions":
        return sock.parent.name
    return ""


def _cli_from(agent_kind: str | None, label: str) -> str:
    if agent_kind:
        return str(agent_kind)
    role = label.split("]", 1)[-1].split("·", 1)[0].upper()
    for marker, cli in ROLE_CLI:
        if marker in role:
            return cli
    return "unknown"


def collect_panes(session: str, *, herdr_bin: str | None = None, runner: Callable[..., Any] = subprocess.run) -> list[PaneRef]:
    """Join `pane list`, `agent list` and `tab list` into PaneRef rows (read-only socket calls)."""
    binary = herdr_bin or resolve_herdr_bin()

    def call(*args: str) -> dict[str, Any]:
        argv = [binary, *(["--session", session] if session else []), *args]
        try:
            proc = runner(argv, capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise RefError("HERDR_UNAVAILABLE", f"{' '.join(argv)}: {exc}") from exc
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
        label = str(p.get("label") or "")
        m = LABEL_RE.match(label)
        rows.append(
            PaneRef(
                session=session or "default",
                tab_id=str(p.get("tab_id") or ""),
                pane_id=pane_id,
                code=m.group("code") if m else pane_id.split(":")[-1],
                pos=m.group("pos") if m else "",
                cli=_cli_from(p.get("agent"), label),
                agent=str(names.get(pane_id) or ""),
                label=label,
                tab_label=str(tabs.get(p.get("tab_id")) or ""),
                tab_mark=m.group("tab") if m else "",
            )
        )
    return rows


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


def resolve_token(token: str, rows: Sequence[PaneRef], tab: str) -> list[PaneRef]:
    """Resolve one token. Position codes are tab-scoped; nothing is guessed when a match is not unique."""
    raw = token.strip()
    pane_field = PANE_FIELD_RE.search(raw)
    if pane_field:  # a pasted `@pC [... pane=w1:pC ...]` line
        return [_one(raw, [r for r in rows if r.pane_id == pane_field.group("pane")], pane_field.group("pane"))]
    key = raw.lstrip("@").strip().rstrip(",，;；")
    if not key:
        raise RefError("NOT_FOUND", f"{token!r}: empty reference")
    if ":" in key:  # full pane id such as w1:pB
        return [_one(raw, [r for r in rows if r.pane_id == key], key)]
    group = GROUP_RE.match(key)
    if group:
        mark, cli = f"T{group.group('tab')}", group.group("cli").lower()
        found = [r for r in rows if r.tab_mark == mark and r.cli == cli]
        if not found:
            raise RefError("NOT_FOUND", f"{token}: no {cli} pane carries a [{mark}·…] label")
        return found
    if POSITION_TOKEN_RE.match(key):
        if not tab:
            raise RefError("TAB_REQUIRED", f"{token}: position codes need --tab or HERDR_TAB_ID")
        return [_one(raw, [r for r in rows if r.tab_id == tab and r.pos == key], f"pos={key} in tab {tab}")]
    if re.fullmatch(r"p[0-9A-Za-z]+", key):
        return [_one(raw, [r for r in rows if r.code == key or r.pane_id.endswith(":" + key)], key)]
    return [_one(raw, [r for r in rows if r.agent == key], f"agent name {key}")]


def split_tokens(texts: Sequence[str]) -> list[str]:
    """Expand pasted @herdr-targets blocks and free text into individual reference tokens."""
    tokens: list[str] = []
    for text in texts:
        rest = text
        for block in BLOCK_RE.finditer(text):
            for line in block.group("body").splitlines():
                first = line.split("|", 1)[0].strip()
                if first:
                    tokens.append(first)
            rest = rest.replace(block.group(0), " ")
        for line_ref in re.finditer(r"@p[0-9A-Za-z]+\s*\[[^\]]*\]", rest):
            tokens.append(line_ref.group(0))
            rest = rest.replace(line_ref.group(0), " ")
        tokens.extend(t for t in re.findall(r"@?[\w:.-]+", rest) if t.startswith("@") or ":" in t or t == rest.strip())
    return tokens


def format_block(session: str, rows: Sequence[PaneRef]) -> str:
    widths = [max((len(getattr(r, f)) for r in rows), default=0) for f in ("pane_id", "pos", "cli", "agent")]
    lines = [f"@herdr-targets[session={session}]{{"]
    for r in rows:
        cells = [r.pane_id, f"pos={r.pos or '?'}", r.cli, r.agent or "-"]
        pads = [widths[0], widths[1] + 4, widths[2], widths[3]]
        lines.append("  " + " | ".join(c.ljust(w) for c, w in zip(cells, pads)) + f" | {r.label}")
    lines.append("}")
    return "\n".join(lines)


def to_clipboard(text: str, *, runner: Callable[..., Any] = subprocess.run) -> bool:
    pbcopy = shutil.which("pbcopy")
    if not pbcopy:
        return False
    return runner([pbcopy], input=text, text=True, check=False).returncode == 0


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


def pick_interactive(rows_all: Sequence[PaneRef], tab: str) -> list[PaneRef] | None:
    """curses multi-select: 1-9 or Space toggle, Up/Down move, a = all tabs, Enter copy, Esc/q cancel."""
    import curses
    import locale

    locale.setlocale(locale.LC_ALL, "")
    state = {"all": not tab, "cursor": 0, "chosen": set()}

    def visible() -> list[PaneRef]:
        return [r for r in rows_all if state["all"] or r.tab_id == tab]

    def draw(scr: Any) -> None:
        scr.erase()
        height, width = scr.getmaxyx()
        scope = "全部 Tab" if state["all"] else f"当前 Tab {tab}"
        header = f"herdr-ref pick · {scope} · 1-9/空格 勾选 · ↑↓ 移动 · a 切换范围 · Enter 复制 · Esc/q 取消"
        try:
            scr.addstr(0, 0, _clip(header, width - 1))
            for i, r in enumerate(visible()[: max(0, height - 2)]):
                mark = "[x]" if r.pane_id in state["chosen"] else "[ ]"
                text = f"{i + 1:>2} {mark} {r.code}({r.pos or '?'}) {r.cli:<7} {r.agent or '-':<16} {r.label}"
                attr = curses.A_REVERSE if i == state["cursor"] else curses.A_NORMAL
                scr.addstr(i + 2, 0, _clip(text, width - 1), attr)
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
                return [r for r in rows if r.pane_id in state["chosen"]]
            if key == ord("a"):
                state["all"] = not state["all"]
            elif key in (curses.KEY_UP, ord("k")):
                state["cursor"] = max(0, state["cursor"] - 1)
            elif key in (curses.KEY_DOWN, ord("j")):
                state["cursor"] = min(len(rows) - 1, state["cursor"] + 1)
            elif key == ord(" ") or ord("1") <= key <= ord("9"):
                idx = state["cursor"] if key == ord(" ") else key - ord("1")
                if 0 <= idx < len(rows):
                    state["chosen"] ^= {rows[idx].pane_id}

    return curses.wrapper(loop)


def _emit(text: str, args: argparse.Namespace) -> None:
    print(text)
    if not args.no_clipboard and not to_clipboard(text + "\n"):
        print("herdr-ref: pbcopy unavailable; text printed only", file=sys.stderr)


def cmd_copy(args: argparse.Namespace, rows: list[PaneRef]) -> int:
    pane = args.pane or os.environ.get("HERDR_ACTIVE_PANE_ID") or os.environ.get("HERDR_PANE_ID") or ""
    if not pane:
        raise RefError("PANE_REQUIRED", "copy needs --pane or HERDR_ACTIVE_PANE_ID (set by a [[keys.command]] binding)")
    ref = _one(pane, [r for r in rows if r.pane_id == pane], pane)
    _emit(ref.line(), args)
    if args.notify:
        subprocess.run(
            [resolve_herdr_bin(), *(["--session", args.session] if args.session else []),
             "notification", "show", f"已复制 @{ref.code}", "--body", ref.label, "--position", "bottom-right"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    return 0


def cmd_pick(args: argparse.Namespace, rows: list[PaneRef]) -> int:
    tab = "" if args.all_tabs else current_tab(args.tab, rows)
    scope = [r for r in rows if not tab or r.tab_id == tab]
    if args.non_interactive:
        try:
            picks = [scope[int(n) - 1] for n in str(args.select or "").split(",") if n.strip()]
        except (ValueError, IndexError) as exc:
            raise RefError("BAD_SELECTION", f"--select {args.select!r} is outside 1..{len(scope)}") from exc
    else:
        picks = pick_interactive(rows, tab)
        if picks is None:
            return 1
    if not picks:
        raise RefError("NOTHING_SELECTED", "no pane selected")
    _emit(format_block(rows[0].session if rows else args.session or "default", picks), args)
    return 0


def cmd_resolve(args: argparse.Namespace, rows: list[PaneRef]) -> int:
    tab = current_tab(args.tab, rows)
    resolved: list[PaneRef] = []
    errors: list[dict[str, Any]] = []
    for token in split_tokens(args.tokens):
        try:
            for r in resolve_token(token, rows, tab):
                if r not in resolved:
                    resolved.append(r)
        except RefError as exc:
            errors.append({"token": token, "code": exc.code, "message": exc.message,
                           "candidates": [asdict(c) for c in exc.candidates]})
    if args.json:
        print(json.dumps({"tab": tab, "targets": [asdict(r) for r in resolved], "errors": errors},
                         ensure_ascii=False, indent=2))
    else:
        for r in resolved:
            print(f"{r.pane_id}\t{r.agent or '-'}\t{r.cli}\t{r.label}")
        for e in errors:
            print(f"herdr-ref: {e['code']}: {e['message']}", file=sys.stderr)
            for c in e["candidates"]:
                print(f"  candidate {c['pane_id']} {c['label']}", file=sys.stderr)
    return 3 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    session_opt = argparse.ArgumentParser(add_help=False)
    session_opt.add_argument("--session", default=argparse.SUPPRESS,
                             help="Herdr session (default: HERDR_SESSION or the inherited socket)")
    parser = argparse.ArgumentParser(prog="herdr-ref", description=__doc__.split("\n\n")[0], parents=[session_opt])
    sub = parser.add_subparsers(dest="command", required=True)
    p_copy = sub.add_parser("copy", help="copy a one-line reference of one pane", parents=[session_opt])
    p_copy.add_argument("--pane", help="pane id such as w1:pC (default: HERDR_ACTIVE_PANE_ID)")
    p_copy.add_argument("--notify", action="store_true", help="show a Herdr toast after copying")
    p_pick = sub.add_parser("pick", help="multi-select panes and copy an @herdr-targets block", parents=[session_opt])
    p_pick.add_argument("--all-tabs", action="store_true", help="list every tab instead of the current one")
    p_pick.add_argument("--tab", help="tab id (default: HERDR_ACTIVE_TAB_ID / HERDR_TAB_ID)")
    p_pick.add_argument("--non-interactive", action="store_true", help="select by row numbers instead of the UI")
    p_pick.add_argument("--select", help="comma-separated 1-based rows for --non-interactive")
    p_res = sub.add_parser("resolve", help="resolve pasted refs or short codes to exact panes", parents=[session_opt])
    p_res.add_argument("tokens", nargs="+", help="@pC, @LU, @t2-codex, w1:pB, agent names or pasted blocks")
    p_res.add_argument("--tab", help="tab id for position codes (default: HERDR_TAB_ID)")
    p_res.add_argument("--json", action="store_true", help="emit JSON")
    for p in (p_copy, p_pick):
        p.add_argument("--no-clipboard", action="store_true", help="print only, do not call pbcopy")
    p_res.set_defaults(no_clipboard=True)
    return parser


def main(argv: Sequence[str] | None = None, *, runner: Callable[..., Any] = subprocess.run) -> int:
    args = build_parser().parse_args(argv)
    args.session = getattr(args, "session", None)  # accepted before or after the subcommand
    session = current_session(args.session)
    try:
        rows = collect_panes(session, runner=runner)
        handler = {"copy": cmd_copy, "pick": cmd_pick, "resolve": cmd_resolve}[args.command]
        return handler(args, rows)
    except RefError as exc:
        print(f"herdr-ref: {exc.code}: {exc.message}", file=sys.stderr)
        for c in exc.candidates:
            print(f"  candidate {c.pane_id} {c.label}", file=sys.stderr)
        return 3 if exc.code in {"NOT_FOUND", "AMBIGUOUS", "TAB_REQUIRED"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
