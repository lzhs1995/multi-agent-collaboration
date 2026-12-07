#!/usr/bin/env python3
"""Offline tests for scripts/herdr_ref.py (fake Herdr CLI; no socket, no clipboard)."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import herdr_ref  # noqa: E402

PANES = [
    {"pane_id": "w1:p1", "tab_id": "w1:t1", "agent": "codex", "label": "[T1·LU|p1] SUP-CX1 · 主线"},
    {"pane_id": "w1:pB", "tab_id": "w1:t6", "agent": "codex", "label": "[T2·LU|pB] SUP-CX(S40) · MAC生产维护"},
    {"pane_id": "w1:pD", "tab_id": "w1:t6", "agent": "codex", "label": "[T2·LD|pD] SUP-CX(UPG) · Upgrade实验线"},
    {"pane_id": "w1:pC", "tab_id": "w1:t6", "agent": "claude", "label": "[T2·RU|pC] REV-CC(4297) · Upgrade顾问"},
    {"pane_id": "w1:pE", "tab_id": "w1:t6", "agent": None, "label": "[T2·RD|pE] ARC-AGY · 双仓收敛总规划"},
]
AGENTS = [
    {"pane_id": "w1:p1", "name": "t1-sup-cx1"},
    {"pane_id": "w1:pB", "name": "t2-sup-s40"},
    {"pane_id": "w1:pD", "name": "t2-sup-upg"},
    {"pane_id": "w1:pC", "name": "t2-rev-cc4297"},
]
TABS = [{"tab_id": "w1:t1", "label": "T1-复盘"}, {"tab_id": "w1:t6", "label": "T2-双仓与规划"}]


def fake_herdr(panes=PANES, agents=AGENTS, tabs=TABS, calls=None):
    def runner(argv, **kwargs):
        if calls is not None:
            calls.append(list(argv))
        sub = argv[argv.index("--session") + 2:] if "--session" in argv else argv[1:]
        payload = {
            ("pane", "list"): {"panes": panes},
            ("agent", "list"): {"agents": agents},
            ("tab", "list"): {"tabs": tabs},
        }.get(tuple(sub[:2]))
        if payload is None:
            return subprocess.CompletedProcess(argv, 2, stdout="", stderr="unexpected call")
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"result": payload}), stderr="")

    return runner


def run(argv, env=None, runner=None):
    out, err = io.StringIO(), io.StringIO()
    with patch.dict("os.environ", env or {}, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = herdr_ref.main(argv, runner=runner or fake_herdr())
    return rc, out.getvalue(), err.getvalue()


class HerdrRefTests(unittest.TestCase):
    def test_copy_uses_active_pane_from_keybinding_env(self) -> None:
        rc, out, _ = run(["--session", "c4-multiagent", "copy", "--no-clipboard"], {"HERDR_ACTIVE_PANE_ID": "w1:pC"})
        self.assertEqual(rc, 0)
        self.assertEqual(
            out.strip(),
            '@pC [session=c4-multiagent tab=w1:t6 pane=w1:pC pos=RU cli=claude agent=t2-rev-cc4297 '
            'label="[T2·RU|pC] REV-CC(4297) · Upgrade顾问"]',
        )

    def test_copy_without_pane_is_a_usage_error(self) -> None:
        rc, _, err = run(["--session", "s", "copy", "--no-clipboard"], {})
        self.assertEqual(rc, 2)
        self.assertIn("PANE_REQUIRED", err)

    def test_pick_non_interactive_builds_targets_block_for_current_tab(self) -> None:
        rc, out, _ = run(
            ["--session", "c4-multiagent", "pick", "--non-interactive", "--select", "1,2,3", "--no-clipboard"],
            {"HERDR_ACTIVE_TAB_ID": "w1:t6"},
        )
        self.assertEqual(rc, 0)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], "@herdr-targets[session=c4-multiagent]{")
        self.assertEqual(lines[-1], "}")
        self.assertEqual([ln.split("|")[0].strip() for ln in lines[1:-1]], ["w1:pB", "w1:pD", "w1:pC"])
        self.assertIn("t2-rev-cc4297", lines[3])

    def test_pick_selection_out_of_range_fails(self) -> None:
        rc, _, err = run(["--session", "s", "pick", "--tab", "w1:t6", "--non-interactive", "--select", "9",
                          "--no-clipboard"])
        self.assertEqual(rc, 2)
        self.assertIn("BAD_SELECTION", err)

    def test_resolve_positions_are_scoped_to_the_tab(self) -> None:
        rc, out, _ = run(["--session", "c4-multiagent", "resolve", "--tab", "w1:t6", "@LU", "@LD", "@RU", "--json"])
        self.assertEqual(rc, 0)
        doc = json.loads(out)
        self.assertEqual([t["pane_id"] for t in doc["targets"]], ["w1:pB", "w1:pD", "w1:pC"])
        rc_t1, out_t1, _ = run(["--session", "s", "resolve", "--tab", "w1:t1", "@LU", "--json"])
        self.assertEqual(json.loads(out_t1)["targets"][0]["pane_id"], "w1:p1")

    def test_session_option_is_accepted_after_the_subcommand(self) -> None:
        calls: list[list[str]] = []
        rc, out, _ = run(["resolve", "--session", "c4-multiagent", "--tab", "w1:t6", "@RU", "--json"],
                         runner=fake_herdr(calls=calls))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["targets"][0]["pane_id"], "w1:pC")
        self.assertTrue(all(c[1:3] == ["--session", "c4-multiagent"] for c in calls))

    def test_resolve_position_without_tab_refuses_to_guess(self) -> None:
        rc, out, _ = run(["--session", "s", "resolve", "@LU", "--json"], {})
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(out)["errors"][0]["code"], "TAB_REQUIRED")

    def test_resolve_codes_groups_agent_names_and_pasted_text(self) -> None:
        rc, out, _ = run(["--session", "s", "resolve", "--tab", "w1:t6", "@pE", "@t2-codex", "t1-sup-cx1",
                          "@pC 主修，@pB @pD 辅助", "--json"])
        self.assertEqual(rc, 0)
        targets = json.loads(out)["targets"]
        self.assertEqual([t["pane_id"] for t in targets], ["w1:pE", "w1:pB", "w1:pD", "w1:p1", "w1:pC"])
        self.assertEqual(targets[0]["cli"], "agy")

    def test_resolve_pasted_line_and_block(self) -> None:
        line = '@pC [session=c4-multiagent tab=w1:t6 pane=w1:pC pos=RU cli=claude agent=t2-rev-cc4297 label="x"]'
        block = "@herdr-targets[session=c4-multiagent]{\n  w1:pB | pos=LU | codex | t2-sup-s40 | x\n  w1:pD | y\n}"
        rc, out, _ = run(["--session", "s", "resolve", line, block, "--json"])
        self.assertEqual(rc, 0)
        # Targets keep the order in which they were pasted.
        self.assertEqual([t["pane_id"] for t in json.loads(out)["targets"]], ["w1:pC", "w1:pB", "w1:pD"])

    def test_ambiguous_short_code_lists_candidates_and_fails(self) -> None:
        panes = PANES + [{"pane_id": "w2:pB", "tab_id": "w2:t1", "agent": "codex", "label": "[T9·LU|pB] OTHER-CX"}]
        rc, out, err = run(["--session", "s", "resolve", "@pB"], runner=fake_herdr(panes=panes))
        self.assertEqual(rc, 3)
        self.assertEqual(out, "")
        self.assertIn("AMBIGUOUS", err)
        self.assertIn("candidate w1:pB", err)
        self.assertIn("candidate w2:pB", err)

    def test_session_from_inherited_socket_and_herdr_calls_are_read_only(self) -> None:
        calls: list[list[str]] = []
        sock = "/Users/x/.config/herdr/sessions/c4-multiagent/herdr.sock"
        rc, out, _ = run(["resolve", "w1:pB"], {"HERDR_SOCKET_PATH": sock}, runner=fake_herdr(calls=calls))
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("w1:pB\t"))
        self.assertEqual({tuple(c[3:5]) for c in calls}, {("pane", "list"), ("agent", "list"), ("tab", "list")})
        self.assertTrue(all(c[1:3] == ["--session", "c4-multiagent"] for c in calls))

    def test_herdr_failure_is_reported_not_guessed(self) -> None:
        def broken(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="no server")

        rc, _, err = run(["--session", "s", "resolve", "@pB"], runner=broken)
        self.assertEqual(rc, 2)
        self.assertIn("HERDR_UNAVAILABLE", err)

    def test_clipboard_receives_the_printed_text(self) -> None:
        captured: list[str] = []

        def fake_clip(text, **kwargs):
            captured.append(text)
            return True

        with patch.object(herdr_ref, "to_clipboard", side_effect=fake_clip):
            rc, out, _ = run(["--session", "s", "copy", "--pane", "w1:pB"])
        self.assertEqual(rc, 0)
        self.assertEqual(captured, [out])


if __name__ == "__main__":
    unittest.main()
