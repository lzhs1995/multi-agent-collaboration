#!/usr/bin/env python3
"""Fast PreToolUse write-boundary and contract-readonly hard guard for mac-orch slices."""
from __future__ import annotations

import os
import sys

# Ultra-fast exit for non-orchestrated ordinary sessions (<10 ms total wall time)
if __name__ == "__main__" and not os.environ.get("MAC_ORCH_SLICE_SPEC", "").strip():
    raise SystemExit(0)

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import re
import shlex
from typing import Any


SLICE_SPEC_ENV = "MAC_ORCH_SLICE_SPEC"
SLICE_SPEC_FILENAME = ".orch-slice.json"

STRUCTURED_WRITE_TOOLS = frozenset(
    {
        "Write",
        "Edit",
        "MultiEdit",
        "NotebookEdit",
        "write_file",
        "edit_file",
        "create_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)

SHELL_TOOLS = frozenset(
    {
        "Bash",
        "exec_command",
        "shell_command",
        "shell",
        "run_command",
    }
)

SAFE_DEVICE_TARGETS = frozenset(
    {
        "/dev/null",
        "/dev/stdout",
        "/dev/stderr",
        "/dev/tty",
    }
)

_GLOB_CHARS = frozenset("*?[")
_PATCH_HEADER_RE = re.compile(
    r"^\*\*\*\s+(?:Update File|Add File|Delete File|Move to):\s+(.+?)\s*$"
)
_UNIFIED_DIFF_ADD_RE = re.compile(r"^\+\+\+\s+b/(.+?)\s*$")
_HEREDOC_START_RE = re.compile(r"<<(-?)\s*(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z0-9_.-]+))")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_GLOB_CACHE: dict[str, re.Pattern[str]] = {}


def _compile_glob_regex(pattern: str) -> re.Pattern[str]:
    cached = _GLOB_CACHE.get(pattern)
    if cached is not None:
        return cached

    norm = pattern.strip()
    if norm in {".", "./"}:
        compiled = re.compile(r"^.*$")
        _GLOB_CACHE[pattern] = compiled
        return compiled

    leading_slash = norm.startswith("/")
    norm = norm.strip("/")
    if not norm:
        compiled = re.compile(r"^/.*$" if leading_slash else r"^.*$")
        _GLOB_CACHE[pattern] = compiled
        return compiled

    parts = [p for p in norm.split("/") if p and p != "."]
    regex_parts: list[str] = ["^/" if leading_slash else "^"]

    idx = 0
    total = len(parts)
    while idx < total:
        seg = parts[idx]
        is_last = idx == total - 1
        if seg == "**":
            if is_last:
                if idx > 0:
                    regex_parts.append(r"(?:/.*)?")
                else:
                    regex_parts.append(r".*")
            else:
                if idx > 0:
                    regex_parts.append(r"(?:/(?:.+/)?)")
                else:
                    regex_parts.append(r"(?:.+/)?")
        else:
            if idx > 0 and parts[idx - 1] != "**":
                regex_parts.append("/")
            seg_re = _segment_glob_to_regex(seg)
            regex_parts.append(seg_re)
        idx += 1

    regex_parts.append("$")
    compiled = re.compile("".join(regex_parts))
    _GLOB_CACHE[pattern] = compiled
    return compiled


def _segment_glob_to_regex(segment: str) -> str:
    out: list[str] = []
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "[":
            j = segment.find("]", i + 1)
            if j == -1:
                out.append(re.escape(ch))
            else:
                inner = segment[i + 1 : j]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append(f"[{inner}]")
                i = j
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)


def _has_glob(spec_str: str) -> bool:
    return any(ch in _GLOB_CHARS for ch in spec_str)


def _lexical_abspath(base: Path, raw: str) -> Path:
    expanded = os.path.expanduser(raw)
    joined = expanded if os.path.isabs(expanded) else os.path.join(str(base), expanded)
    return Path(os.path.normpath(joined))


def _resolve_candidate(base: Path, raw: str) -> tuple[Path, Path]:
    lexical = _lexical_abspath(base, raw)
    resolved = Path(expanded := os.path.expanduser(raw))
    if not resolved.is_absolute():
        resolved = base / resolved
    return lexical, resolved.resolve()


def _matches_rule(
    candidate_lexical: Path,
    candidate_resolved: Path,
    worktree_root: Path,
    rule: str,
) -> bool:
    rule_clean = rule.strip()
    if not rule_clean:
        return False
    if rule_clean in {".", "./", "*", "**"}:
        return (
            candidate_resolved == worktree_root
            or candidate_resolved.is_relative_to(worktree_root)
            or candidate_lexical == worktree_root
            or candidate_lexical.is_relative_to(worktree_root)
        )

    is_abs_rule = os.path.isabs(os.path.expanduser(rule_clean))
    if not _has_glob(rule_clean):
        rule_lex, rule_res = _resolve_candidate(worktree_root, rule_clean.rstrip("/"))
        for cand in (candidate_resolved, candidate_lexical):
            for target in (rule_res, rule_lex):
                if cand == target or cand.is_relative_to(target):
                    return True
        return False

    if is_abs_rule:
        abs_pat = os.path.normpath(os.path.expanduser(rule_clean)).replace(os.sep, "/")
        if rule_clean.endswith("/**") and not abs_pat.endswith("/**"):
            abs_pat += "/**"
        regex = _compile_glob_regex(abs_pat)
        return bool(
            regex.match(candidate_resolved.as_posix())
            or regex.match(candidate_lexical.as_posix())
        )

    rel_regex = _compile_glob_regex(rule_clean.replace(os.sep, "/"))
    for cand in (candidate_resolved, candidate_lexical):
        try:
            rel_posix = cand.relative_to(worktree_root).as_posix()
        except ValueError:
            continue
        if rel_regex.match(rel_posix):
            return True
    return False


def _covers_whole_worktree(writable_paths: Sequence[str], worktree_root: Path) -> bool:
    for entry in writable_paths:
        cleaned = entry.strip().rstrip("/")
        if cleaned in {"", ".", "*", "**"}:
            return True
        if not _has_glob(cleaned):
            _, res = _resolve_candidate(worktree_root, cleaned)
            if res == worktree_root:
                return True
    return False


def _extract_structured_paths(tool_input: Any) -> list[str]:
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            return []
    if not isinstance(tool_input, Mapping):
        return []

    found: list[str] = []
    for key in ("file_path", "Path", "path", "notebook_path", "target_file", "TargetFile"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            found.append(val.strip())

    for list_key in ("edits", "Edits", "files", "changes"):
        items = tool_input.get(list_key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, Mapping):
                    for key in ("file_path", "Path", "path", "target_file"):
                        val = item.get(key)
                        if isinstance(val, str) and val.strip():
                            found.append(val.strip())
    return found


def extract_patch_paths(patch_text: str) -> list[str]:
    paths: list[str] = []
    for raw_line in patch_text.splitlines():
        m = _PATCH_HEADER_RE.match(raw_line)
        if m:
            target = m.group(1).strip()
            if target and target != "/dev/null":
                paths.append(target)
            continue
        m_diff = _UNIFIED_DIFF_ADD_RE.match(raw_line)
        if m_diff:
            target = m_diff.group(1).strip()
            if target and target != "/dev/null":
                paths.append(target)
    return paths


def _extract_shell_commands(tool_name: str, tool_input: Any) -> list[str]:
    if isinstance(tool_input, str):
        stripped = tool_input.strip()
        if stripped.startswith("{"):
            try:
                tool_input = json.loads(stripped)
            except ValueError:
                return [tool_input]
        else:
            return [tool_input]

    if not isinstance(tool_input, Mapping):
        return []

    if tool_name == "functions.exec":
        code = tool_input.get("code") or tool_input.get("source") or ""
        if not isinstance(code, str):
            return []
        # Extract literal cmd strings inside exec_command({cmd: "..."})
        return [
            m.group(2)
            for m in re.finditer(r"""\bcmd\s*:\s*(['"])(.*?)\1""", code, flags=re.DOTALL)
        ]

    raw_cmd = (
        tool_input.get("command")
        if "command" in tool_input
        else tool_input.get("cmd", tool_input.get("CommandLine", ""))
    )
    if isinstance(raw_cmd, list) and all(isinstance(x, str) for x in raw_cmd):
        if (
            len(raw_cmd) >= 3
            and os.path.basename(raw_cmd[0]) in {"bash", "zsh", "sh", "dash"}
            and raw_cmd[1] in {"-c", "-lc"}
        ):
            return [raw_cmd[2]]
        return [shlex.join(raw_cmd)]
    if isinstance(raw_cmd, str) and raw_cmd.strip():
        return [raw_cmd]
    return []


def _strip_heredocs_and_extract_patches(command: str) -> tuple[str, list[str]]:
    """Strip heredoc body lines so body '>' isn't mistaken for redirection; extract apply_patch paths."""
    lines = command.splitlines()
    kept_lines: list[str] = []
    patch_paths: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        kept_lines.append(line)
        heredocs = list(_HEREDOC_START_RE.finditer(line))
        is_patch_cmd = "apply_patch" in line
        idx += 1
        for match in heredocs:
            strip_tabs = match.group(1) == "-"
            delim = match.group(2) or match.group(3) or match.group(4) or ""
            body_buf: list[str] = []
            while idx < total:
                body_line = lines[idx]
                idx += 1
                probe = body_line.lstrip("\t") if strip_tabs else body_line
                if probe.strip() == delim:
                    break
                body_buf.append(body_line)
            if is_patch_cmd and body_buf:
                patch_paths.extend(extract_patch_paths("\n".join(body_buf)))

    return "\n".join(kept_lines), patch_paths


def _split_shell_segments(script: str) -> list[str]:
    """Split shell script on unquoted ;, &&, ||, |, &, and newlines while preserving redirection tokens."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(script)

    while i < n:
        ch = script[i]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            i += 1
            continue
        if quote == '"':
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(script[i + 1])
                i += 2
                continue
            if ch == '"':
                quote = None
            i += 1
            continue

        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(script[i + 1])
            i += 2
            continue
        if ch == "#":
            # Shell comment when at start or preceded by whitespace/operator
            if not buf or buf[-1].isspace():
                while i < n and script[i] != "\n":
                    i += 1
                continue

        if ch in {";", "\n"}:
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()
            i += 1
            continue

        if ch == "|":
            if i + 1 < n and script[i + 1] == "|":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
                continue
            # Check >| clobber redirection
            if buf and buf[-1] == ">":
                buf.append(ch)
                i += 1
                continue
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()
            i += 1
            continue

        if ch == "&":
            if i + 1 < n and script[i + 1] == "&":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
                continue
            # Preserve &> / &>> and 2>&1 / >&2 redirections
            prev = buf[-1] if buf else ""
            nxt = script[i + 1] if i + 1 < n else ""
            if prev == ">" or nxt == ">":
                buf.append(ch)
                i += 1
                continue
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()
            i += 1
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize_segment_with_redirections(segment: str) -> tuple[list[str], list[str]]:
    """Quote-aware single-pass shell tokenizer returning (argv_without_redirs, redirect_targets)."""
    tokens: list[tuple[bool, str]] = []  # (is_redir_op, value)
    buf: list[str] = []
    quote: str | None = None
    has_quoted_chars = False
    i = 0
    n = len(segment)

    def _flush_word() -> None:
        nonlocal has_quoted_chars
        if buf or has_quoted_chars:
            tokens.append((False, "".join(buf)))
            buf.clear()
            has_quoted_chars = False

    while i < n:
        ch = segment[i]
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                buf.append(ch)
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n and segment[i + 1] in {'"', "\\", "$", "`"}:
                buf.append(segment[i + 1])
                i += 2
                continue
            if ch == '"':
                quote = None
            else:
                buf.append(ch)
            i += 1
            continue

        if ch in {"'", '"'}:
            quote = ch
            has_quoted_chars = True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(segment[i + 1])
            i += 2
            continue
        if ch.isspace():
            _flush_word()
            i += 1
            continue

        # Detect optional fd digits immediately preceding > (only when buffer is all digits & unquoted)
        if ch == ">" or (ch == "&" and i + 1 < n and segment[i + 1] == ">"):
            fd_prefix = ""
            if ch == ">" and buf and not has_quoted_chars and "".join(buf).isdigit():
                fd_prefix = "".join(buf)
                buf.clear()
            else:
                _flush_word()

            if ch == "&":
                if i + 2 < n and segment[i + 2] == ">":
                    op = "&>>"
                    i += 3
                else:
                    op = "&>"
                    i += 2
            else:
                if i + 1 < n and segment[i + 1] == ">":
                    op = f"{fd_prefix}>>"
                    i += 2
                elif i + 1 < n and segment[i + 1] == "|":
                    op = f"{fd_prefix}>|"
                    i += 2
                elif i + 1 < n and segment[i + 1] == "&":
                    # fd duplication such as 2>&1, >&2, >&-
                    j = i + 2
                    while j < n and (segment[j].isdigit() or segment[j] == "-"):
                        j += 1
                    op = f"{fd_prefix}>&{segment[i + 2 : j]}"
                    i = j
                else:
                    op = f"{fd_prefix}>"
                    i += 1
            tokens.append((True, op))
            continue

        buf.append(ch)
        i += 1

    _flush_word()

    argv: list[str] = []
    redirs: list[str] = []
    idx = 0
    total = len(tokens)
    while idx < total:
        is_op, val = tokens[idx]
        if is_op:
            if " >&" in f" {val}" or re.fullmatch(r"[0-9]*>&[0-9-]*", val):
                idx += 1
                continue
            if idx + 1 < total and not tokens[idx + 1][0]:
                target = tokens[idx + 1][1]
                idx += 2
                if target and not target.startswith("&") and target not in SAFE_DEVICE_TARGETS:
                    redirs.append(target)
                continue
            idx += 1
            continue
        argv.append(val)
        idx += 1

    return argv, redirs


def _non_option_operands(args: Sequence[str], *, options_with_value: frozenset[str] = frozenset()) -> list[str]:
    operands: list[str] = []
    after_dd = False
    idx = 0
    n = len(args)
    while idx < n:
        tok = args[idx]
        if after_dd:
            operands.append(tok)
            idx += 1
            continue
        if tok == "--":
            after_dd = True
            idx += 1
            continue
        if tok in options_with_value:
            idx += 2
            continue
        opt_name, eq, _ = tok.partition("=")
        if eq and opt_name in options_with_value:
            idx += 1
            continue
        if tok.startswith("-") and tok != "-":
            idx += 1
            continue
        operands.append(tok)
        idx += 1
    return operands


def _target_dir_option(args: Sequence[str]) -> str | None:
    for idx, tok in enumerate(args):
        if tok == "--":
            break
        if tok in {"-t", "--target-directory"} and idx + 1 < len(args):
            return args[idx + 1]
        if tok.startswith("--target-directory="):
            return tok.partition("=")[2]
        if tok.startswith("-t") and len(tok) > 2:
            return tok[2:]
    return None


def _analyze_git_command(
    git_args: Sequence[str],
    effective_cwd: Path,
    worktree_root: Path,
    base_ref: str,
    whole_wt_writable: bool,
    has_readonly: bool,
) -> tuple[str | None, list[tuple[Path, str]]]:
    """Return (forbidden_git_reason, [(cwd, target_write_path), ...])."""
    git_cwd = effective_cwd
    idx = 0
    n = len(git_args)
    while idx < n:
        tok = git_args[idx]
        if tok == "-C" and idx + 1 < n:
            _, git_cwd = _resolve_candidate(git_cwd, git_args[idx + 1])
            idx += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            _, git_cwd = _resolve_candidate(git_cwd, tok[2:])
            idx += 1
            continue
        if tok in {"-c", "--git-dir", "--work-tree", "--namespace"} and idx + 1 < n:
            if tok == "--work-tree":
                _, git_cwd = _resolve_candidate(git_cwd, git_args[idx + 1])
            idx += 2
            continue
        if tok.startswith("--work-tree="):
            _, git_cwd = _resolve_candidate(git_cwd, tok.partition("=")[2])
            idx += 1
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        break

    if idx >= n:
        return None, []

    subcmd = git_args[idx]
    rest = list(git_args[idx + 1 :])
    base_clean = base_ref.strip()
    base_aliases = (
        {base_clean, f"refs/heads/{base_clean}", f"origin/{base_clean}"}
        if base_clean
        else set()
    )

    if subcmd == "push":
        return "DIRECT_MAIN_MERGE_FORBIDDEN: submit via mac-orch merge queue", []

    if subcmd == "merge":
        outside_slice = git_cwd != worktree_root and not git_cwd.is_relative_to(worktree_root)
        mentions_base = bool(base_aliases and any(arg in base_aliases for arg in rest))
        if outside_slice or mentions_base or not base_clean:
            return "DIRECT_MAIN_MERGE_FORBIDDEN: submit via mac-orch merge queue", []
        # Even inside a slice worktree, direct merges bypass mac-orch rebase/gate serial queue
        return "DIRECT_MAIN_MERGE_FORBIDDEN: submit via mac-orch merge queue", []

    if subcmd == "switch":
        for i, arg in enumerate(rest):
            if arg == "--":
                break
            if arg in {"-c", "--create"} and i + 1 < len(rest):
                return None, []
            if arg in {"-C", "--force-create"} and i + 1 < len(rest):
                if base_clean and rest[i + 1] in {base_clean, f"refs/heads/{base_clean}"}:
                    return "DIRECT_MAIN_MERGE_FORBIDDEN: submit via mac-orch merge queue", []
                return None, []
        operands = _non_option_operands(rest, options_with_value=frozenset({"-c", "-C", "--create", "--force-create"}))
        if base_clean and operands and operands[0] in {base_clean, f"refs/heads/{base_clean}"}:
            return "DIRECT_MAIN_MERGE_FORBIDDEN: submit via mac-orch merge queue", []
        return None, []

    if subcmd == "checkout":
        if "--" in rest:
            dd_pos = rest.index("--")
            file_targets = rest[dd_pos + 1 :]
            return None, [(git_cwd, p) for p in file_targets if p]
        for i, arg in enumerate(rest):
            if arg == "-b" and i + 1 < len(rest):
                return None, []
            if arg == "-B" and i + 1 < len(rest):
                if base_clean and rest[i + 1] in {base_clean, f"refs/heads/{base_clean}"}:
                    return "DIRECT_MAIN_MERGE_FORBIDDEN: submit via mac-orch merge queue", []
                return None, []
        operands = _non_option_operands(rest, options_with_value=frozenset({"-b", "-B", "--orphan"}))
        if base_clean and operands and operands[0] in {base_clean, f"refs/heads/{base_clean}"}:
            return "DIRECT_MAIN_MERGE_FORBIDDEN: submit via mac-orch merge queue", []
        return None, []

    if subcmd == "branch":
        force_flags = {"-f", "--force", "-M", "-D"}
        if base_clean and any(f in rest for f in force_flags):
            operands = _non_option_operands(rest)
            if any(op in {base_clean, f"refs/heads/{base_clean}"} for op in operands):
                return "DIRECT_MAIN_MERGE_FORBIDDEN: submit via mac-orch merge queue", []
        return None, []

    if subcmd == "update-ref":
        if base_clean and any(arg in {base_clean, f"refs/heads/{base_clean}"} for arg in rest):
            return "DIRECT_MAIN_MERGE_FORBIDDEN: submit via mac-orch merge queue", []
        return None, []

    if subcmd == "restore":
        if "--" in rest:
            dd_pos = rest.index("--")
            return None, [(git_cwd, p) for p in rest[dd_pos + 1 :] if p]
        operands = _non_option_operands(rest, options_with_value=frozenset({"-s", "--source"}))
        return None, [(git_cwd, p) for p in operands if p]

    if subcmd == "reset":
        outside_slice = git_cwd != worktree_root and not git_cwd.is_relative_to(worktree_root)
        if outside_slice:
            return (
                f"WRITE_OUTSIDE_OWNERSHIP_BOUNDARY: git reset in {git_cwd} is outside slice worktree {worktree_root}",
                [],
            )
        if "--hard" in rest and (has_readonly or not whole_wt_writable):
            return (
                "WRITE_OUTSIDE_OWNERSHIP_BOUNDARY: git reset --hard affects paths outside slice writable_paths or readonly_contracts",
                [],
            )
        if "--" in rest:
            dd_pos = rest.index("--")
            return None, [(git_cwd, p) for p in rest[dd_pos + 1 :] if p]
        operands = _non_option_operands(rest)
        path_candidates: list[tuple[Path, str]] = []
        for op in operands:
            if op == "HEAD" or op.startswith("HEAD~") or op.startswith("HEAD^"):
                continue
            _, cand_res = _resolve_candidate(git_cwd, op)
            if "/" in op or "." in op or cand_res.exists():
                path_candidates.append((git_cwd, op))
        return None, path_candidates

    if subcmd == "clean" and any(a.startswith("-") and "f" in a for a in rest if not a.startswith("--")):
        operands = _non_option_operands(rest, options_with_value=frozenset({"-e", "--exclude"}))
        if operands:
            return None, [(git_cwd, p) for p in operands]
        if has_readonly or not whole_wt_writable:
            return (
                "WRITE_OUTSIDE_OWNERSHIP_BOUNDARY: git clean -f without path scope affects paths outside slice writable_paths",
                [],
            )

    return None, []


def _analyze_shell_command(
    command: str,
    initial_cwd: Path,
    worktree_root: Path,
    base_ref: str,
    whole_wt_writable: bool,
    has_readonly: bool,
) -> tuple[str | None, list[tuple[Path, str]]]:
    """Inspect a shell command string and return (immediate_deny_reason, [(cwd, target_path), ...])."""
    stripped_script, heredoc_patch_paths = _strip_heredocs_and_extract_patches(command)
    write_targets: list[tuple[Path, str]] = [(initial_cwd, p) for p in heredoc_patch_paths]

    if "apply_patch" in command and not heredoc_patch_paths:
        write_targets.extend((initial_cwd, p) for p in extract_patch_paths(command))

    effective_cwd = initial_cwd
    for segment in _split_shell_segments(stripped_script):
        argv, redirs = _tokenize_segment_with_redirections(segment)
        for redir_target in redirs:
            write_targets.append((effective_cwd, redir_target))

        while argv and (
            _ENV_ASSIGN_RE.match(argv[0])
            or argv[0] in {"command", "env", "nohup", "time", "nice", "then", "do", "if", "elif", "while"}
        ):
            argv.pop(0)
        if not argv:
            continue

        prog = os.path.basename(argv[0]).lstrip("(")
        args = argv[1:]

        if prog in {"bash", "zsh", "sh", "dash"} and len(args) >= 2 and args[0] in {"-c", "-lc"}:
            deny_reason, nested_targets = _analyze_shell_command(
                args[1],
                effective_cwd,
                worktree_root,
                base_ref,
                whole_wt_writable,
                has_readonly,
            )
            if deny_reason:
                return deny_reason, []
            write_targets.extend(nested_targets)
            continue

        if prog == "cd":
            operands = _non_option_operands(args)
            target_dir = operands[0] if operands else str(Path.home())
            if target_dir != "-":
                _, effective_cwd = _resolve_candidate(effective_cwd, target_dir)
            continue

        if prog == "git":
            deny_reason, git_targets = _analyze_git_command(
                args,
                effective_cwd,
                worktree_root,
                base_ref,
                whole_wt_writable,
                has_readonly,
            )
            if deny_reason:
                return deny_reason, []
            write_targets.extend(git_targets)
            continue

        if prog in {"rm", "rmdir", "mkdir", "touch", "truncate"}:
            opts_val = frozenset({"-m", "--mode", "-s", "--size", "-r", "--reference"}) if prog in {"mkdir", "truncate"} else frozenset()
            for op in _non_option_operands(args, options_with_value=opts_val):
                write_targets.append((effective_cwd, op))
            continue

        if prog == "tee":
            for op in _non_option_operands(args):
                if op != "-" and op not in SAFE_DEVICE_TARGETS:
                    write_targets.append((effective_cwd, op))
            continue

        if prog == "mv":
            tdir = _target_dir_option(args)
            operands = _non_option_operands(args, options_with_value=frozenset({"-t", "--target-directory", "-S", "--suffix"}))
            if tdir:
                write_targets.append((effective_cwd, tdir))
            for op in operands:
                write_targets.append((effective_cwd, op))
            continue

        if prog in {"cp", "install", "ln"}:
            tdir = _target_dir_option(args)
            operands = _non_option_operands(args, options_with_value=frozenset({"-t", "--target-directory", "-S", "--suffix", "-m", "-o", "-g"}))
            if tdir:
                write_targets.append((effective_cwd, tdir))
            elif len(operands) >= 2:
                write_targets.append((effective_cwd, operands[-1]))
            elif prog == "ln" and len(operands) == 1:
                write_targets.append((effective_cwd, os.path.basename(operands[0])))
            continue

        if prog in {"sed", "gsed", "perl"}:
            in_place = False
            script_consumed = False
            candidates: list[str] = []
            idx = 0
            while idx < len(args):
                tok = args[idx]
                if tok == "--":
                    candidates.extend(args[idx + 1 :])
                    break
                if tok == "-i" or tok.startswith("-i") or tok == "--in-place" or tok.startswith("--in-place="):
                    in_place = True
                    # In BSD/macOS sed, `-i ''` takes a separate backup extension token if tok == "-i"
                    if prog == "sed" and tok == "-i" and idx + 1 < len(args) and args[idx + 1] in {"", ".bak", ".orig"}:
                        idx += 2
                        continue
                    idx += 1
                    continue
                if tok in {"-e", "-f"} and idx + 1 < len(args):
                    script_consumed = True
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                if not script_consumed:
                    script_consumed = True
                else:
                    candidates.append(tok)
                idx += 1
            if in_place:
                for cand in candidates:
                    write_targets.append((effective_cwd, cand))
            continue

        if prog == "dd":
            for tok in args:
                if tok.startswith("of="):
                    of_path = tok[3:]
                    if of_path and of_path not in SAFE_DEVICE_TARGETS:
                        write_targets.append((effective_cwd, of_path))

    return None, write_targets


def evaluate(
    payload: Mapping[str, Any],
    *,
    spec_path: str | os.PathLike[str] | None = None,
) -> tuple[str, str]:
    """Evaluate a PreToolUse payload against the active .orch-slice.json spec."""
    raw_spec_path = str(spec_path if spec_path is not None else os.environ.get(SLICE_SPEC_ENV, "")).strip()
    if not raw_spec_path:
        return "allow", ""

    # Inside a slice (spec env set) an unreadable spec fails closed: the boundary cannot be checked.
    spec_file = Path(raw_spec_path).expanduser()
    if not spec_file.is_file():
        return "deny", f"SLICE_SPEC_UNREADABLE: {spec_file} is missing"

    try:
        spec = json.loads(spec_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return "deny", f"SLICE_SPEC_UNREADABLE: {spec_file}: {exc}"
    if not isinstance(spec, dict) or "worktree_path" not in spec:
        return "deny", f"SLICE_SPEC_UNREADABLE: {spec_file} has no worktree_path"

    event_name = payload.get("hook_event_name") or payload.get("hookEventName") or "PreToolUse"
    if event_name != "PreToolUse":
        return "allow", ""

    tool_name = str(payload.get("tool_name") or "")
    if not tool_name:
        return "allow", ""
    short_tool = tool_name.split(".")[-1].split(":")[-1]
    tool_input = payload.get("tool_input")

    worktree_root = Path(str(spec["worktree_path"])).expanduser().resolve()
    spec_file_resolved = spec_file.resolve()
    payload_cwd = payload.get("cwd")
    base_cwd = (
        Path(str(payload_cwd)).expanduser().resolve()
        if isinstance(payload_cwd, str) and payload_cwd.strip()
        else worktree_root
    )

    slice_id = str(spec.get("slice_id") or "unknown")
    base_ref = str(spec.get("base_ref") or "")
    writable_paths = [str(p) for p in spec.get("writable_paths", [])]
    readonly_contracts = [str(p) for p in spec.get("readonly_contracts", [])]
    shared_links = spec.get("shared_readonly_links") or {}
    if isinstance(shared_links, Mapping):
        for rel_k, abs_v in shared_links.items():
            if str(rel_k) not in readonly_contracts:
                readonly_contracts.append(str(rel_k))
            if str(abs_v) not in readonly_contracts:
                readonly_contracts.append(str(abs_v))

    whole_wt_writable = _covers_whole_worktree(writable_paths, worktree_root)
    has_readonly = bool(readonly_contracts)

    candidate_pairs: list[tuple[Path, str]] = []

    if short_tool in STRUCTURED_WRITE_TOOLS:
        for p in _extract_structured_paths(tool_input):
            candidate_pairs.append((base_cwd, p))
    elif short_tool == "apply_patch":
        patch_text = ""
        if isinstance(tool_input, str):
            patch_text = tool_input
        elif isinstance(tool_input, Mapping):
            for k in ("patch", "input", "diff", "cmd", "command", "content"):
                val = tool_input.get(k)
                if isinstance(val, str) and val.strip():
                    patch_text = val
                    break
        for p in extract_patch_paths(patch_text):
            candidate_pairs.append((base_cwd, p))
    elif short_tool in SHELL_TOOLS or tool_name == "functions.exec":
        for cmd in _extract_shell_commands(tool_name, tool_input):
            git_deny, shell_targets = _analyze_shell_command(
                cmd,
                base_cwd,
                worktree_root,
                base_ref,
                whole_wt_writable,
                has_readonly,
            )
            if git_deny:
                return "deny", git_deny
            candidate_pairs.extend(shell_targets)
    else:
        return "allow", ""

    for ref_cwd, raw_target in candidate_pairs:
        if not raw_target or raw_target in SAFE_DEVICE_TARGETS:
            continue
        cand_lex, cand_res = _resolve_candidate(ref_cwd, raw_target)

        # Protect .orch-slice.json from self-modification by the slice worker
        if cand_res == spec_file_resolved or (
            cand_res.name == SLICE_SPEC_FILENAME and cand_res.parent == worktree_root
        ):
            return (
                "deny",
                f"CONTRACT_READONLY_VIOLATION: slice metadata {SLICE_SPEC_FILENAME} is immutable (slice={slice_id})",
            )

        for ro_rule in readonly_contracts:
            if _matches_rule(cand_lex, cand_res, worktree_root, ro_rule):
                return (
                    "deny",
                    f"CONTRACT_READONLY_VIOLATION: target '{raw_target}' matches readonly contract '{ro_rule}' (slice={slice_id})",
                )

        if not any(
            _matches_rule(cand_lex, cand_res, worktree_root, wr_rule)
            for wr_rule in writable_paths
        ):
            return (
                "deny",
                f"WRITE_OUTSIDE_OWNERSHIP_BOUNDARY: target '{raw_target}' ({cand_res}) is outside slice '{slice_id}' writable_paths {writable_paths}",
            )

    return "allow", ""


def main(argv: Sequence[str] | None = None) -> int:
    _ = argv
    spec_env = os.environ.get(SLICE_SPEC_ENV, "").strip()
    if not spec_env:
        return 0

    try:
        payload = json.load(sys.stdin)
    except (ValueError, RecursionError, OSError) as exc:
        print(f"WRITE_BOUNDARY_GUARD_FAIL_CLOSED: unreadable hook payload: {exc}", file=sys.stderr)
        return 2
    if not isinstance(payload, Mapping):
        print("WRITE_BOUNDARY_GUARD_FAIL_CLOSED: hook payload is not an object", file=sys.stderr)
        return 2

    try:
        action, reason = evaluate(payload, spec_path=spec_env)
    except Exception as exc:  # an internal error must not turn into a silent allow
        print(f"WRITE_BOUNDARY_GUARD_FAIL_CLOSED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if action == "deny":
        if payload.get("tool_name") == "Bash":
            print(
                json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": reason,
                        }
                    }
                )
            )
            return 0
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
