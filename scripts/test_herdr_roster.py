import json
import argparse
import contextlib
import io
from pathlib import Path
import socket as pysocket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from herdr_roster import (
    RosterError,
    apply_roster_manifest,
    audit_snapshot,
    collect_session_snapshot,
    compose_check_exit_code,
    derive_spatial_codes,
    detect_herdr_caller_env,
    format_pane_label,
    infer_process_kind,
    inspect_pane_compose_draft,
    main,
    quick_set_manifest,
    sanitize_agent_code,
)


class FakeRunner:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        key = tuple(argv[3:])
        if key in self.responses:
            payload = self.responses[key]
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")
        if argv[3:5] in (["workspace", "rename"], ["tab", "rename"], ["pane", "rename"], ["agent", "rename"]):
            return subprocess.CompletedProcess(argv, 0, '{"ok":true}', "")
        raise AssertionError(f"Unexpected command: {argv}")


def sample_responses():
    return {
        ("status", "--json"): {
            "client": {"version": "0.9.5", "session": "c4-multiagent", "protocol": 22},
            "server": {
                "running": True,
                "status": "running",
                "compatible": True,
                "endpoint_compatible": True,
                "session": "c4-multiagent",
                "socket": "/mock/herdr/sessions/c4-multiagent/herdr.sock",
                "protocol": 22,
                "version": "0.9.5",
            },
        },
        ("workspace", "list"): {
            "result": {
                "workspaces": [
                    {"workspace_id": "w1", "label": "cnm", "tab_count": 2, "pane_count": 6}
                ]
            }
        },
        ("tab", "list"): {
            "result": {
                "tabs": [
                    {"tab_id": "w1:t1", "number": 1, "label": "1", "pane_count": 2, "agent_status": "working"},
                    {"tab_id": "w1:t6", "number": 6, "label": "2", "pane_count": 4, "agent_status": "working"},
                ]
            }
        },
        ("pane", "list"): {
            "result": {
                "panes": [
                    {
                        "pane_id": "w1:p1",
                        "tab_id": "w1:t1",
                        "workspace_id": "w1",
                        "terminal_id": "term_1",
                        "agent": "codex",
                        "agent_status": "idle",
                        "label": None,
                        "terminal_title_stripped": "Implement plan | cnm",
                    },
                    {
                        "pane_id": "w1:p3",
                        "tab_id": "w1:t1",
                        "workspace_id": "w1",
                        "terminal_id": "term_3",
                        "agent": None,
                        "agent_status": "unknown",
                        "label": None,
                    },
                    {
                        "pane_id": "w1:pB",
                        "tab_id": "w1:t6",
                        "workspace_id": "w1",
                        "terminal_id": "term_B",
                        "agent": "codex",
                        "agent_status": "idle",
                        "agent_session": {"kind": "id", "value": "01a1d601-2f37-7b12-90b2-1565d3db5e59"},
                    },
                    {
                        "pane_id": "w1:pD",
                        "tab_id": "w1:t6",
                        "workspace_id": "w1",
                        "terminal_id": "term_D",
                        "agent": "codex",
                        "agent_status": "idle",
                        "agent_session": {"kind": "id", "value": "01a1d601-df24-70b2-ab0d-971ccd9f5e9d"},
                    },
                    {
                        "pane_id": "w1:pC",
                        "tab_id": "w1:t6",
                        "workspace_id": "w1",
                        "terminal_id": "term_C",
                        "agent": "claude",
                        "agent_status": "idle",
                        "agent_session": {"kind": "id", "value": "42977dde-eb08-4900-aad1-1d20db13ff17"},
                    },
                    {
                        "pane_id": "w1:pE",
                        "tab_id": "w1:t6",
                        "workspace_id": "w1",
                        "terminal_id": "term_E",
                        "agent": "agy",
                        "agent_status": "working",
                        "agent_session": {"kind": "id", "value": "a719d11f-93a4-4729-aef2-b247af11748e"},
                    },
                ]
            }
        },
        ("agent", "list"): {
            "result": {
                "agents": [
                    {"pane_id": "w1:p1", "agent": "codex", "agent_status": "idle"},
                    {"pane_id": "w1:pB", "agent": "codex", "agent_status": "idle"},
                    {"pane_id": "w1:pD", "agent": "codex", "agent_status": "idle"},
                    {"pane_id": "w1:pC", "agent": "claude", "agent_status": "idle"},
                    {"pane_id": "w1:pE", "agent": "agy", "agent_status": "working"},
                ]
            }
        },
        ("pane", "layout", "--pane", "w1:p1"): {
            "result": {
                "layout": {
                    "area": {"x": 0, "y": 0, "width": 200, "height": 100},
                    "panes": [
                        {"pane_id": "w1:p1", "rect": {"x": 0, "y": 0, "width": 100, "height": 100}},
                        {"pane_id": "w1:p3", "rect": {"x": 100, "y": 0, "width": 100, "height": 100}},
                    ],
                }
            }
        },
        ("pane", "layout", "--pane", "w1:pB"): {
            "result": {
                "layout": {
                    "area": {"x": 0, "y": 0, "width": 297, "height": 128},
                    "panes": [
                        {"pane_id": "w1:pB", "rect": {"x": 0, "y": 0, "width": 149, "height": 64}},
                        {"pane_id": "w1:pD", "rect": {"x": 0, "y": 64, "width": 149, "height": 64}},
                        {"pane_id": "w1:pC", "rect": {"x": 149, "y": 0, "width": 148, "height": 64}},
                        {"pane_id": "w1:pE", "rect": {"x": 149, "y": 64, "width": 148, "height": 64}},
                    ],
                }
            }
        },
        ("pane", "process-info", "--pane", "w1:p3"): {
            "result": {
                "process_info": {
                    "pane_id": "w1:p3",
                    "foreground_processes": [
                        {
                            "pid": 93938,
                            "name": "codex-aarch64-apple-darwin",
                            "argv0": "/Users/test/codex-aarch64-apple-darwin",
                            "argv": ["/Users/test/codex-aarch64-apple-darwin", "resume"],
                        }
                    ],
                }
            }
        },
    }


class HerdrRosterTests(unittest.TestCase):
    def setUp(self):
        for fixture in (patch.dict("os.environ", {"XDG_CONFIG_HOME": "/mock", "HERDR_SOCKET_PATH": ""}),
                        patch("herdr_endpoint._socket_identity", return_value=(1, 2))):
            fixture.start()
            self.addCleanup(fixture.stop)

    def snapshot(self):
        return collect_session_snapshot("c4-multiagent", herdr_bin="herdr", runner=FakeRunner(sample_responses()))

    def make_manifest(self, snap, **options):
        caller = {"inside_herdr": True, "socket_path": snap["socket"], "pane_id": "w1:pD"}
        args = argparse.Namespace(**dict({"workspace": None, "workspace_id": None, "tab": [],
                                         "pane": [], "agent": []}, **options))
        return quick_set_manifest(snap, caller, args)

    def test_audit_four_layers_and_recognition_with_shell_exemption(self):
        snap = self.snapshot()
        result = audit_snapshot(snap)
        self.assertEqual({i["code"] for i in result["issues"]},
                         {"WORKSPACE_LABEL_MISSING", "TAB_LABEL_MISSING", "PANE_LABEL_MISSING_OR_STALE",
                          "AGENT_NAME_MISSING_OR_INVALID", "AGENT_UNRECOGNIZED_BY_HERDR"})
        self.assertIn({"code": "AGENT_UNRECOGNIZED_BY_HERDR", "target": "w1:p3"}, result["issues"])
        self.assertTrue(all("--dry-run" in cmd for cmd in result["quick_set_templates"]))
        snap["workspaces"][0]["label"] = "Project"
        for tab in snap["tabs"]:
            tab["label"] = "Research"
        for p in snap["panes"]:
            if p["pane_id"] == "w1:p3":
                p["effective_kind"] = "shell"
                continue
            p["pane_label"] = format_pane_label(tab_index=p["tab_index"], spatial_code=p["spatial"],
                                                 pane_id=p["pane_id"], role_tag="REV-CC", duty="Review")
            p["agent_name"] = p["pane_id"].split(":")[1].lower()
        self.assertEqual(audit_snapshot(snap)["issues"], [])
        with patch("herdr_roster.collect_session_snapshot", return_value=snap), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["audit", "--session", "c4-multiagent"]), 0)
            snap["panes"][0]["pane_label"] = "[T9·Y|p9] REV-CC"
            self.assertEqual(main(["audit", "--session", "c4-multiagent"]), 4)

    def test_quick_set_only_selected_metadata_and_named_workspace(self):
        snap = self.snapshot()
        manifest = self.make_manifest(snap, workspace="Project", tab=["w1:t6=T2-Research"],
                                      pane=["w1:pD:REV-CX:Review:review-d"], agent=["w1:pC=review-c"])
        responses = sample_responses()
        responses[("workspace", "list")]["result"]["workspaces"].append({"workspace_id": "w2", "label": "Keep"})
        p = responses[("pane", "list")]["result"]["panes"][4]
        p["label"] = "Keep existing label"
        result = apply_roster_manifest(manifest, runner=FakeRunner(responses), herdr_bin="herdr")
        commands = [arg[3:] for arg in result["planned_commands"]]
        self.assertEqual(commands, [["workspace", "rename", "w1", "Project"], ["tab", "rename", "w1:t6", "T2-Research"],
                                    ["pane", "rename", "w1:pD", "[T2·LD|pD] REV-CX · Review"],
                                    ["agent", "rename", "w1:pD", "review-d"], ["agent", "rename", "w1:pC", "review-c"]])
        # Simulate a retry after the first two renames succeeded.
        responses[("workspace", "list")]["result"]["workspaces"][0]["label"] = "Project"
        responses[("tab", "list")]["result"]["tabs"][1]["label"] = "T2-Research"
        retry = apply_roster_manifest(manifest, runner=FakeRunner(responses), herdr_bin="herdr")
        self.assertEqual([arg[3:] for arg in retry["planned_commands"]], commands[2:])

    def test_quick_set_scope_drift_and_duplicate_code_fail_before_writes(self):
        snap = self.snapshot()
        with self.assertRaisesRegex(RosterError, "target Herdr session"):
            quick_set_manifest(snap, {"inside_herdr": True, "socket_path": "/elsewhere", "pane_id": "w1:pD"}, None)
        with self.assertRaisesRegex(RosterError, "recognize this agent"):
            self.make_manifest(snap, agent=["w1:p3=reviewer"])
        duplicate = self.make_manifest(snap, workspace="Project", agent=["w1:pD=reviewer", "w1:pB=reviewer"])
        drift = self.make_manifest(snap, workspace="Project", agent=["w1:p1=reviewer"])
        responses = sample_responses()
        responses[("pane", "list")]["result"]["panes"][0]["agent_session"] = {"kind": "id", "value": "new-sid"}
        for manifest, error in ((duplicate, "AGENT_NAME_IN_USE"), (drift, "NATIVE_SESSION_MISMATCH")):
            runner = FakeRunner(responses)
            with self.assertRaises(RosterError) as ctx:
                apply_roster_manifest(manifest, runner=runner)
            self.assertEqual(ctx.exception.code, error)
            self.assertFalse(any("rename" in call for call in runner.calls))

    def test_spatial_codes_cover_quad_and_seven_pane_stata_grid(self):
        quad = derive_spatial_codes(
            {"x": 0, "y": 0, "width": 297, "height": 128},
            [
                {"pane_id": "pB", "rect": {"x": 0, "y": 0, "width": 149, "height": 64}},
                {"pane_id": "pD", "rect": {"x": 0, "y": 64, "width": 149, "height": 64}},
                {"pane_id": "pC", "rect": {"x": 149, "y": 0, "width": 148, "height": 64}},
                {"pane_id": "pE", "rect": {"x": 149, "y": 64, "width": 148, "height": 64}},
            ],
        )
        self.assertEqual(quad, {"pB": "LU", "pD": "LD", "pC": "RU", "pE": "RD"})

        stata_grid = derive_spatial_codes(
            {"x": 0, "y": 0, "width": 297, "height": 119},
            [
                {"pane_id": "p1", "rect": {"x": 0, "y": 0, "width": 112, "height": 60}},
                {"pane_id": "p4", "rect": {"x": 0, "y": 60, "width": 112, "height": 59}},
                {"pane_id": "p2", "rect": {"x": 112, "y": 0, "width": 93, "height": 60}},
                {"pane_id": "p5", "rect": {"x": 112, "y": 60, "width": 93, "height": 26}},
                {"pane_id": "p8", "rect": {"x": 112, "y": 86, "width": 93, "height": 33}},
                {"pane_id": "p3", "rect": {"x": 205, "y": 0, "width": 92, "height": 60}},
                {"pane_id": "p6", "rect": {"x": 205, "y": 60, "width": 92, "height": 59}},
            ],
        )
        self.assertEqual(
            stata_grid,
            {"p1": "LU", "p4": "LD", "p2": "CU", "p5": "CM", "p8": "CD", "p3": "RU", "p6": "RD"},
        )

    def test_wrapper_magpie_agy_and_caller_env_detection(self):
        for argv in (["cat", "codex-report.txt"], ["cat", "mg", "cx", "station"], ["cat", "claude"]):
            info = {"foreground_processes": [{"name": "cat", "argv0": "cat", "argv": argv}]}
            self.assertIsNone(infer_process_kind(info)["inferred_kind"])
        mg_cc = infer_process_kind(
            {
                "foreground_processes": [
                    {
                        "name": "claude",
                        "argv0": "/Users/lzhs/.local/bin/claude",
                        "argv": ["/Users/lzhs/.local/bin/claude", "--settings", "/Users/lzhs/.magpie/profiles/linxi-s1.json"],
                    }
                ]
            }
        )
        self.assertEqual(mg_cc["inferred_kind"], "claude")
        self.assertEqual(mg_cc["launcher_hint"], "linxi-s1")

        mg_cx = infer_process_kind(
            {
                "foreground_processes": [
                    {
                        "name": "python3.14",
                        "argv0": "python3.14",
                        "argv": ["python3.14", "/Users/lzhs/.local/bin/mg", "cx", "agentrouter-a"],
                    }
                ]
            }
        )
        self.assertEqual(mg_cx["inferred_kind"], "codex")
        self.assertEqual(mg_cx["launcher_hint"], "agentrouter-a")

        agy = infer_process_kind(
            {"foreground_processes": [{"name": "agy.real", "argv0": "/Users/lzhs/.local/bin/agy.real", "argv": ["agy.real"]}]}
        )
        self.assertEqual(agy["inferred_kind"], "agy")

        with tempfile.TemporaryDirectory(dir="/tmp") as td:
            sock_path = Path(td) / "herdr.sock"
            srv = pysocket.socket(pysocket.AF_UNIX, pysocket.SOCK_STREAM)
            srv.bind(str(sock_path))
            try:
                suppressed = detect_herdr_caller_env(
                    {"HERDR_ENV": "0", "HERDR_PANE_ID": "w1:p2", "HERDR_SOCKET_PATH": str(sock_path)}
                )
                self.assertTrue(suppressed["inside_herdr"])
                self.assertTrue(suppressed["herdr_env_suppressed"])
            finally:
                srv.close()

    def test_snapshot_and_apply_workspace_rename_and_enforce_pins(self):
        runner = FakeRunner(sample_responses())
        snap = collect_session_snapshot("c4-multiagent", herdr_bin="/mock/herdr", runner=runner)
        self.assertFalse(snap["input_sent"])
        self.assertEqual(snap["workspaces"][0]["label"], "cnm")
        by_id = {p["pane_id"]: p for p in snap["panes"]}
        self.assertEqual(by_id["w1:p3"]["effective_kind"], "codex")

        manifest = {
            "schema": "herdr-roster-manifest-v1",
            "sessions": [
                {
                    "session": "c4-multiagent",
                    "expect_socket": "/mock/herdr/sessions/c4-multiagent/herdr.sock",
                    "workspace_label": "MAC协作",
                    "tabs": [
                        {"tab_id": "w1:t1", "label": "T1-主控双审"},
                        {"tab_id": "w1:t6", "label": "T2-升级规划"},
                    ],
                    "panes": [
                        {
                            "pane_id": "w1:pB",
                            "expect_terminal_id": "term_B",
                            "expect_native_session_id": "01a1d601-2f37-7b12-90b2-1565d3db5e59",
                            "role_tag": "SUP-CX(S40)",
                            "duty": "MAC维护",
                            "agent_name": "t2-sup-s40",
                        },
                        {
                            "pane_id": "w1:p3",
                            "expect_terminal_id": "term_3",
                            "role_tag": "EXE-CX",
                            "duty": "包装器终端",
                            "agent_name": "t1-exe-cx",
                        },
                    ],
                }
            ],
        }
        dry = apply_roster_manifest(manifest, dry_run=True, herdr_bin="/mock/herdr", runner=runner)
        self.assertEqual(dry["planned_command_count"], 6)  # 1 workspace + 2 tabs + 2 panes + 1 agent

        live = apply_roster_manifest(manifest, dry_run=False, herdr_bin="/mock/herdr", runner=runner)
        self.assertEqual(live["executed_command_count"], 6)
        self.assertFalse(live["input_sent"])
        for call in runner.calls:
            self.assertNotIn("send-text", call)
            self.assertNotIn("send-keys", call)
            self.assertNotIn("prompt", call)

        bad_manifest = json.loads(json.dumps(manifest))
        bad_manifest["sessions"][0]["panes"][0]["expect_terminal_id"] = "term_WRONG"
        with self.assertRaises(RosterError) as ctx:
            apply_roster_manifest(bad_manifest, dry_run=False, herdr_bin="/mock/herdr", runner=runner)
        self.assertEqual(ctx.exception.code, "TERMINAL_MISMATCH")

    def test_format_pane_label_truncates_cleanly(self):
        lbl = format_pane_label(
            tab_index=2,
            spatial_code="LU",
            pane_id="w1:pB",
            role_tag="SUP-CX(S40)",
            duty="超长职责说明用于验证自动截断不破坏前缀可读性",
            max_chars=30,
        )
        self.assertTrue(lbl.startswith("[T2·LU|pB] SUP-CX(S40)"))
        self.assertLessEqual(len(lbl), 30)
        self.assertEqual(sanitize_agent_code("t2-lane-a-cc"), "t2-lane-a-cc")
        for bad in ("t2-laneA-cc", "1start-digit", "has.dot"):
            with self.assertRaises(RosterError):
                sanitize_agent_code(bad)

    def test_inspect_pane_compose_draft_catches_unsubmitted_question_mark(self):
        with_draft = "────\n❯ ？\n────\n  [Opus 5.5] | 上下文 12%"
        res1 = inspect_pane_compose_draft(with_draft)
        self.assertTrue(res1["draft_present"])
        self.assertEqual(res1["compose_state"], "draft")

        clean_prompt = "────\n❯ \n────\n  [Opus 5.5] | 上下文 12%"
        res2 = inspect_pane_compose_draft(clean_prompt)
        self.assertFalse(res2["draft_present"])

    def test_agy_drafts_do_not_depend_on_quota_footer(self):
        bar = "─" * 177
        arrow = "\x1b[0m\x1b[38;5;12m>\x1b[0m"
        status = "? for shortcuts".ljust(155) + "Gemini 4 Neon · medium"
        for body, footer, expected in (
            (arrow, status, 3), (arrow, "", 3), (arrow + "  ", status, 3),
            (arrow + " pending", status, 2), (arrow + "\nsecond", status, 2),
            (arrow + " pending\nsecond", status, 2),
            (arrow, "esc to cancel   Gemini 4 Neon · medium", 3),
            (arrow, "  ● 5m timer running\n" + bar + "\n" + status + " · 1 task(s) · /tasks", 3),
            (arrow, "  1. Yes\n" + status, 3),
            (arrow + " pending", "esc to cancel    Gemini 4 Neon · medium", 3),
        ):
            with self.subTest(body=body, footer=footer):
                report = inspect_pane_compose_draft("\n".join((bar, body, bar, footer)))
                self.assertEqual(expected, compose_check_exit_code(report))
                self.assertFalse(report["input_sent"])
                self.assertNotIn("pending", json.dumps(report))

    def test_active_status_or_menu_blocks_an_otherwise_empty_frame(self):
        frame = "────\n❯ \n────\n  [Opus] | 12%"
        for row in ("✻ 504 cooldown probe · Retrying in 1s · attempt 3/10",
                    "API Error: 503", "✻ API error · Retrying in 0s · attempt 1/10",
                    "Running command...", "Allow command?", "  1. Yes", "Trust this repository?",
                    "  ⣯  Signing in...", "esc to cancel", "  ◐ Bash: still running"):
            with self.subTest(row=row):
                report = inspect_pane_compose_draft(row + "\n\n" + frame)
                self.assertEqual(3, compose_check_exit_code(report))
        discussion = "The previous client reported API Error: 503.\n\n" + frame
        self.assertEqual(0, compose_check_exit_code(inspect_pane_compose_draft(discussion)))

    def test_ultracode_upper_border_requires_complete_frame(self):
        upper = "──────── ultracode ─"
        lower = "─" * len(upper)
        for prompt, bottom, footer, expected in (
            ("❯", lower, "", "empty"),
            ("❯ hello", lower, "", "draft"),
            ("❯\ncontinuation", lower, "", "draft"),
            ("❯", lower[:-1], "", "unknown"),
            ("❯", upper, "", "unknown"),
            ("❯", lower, "unrecognised dialog", "unknown"),
        ):
            with self.subTest(prompt=prompt, bottom=bottom, footer=footer):
                screen = "\n".join((upper, prompt, bottom, footer))
                self.assertEqual(inspect_pane_compose_draft(screen)["compose_state"], expected)

    def test_ultracode_multiline_footer_from_claude_visible_screen(self):
        # c4-multiagent/w1:pC, 2026-12-01. Replace repository and task text.
        upper = "─" * 166 + " ultracode ─"
        lower = "─" * len(upper)
        footer = ("  [Opus 5.5] │ tasks/review git:(review/topic* ↑13) │ ⏱️  1243h 28m\n"
                  "  上下文 ██░░░░░░░░ 15%\n"
                  "  2 CLAUDE.md | 2 规则 | 8 MCPs | 7 钩子\n"
                  "  ✓ Bash ×18 | ✓ Read ×1 | ✓ Write ×1\n"
                  "  ✓ general-purpose: Review file (<1s)\n"
                  "  ✓ general-purpose: Check file (<1s)\n"
                  "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 1 agent")
        screen = "\n".join((upper, "❯", lower, footer))
        for candidate, expected in (
            (screen, "empty"),
            (screen.replace("❯", "❯ pending input"), "draft"),
            (screen.replace("❯", "❯\n  ✓ general-purpose: Typed input (<1s)"), "draft"),
            (screen.replace("❯", "›"), "unknown"),
            (screen.replace(upper, lower), "unknown"),
            (screen.replace("  2 CLAUDE.md", "  Allow command?\n  2 CLAUDE.md"), "unknown"),
            (screen.splitlines()[:-1], "unknown"),
            (screen + "\n  1. Yes", "unknown"),
        ):
            if isinstance(candidate, list):
                candidate = "\n".join(candidate)
            with self.subTest(expected=expected, candidate=candidate):
                self.assertEqual(inspect_pane_compose_draft(candidate)["compose_state"], expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
