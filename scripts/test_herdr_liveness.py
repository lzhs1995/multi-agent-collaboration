"""Offline contract tests for a single bounded Herdr observation."""
import contextlib
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import herdr_roster as roster


NOW = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
SESSION, PANE = "sample-team", "w1:p1"
BINARY = "/mock/herdr"
GET = ("pane", "get", PANE)
READ = ("pane", "read", PANE, "--source", "visible", "--ansi", "--raw", "--lines", "30")
PROCS = ("pane", "process-info", "--pane", PANE)
AGENTS = ("agent", "list")
STATUS = ("status", "--json")
RETRY = "✻ 504 cooldown probe incomplete · Retrying in 6s · attempt 5/10"
FRAME = "────\n❯ \n────\n  [Opus] | 12%"
BODY = "Processed sample batch 1"
ACTIONS = {
    "DEAD_SHELL_ONLY": "circuit_break_and_escalate",
    "NEEDS_HUMAN_GATE": "human_action_required",
    "API_RETRY_OR_ABORTED": "circuit_break_and_escalate",
    "ARTIFACT_READY_NOTICE_MISSING": "inspect_artifact",
    "STALE_WORKING_SUSPECT": "stop_wait_and_report",
    "HEALTHY_WORKING": "bounded_wait",
    "SILENT_IDLE_OR_RECOVERABLE": "bounded_checkin_candidate",
}


class Snapshot:
    """Return only the wire formats of the five permitted read operations."""

    def __init__(self, status="working", screen=BODY + "\n" + FRAME, *, registered=True, kind="claude"):
        self.calls, self.deadlines = [], []
        self.session = SESSION
        self.server = dict(status="running", running=True, socket=f"/mock/herdr/sessions/{SESSION}/herdr.sock", session=SESSION,
                           protocol=22, compatible=True, endpoint_compatible=True)
        self.pane = dict(pane_id=PANE, terminal_id="term_sample", revision=22, agent=kind,
                         agent_session=dict(agent=kind, kind="id", value="sample-id"),
                         agent_status=status, scroll={"offset_from_bottom": 0})
        self.after = None
        self.agents = [dict(self.pane, state_change_seq=42, name="t1-rev-cc")] if registered else []
        name = "agy.real" if kind == "agy" else kind
        self.process = dict(pane_id=PANE, shell_pid=100, foreground_process_group_id=101,
                            foreground_processes=[dict(pid=101, name=name, argv0=name,
                                                       argv=[name, "private-argument"])])
        self.screen = screen
        self.override = {}

    def __call__(self, argv, *, deadline, limit, env=None):
        op = tuple(argv[3:])
        if list(argv[:3]) != [BINARY, "--session", self.session] or op not in (STATUS, GET, AGENTS, PROCS, READ):
            raise AssertionError(f"Unexpected command {argv}")
        if not 0 < limit <= (128 * 1024 if op == READ else 1024 * 1024):
            raise AssertionError(f"Invalid byte limit {limit}")
        pane = self.after if self.after is not None and READ in self.calls else self.pane
        self.calls.append(op)
        self.deadlines.append(deadline)
        if op in self.override:
            value = self.override[op]
            if isinstance(value, Exception):
                raise value
            return value
        if op == READ:
            return self.screen.encode()
        return json.dumps({
            STATUS: {"client": {"session": SESSION, "protocol": 22}, "server": self.server},
            GET: {"result": {"pane": pane}}, AGENTS: {"result": {"agents": self.agents}},
            PROCS: {"result": {"process_info": self.process}},
        }[op]).encode()


class HerdrLivenessTests(unittest.TestCase):
    def setUp(self):
        for fixture in (patch.dict(os.environ, {"XDG_CONFIG_HOME": "/mock", "HERDR_SOCKET_PATH": ""}),
                        patch("herdr_endpoint._socket_identity", return_value=(1, 2))):
            fixture.start()
            self.addCleanup(fixture.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.artifact = self.root / "private-artifact.txt"
        self.baseline = self.root / "previous.json"
        self.started = "2026-01-02T11:59:59Z"

    def observe(self, snapshot, expected, seconds=0, **kwargs):
        report = roster.collect_liveness(snapshot.session, PANE, runner=snapshot, herdr_bin=BINARY,
                                         now=NOW + timedelta(seconds=seconds), **kwargs)
        self.assertEqual("herdr-roster-liveness-v1", report["schema"])
        required = ("observed_at target registered_in_agent_list agent_status process revision state_change_seq "
                    "screen_source lines_examined screen_hash error_signatures human_gate_signatures "
                    "busy_signatures artifact_status compose_state compose_reason progress errors")
        self.assertFalse(set(required.split()) - report.keys())
        self.assertEqual(expected, report["state"], report)
        if expected in ACTIONS:
            self.assertEqual(ACTIONS[expected], report["recommended_action"])
        else:
            self.assertIn(report["recommended_action"], ("confirm_target", "reconcile_or_stop"))
        self.assertIs(report["read_only"], True)
        self.assertIs(report["input_sent"], False)
        self.assertIs(report["atomic_send_protection"], False)
        self.assertLessEqual(snapshot.calls.count(READ), 1)
        encoded = json.dumps(report)
        for marker in ("private-argument", "private-artifact", "private-screen", BODY, str(self.root)):
            self.assertNotIn(marker, encoded)
        return report

    def save(self, report):
        self.baseline.write_text(json.dumps(report), encoding="utf-8")
        return self.baseline

    def test_observation_is_single_frame_bounded_and_read_only(self):
        snap = Snapshot("idle")
        with patch("builtins.open", side_effect=AssertionError("unexpected IO")), \
                patch("os.open", side_effect=AssertionError("unexpected IO")):
            result = self.observe(snap, "SILENT_IDLE_OR_RECOVERABLE")
        self.assertEqual(set(snap.calls), {STATUS, GET, PROCS, AGENTS, READ})
        self.assertEqual(1, snap.calls.count(READ))
        self.assertLess(snap.calls.index(GET), snap.calls.index(READ))
        self.assertIn(GET, snap.calls[snap.calls.index(READ) + 1:])
        self.assertEqual(1, len(set(snap.deadlines)))
        self.assertIs(result["registered_in_agent_list"], True)
        self.assertEqual("empty", result["compose_state"])
        self.assertEqual("visible", result["screen_source"])
        self.assertEqual("sample-id", result["target"]["native_session_id"])
        self.assertEqual("not_requested", result["artifact_status"]["kind"])

    def test_only_default_accepts_null_wire_session(self):
        for requested, client, server, valid in (
                ("default", None, None, True), ("default", "default", None, True),
                ("default", None, "other", False), (SESSION, None, None, False),
                (SESSION, SESSION, None, False)):
            with self.subTest(requested=requested, client=client, server=server):
                snap = Snapshot()
                snap.session = requested
                if requested == "default":
                    snap.server["socket"] = "/mock/herdr/herdr.sock"
                snap.override[STATUS] = json.dumps({
                    "client": dict(session=client, protocol=22),
                    "server": dict(snap.server, session=server),
                }).encode()
                result = self.observe(snap, "HEALTHY_WORKING" if valid else "UNKNOWN")
                self.assertEqual(requested, result["target"]["session"])
                self.assertEqual([] if valid else ["TARGET_CHANGED"], result["errors"])

    def test_absent_native_session_allows_diagnosis_only(self):
        for kind in ("agy", "codex", "claude"):
            for status, line, expected in (("working", BODY, "HEALTHY_WORKING"),
                                           ("idle", BODY, "UNKNOWN"),
                                           ("working", RETRY, "API_RETRY_OR_ABORTED")):
                with self.subTest(kind=kind, status=status, line=line):
                    snap = Snapshot(status, line + "\n" + FRAME, kind=kind)
                    del snap.pane["agent_session"], snap.agents[0]["agent_session"]
                    result = self.observe(snap, expected)
                    self.assertIsNone(result["target"]["native_session_id"])
                    self.assertEqual([], result["errors"])
            conflict = Snapshot(kind=kind)
            del conflict.pane["agent_session"], conflict.agents[0]["agent_session"]
            conflict.agents[0]["agent"] = "other"
            self.observe(conflict, "UNKNOWN")
        for invalid in ({}, {"kind": "name", "value": "sample-id"}, {"kind": "id", "value": "other"}):
            snap = Snapshot()
            snap.agents[0]["agent_session"] = invalid
            self.observe(snap, "UNKNOWN")

    def test_claude_model_menu_with_selection_marker_is_a_human_gate(self):
        footer = "  Enter to set as default · s to use this session only · Esc to cancel"
        choices = ["  ❯ 1. current", *["  another option"] * 8, footer]
        for rows in (["  Select model", *choices], choices, ["Select model"]):
            stream = io.StringIO()
            snap = Snapshot("idle", "\n".join(rows))
            with patch.object(roster, "resolve_herdr_bin", return_value=BINARY), \
                    patch.object(roster, "_read_liveness_command", snap), contextlib.redirect_stdout(stream):
                rc = roster.main(["liveness", "--session", SESSION, "--pane", PANE, "--json"])
            result = json.loads(stream.getvalue())
            self.assertEqual((0, "NEEDS_HUMAN_GATE"), (rc, result["state"]))
            self.assertTrue(result["human_gate_signatures"])
            self.assertFalse(result["input_sent"])
        for history in ("Select model\n✓ Completed", "Notes about Select model", footer + "\n✓ Completed"):
            self.observe(Snapshot("idle", history + "\n" + FRAME), "SILENT_IDLE_OR_RECOVERABLE")
        quoted = self.observe(Snapshot("idle", "> Select model\n" + FRAME), "UNKNOWN")
        self.assertFalse(quoted["human_gate_signatures"])
        self.observe(Snapshot("idle", FRAME.replace("❯ ", "❯ Select model\n" + footer)), "UNKNOWN")

    def test_scrolled_viewport_has_a_distinct_reason_before_and_after_read(self):
        for after in (False, True):
            snap = Snapshot()
            snap.after = deepcopy(snap.pane)
            target = snap.after if after else snap.pane
            target["scroll"]["offset_from_bottom"] = 1744
            result = self.observe(snap, "UNKNOWN")
            self.assertEqual(["VIEWPORT_SCROLLED"], result["errors"])
            self.assertEqual(int(after), snap.calls.count(READ))

    def test_error_priority_over_working_idle_and_new_artifact(self):
        self.artifact.write_text("private-screen", encoding="utf-8")
        os.utime(self.artifact, (NOW.timestamp(), NOW.timestamp()))
        for status in ("working", "idle"):
            for line in ("\x1b[1m" + RETRY + "\x1b[0m\n   Jump to bottom (click) ↓",
                         "API Error: 503", "APIError: 429", "Retrying in 2s · attempt 2/10",
                         "stream disconnected before completion", "ECONNREFUSED",
                         "rate limit exceeded", "overloaded", "This conversation is open in another app"):
                with self.subTest(status=status, line=line):
                    report = self.observe(Snapshot(status, line + "\n" + FRAME), "API_RETRY_OR_ABORTED",
                                          artifact=self.artifact, task_started_at=self.started)
                    self.assertTrue(report["error_signatures"])
                    self.assertTrue(report["artifact_status"]["fresh"])

    def test_human_gate_preempts_working(self):
        for gate in ("Allow command?", "Trust this repository?", "  ⣯  Signing in...", "Select a model"):
            with self.subTest(gate=gate):
                result = self.observe(Snapshot(screen=gate + "\n" + FRAME), "NEEDS_HUMAN_GATE")
                self.assertTrue(result["human_gate_signatures"])

    def test_trust_path_is_part_of_the_gate_not_progress(self):
        hints = "Jump to bottom (click) ↓\nnew task? /clear to save 104.5k tokens\n"
        for status in ("idle", "working"):
            for tail in ("", hints):
                for path in ("  ~/example", "  /tmp/example folder", "  ./project"):
                    with self.subTest(status=status, tail=tail, path=path):
                        screen = "Trust this repository?\n" + path + "\n" + tail + FRAME
                        result = self.observe(Snapshot(status, screen), "NEEDS_HUMAN_GATE")
                        self.assertIn("TRUST", result["human_gate_signatures"])
                        self.assertIsNone(result["screen_hash"])
                        self.assertNotIn(path.strip(), json.dumps(result))

    def test_trust_history_draft_and_ordinary_paths_are_not_gates(self):
        dialog = "Trust this repository?\n  ~/example"
        for text in (dialog + "\n✓ Completed", "Output directory\n  ~/example",
                     "Trust this repository?\n  ✓ Completed", "~~~\n" + dialog + "\n~~~\nDone"):
            with self.subTest(text=text):
                result = self.observe(Snapshot("working", text + "\n" + FRAME), "HEALTHY_WORKING")
                self.assertFalse(result["human_gate_signatures"])
        draft = self.observe(Snapshot("idle", FRAME.replace("❯ ", "❯ " + dialog)), "UNKNOWN")
        self.assertEqual("draft", draft["compose_state"])
        self.assertFalse(draft["human_gate_signatures"])

    def test_unregistered_agent_reports_retry_but_never_invites_input(self):
        for status, line, expected in (("idle", BODY, "UNKNOWN"),
                                       ("unknown", RETRY, "API_RETRY_OR_ABORTED")):
            snap = Snapshot(status, line + "\n" + FRAME, registered=False)
            report = self.observe(snap, expected)
            self.assertIs(report["registered_in_agent_list"], False)
            self.assertEqual("claude", report["process"]["foreground_kind"])

    def test_agy_reporting_another_agents_error_has_no_local_error(self):
        status = "Other pane reported API Error: 503, continuing review.\n⣷ 3/6 steps · Running command... 3s"
        screen = status + "\n────\n>\n────\nesc to cancel                       Gemini 4 Neon · medium"
        snap = Snapshot("unknown", screen, registered=False, kind="agy")
        result = self.observe(snap, "UNKNOWN")
        self.assertEqual("agy", result["process"]["foreground_kind"])
        self.assertFalse(result["error_signatures"])
        self.assertTrue(result["busy_signatures"])

    def test_drafts_quotes_and_old_errors_are_not_active_errors(self):
        for history in ("504", "\x1b[2m> API Error: 503\x1b[0m", "```\nAPI Error: 503\n```",
                        RETRY + "\n✓ Completed"):
            with self.subTest(history=history):
                draft = FRAME.replace("❯ ", "❯ private-screen\nAPI Error: 503")
                report = self.observe(Snapshot("idle", history + "\n✓ Completed\n" + draft), "UNKNOWN")
                self.assertFalse(report["error_signatures"])
                self.assertEqual("draft", report["compose_state"])

    def test_previous_error_is_not_cleared_by_an_idle_screen(self):
        prior = self.observe(Snapshot(screen=RETRY + "\n" + FRAME), "API_RETRY_OR_ABORTED")
        self.observe(Snapshot("idle"), "UNKNOWN", 60, baseline=self.save(prior))

    def test_only_confirmed_bare_shell_counts_as_exit(self):
        for pid, name, expected in ((100, "zsh", "DEAD_SHELL_ONLY"), (110, "zsh", "UNKNOWN"),
                                    (110, "editor", "UNKNOWN")):
            with self.subTest(pid=pid, name=name):
                snap = Snapshot("unknown", "$ ", registered=False)
                snap.pane.pop("agent_session")
                snap.pane.pop("agent")
                snap.process.update(foreground_process_group_id=pid,
                                    foreground_processes=[dict(pid=pid, name=name, argv=[name])])
                self.observe(snap, expected)
        snap = Snapshot("idle")
        snap.process["foreground_processes"] = []
        self.observe(snap, "UNKNOWN")

    def test_status_identity_and_viewport_conflicts(self):
        for part, field, value in (("server", "session", "other"), ("server", "protocol", 23),
                                   ("agent", "terminal_id", "term_other"), ("agent", "agent_status", "working"),
                                   ("pane", "scroll", {"offset_from_bottom": 1}),
                                   ("after", "terminal_id", "term_other"), ("after", "scroll", {"offset_from_bottom": 1}),
                                   ("after", "agent_session", {"kind": "id", "agent": "claude", "value": "changed"})):
            with self.subTest(part=part, field=field):
                snap = Snapshot("idle")
                snap.after = deepcopy(snap.pane)
                sections = {"server": snap.server, "agent": snap.agents[0], "pane": snap.pane, "after": snap.after}
                sections[part][field] = value
                self.observe(snap, "UNKNOWN")

    def test_failed_read_and_bad_json_are_private(self):
        for op, error in ((GET, b"bad private-screen"), (READ, subprocess.TimeoutExpired("private-screen", 8)),
                          (READ, b"x" * (128 * 1024 + 1)), (AGENTS, b" " * (1024 * 1024 + 1)),
                          (AGENTS, OSError("private-screen"))):
            with self.subTest(op=op):
                snap = Snapshot("idle")
                snap.override[op] = error
                result = self.observe(snap, "UNKNOWN")
                self.assertTrue(result["errors"])
                if op == AGENTS:
                    self.assertIsNone(result["registered_in_agent_list"])

    def test_pipe_reader_honors_byte_limit_and_deadline(self):
        command = [sys.executable, "-B", "-c", "import os; os.write(1, b'x' * 33)"]
        read = roster._read_liveness_command
        self.assertEqual(b"x" * 33, read(command, deadline=time.monotonic() + 8, limit=33))
        with self.assertRaises(roster.RosterError) as bounded:
            read(command, deadline=time.monotonic() + 8, limit=32)
        self.assertEqual("LIMIT_EXCEEDED", bounded.exception.code)
        with self.assertRaises(subprocess.TimeoutExpired):
            read(command, deadline=time.monotonic() - 1, limit=33)

    def test_only_regular_nonempty_artifacts_with_a_start_can_be_fresh(self):
        self.artifact.write_bytes(b"private-screen")
        os.utime(self.artifact, (NOW.timestamp(), NOW.timestamp()))
        link = self.root / "link"
        link.symlink_to(self.artifact)
        empty = self.root / "empty"
        empty.touch()
        for path, start, kind in ((self.root / "absent", self.started, "missing"), (link, self.started, "invalid"),
                                  (empty, self.started, "invalid"), (self.root, self.started, "invalid"),
                                  (self.artifact, "2026-01-02T12:00:01Z", "old"),
                                  (self.artifact, None, "candidate"), (self.artifact, self.started, "candidate")):
            with self.subTest(path=path.name, start=start):
                fresh = path == self.artifact and start == self.started
                expected = "ARTIFACT_READY_NOTICE_MISSING" if fresh else "UNKNOWN"
                with patch.object(Path, "open", side_effect=AssertionError("artifact content read")):
                    result = self.observe(Snapshot("unknown"), expected, artifact=path, task_started_at=start)
                self.assertEqual(kind, result["artifact_status"]["kind"])
                if start is None:
                    self.assertIsNone(result["artifact_status"]["fresh"])

    def test_continuous_work_tracks_original_progress_boundary(self):
        previous = None
        for seconds in (0, 30, 179, 180):
            snap = Snapshot(screen=BODY + f"\n⣷ Running command... {seconds}s\n" + FRAME)
            snap.pane["revision"] += seconds
            snap.agents[0]["state_change_seq"] += seconds
            state = "STALE_WORKING_SUSPECT" if seconds == 180 else "HEALTHY_WORKING"
            current = self.observe(snap, state, seconds, baseline=previous)
            self.assertRegex(current["screen_hash"], "^[0-9a-f]{64}$")
            if previous:
                self.assertFalse(current["progress"]["screen_changed"])
                self.assertEqual(seconds, current["progress"]["elapsed_s"])
            previous = self.save(current)
        changed = self.observe(Snapshot(screen="Processed sample batch 2\n" + FRAME),
                               "HEALTHY_WORKING", 181, baseline=previous)
        self.assertTrue(changed["progress"]["screen_changed"])
        self.assertEqual(0, changed["progress"]["elapsed_s"])

    def test_artifact_growth_resets_progress_without_a_freshness_claim(self):
        self.artifact.write_bytes(b"part")
        first = self.observe(Snapshot(), "HEALTHY_WORKING", artifact=self.artifact)
        self.artifact.write_bytes(b"complete")
        second = self.observe(Snapshot(), "HEALTHY_WORKING", 180, artifact=self.artifact, baseline=self.save(first))
        self.assertTrue(second["progress"]["artifact_changed"])
        self.assertIsNone(second["artifact_status"]["fresh"])

    def test_threshold_override_and_unchanged_missing_artifact(self):
        options = dict(artifact=self.artifact, task_started_at=self.started, stale_after_seconds=300)
        initial = self.observe(Snapshot(), "HEALTHY_WORKING", **options)
        options["baseline"] = self.save(initial)
        self.observe(Snapshot(), "HEALTHY_WORKING", 299, **options)
        report = self.observe(Snapshot(), "STALE_WORKING_SUSPECT", 300, **options)
        self.assertFalse(report["progress"]["artifact_changed"])

    def test_animations_alone_and_done_are_inconclusive(self):
        for status, screen in (("working", "⣷ Running command... 3s"), ("done", FRAME), ("unknown", FRAME)):
            self.observe(Snapshot(status, screen), "UNKNOWN")

    def test_old_baseline_must_match_clock_and_process_identity(self):
        original = self.observe(Snapshot(), "HEALTHY_WORKING")
        for section, key, value in (("target", "socket", "/mock/other.sock"), ("target", "native_session_id", "other"),
                                    ("process", "pid", 111), ("process", "foreground_process_group_id", 111)):
            with self.subTest(key=key):
                previous = deepcopy(original)
                previous[section][key] = value
                self.observe(Snapshot(), "UNKNOWN", 180, baseline=self.save(previous))
        self.observe(Snapshot(), "UNKNOWN", -1, baseline=self.save(original))

    def test_bad_or_oversized_baseline_stops_comparison(self):
        original = self.observe(Snapshot(), "HEALTHY_WORKING")
        for data in ("private-screen", "{}", " " * 16385 + json.dumps(original)):
            self.baseline.write_text(data, encoding="utf-8")
            result = self.observe(Snapshot(), "UNKNOWN", 180, baseline=self.baseline)
            self.assertTrue(result["errors"])

    def test_cli_exit_codes_separate_observation_from_permission(self):
        for screen, code in ((RETRY + "\n" + FRAME, 0), (FRAME.replace("❯ ", "❯ private-screen"), 3)):
            stream = io.StringIO()
            with patch.object(roster, "resolve_herdr_bin", return_value=BINARY), \
                    patch.object(roster, "_read_liveness_command", Snapshot("idle", screen)), \
                    contextlib.redirect_stdout(stream):
                self.assertEqual(code, roster.main(["liveness", "--session", SESSION, "--pane", PANE, "--json"]))
            self.assertFalse(json.loads(stream.getvalue())["input_sent"])
            self.assertNotIn("private-screen", stream.getvalue())

    def test_cli_rejects_ambiguous_targets_and_invalid_options_before_reading(self):
        for session, pane, options in (("../other", PANE, []), (SESSION, "p1", []), (SESSION, "focused", []),
                                      (SESSION, PANE, ["--artifact", "relative"]),
                                      (SESSION, PANE, ["--task-started-at", "yesterday"]),
                                      (SESSION, PANE, ["--stale-after-seconds", "179"]),
                                      (SESSION, PANE, ["--wait"])):
            with self.subTest(session=session, pane=pane, options=options), \
                    patch.object(roster, "_read_liveness_command", side_effect=AssertionError("unexpected probe")), \
                    contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                try:
                    code = roster.main(["liveness", "--session", session, "--pane", pane, *options])
                except SystemExit as exc:
                    code = exc.code
                self.assertEqual(2, code)

    def test_wrapped_retry_and_completed_reply(self):
        bar = '─' * 57
        frame = '\n'.join((bar, '❯\xa0\x1b[0m\x1b[7m \x1b[0m', bar,
                           '  [Opus 5 (1M context)]', '  tasks/example git:(ops/example…',
                           '  上下文 ░░░░ 0%', '  2 CLAUDE.md | 2 规则 | 8 MCPs | 7 钩子',
                           '  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 1 …'))
        wrapped = RETRY[:57] + '\n' + RETRY[57:] + '\n    Jump to bottom (click) ↓\n'
        result = self.observe(Snapshot('idle', wrapped + frame), 'API_RETRY_OR_ABORTED')
        self.assertTrue(result['error_signatures'])
        self.observe(Snapshot('idle', wrapped + '✓ Completed\n' + frame), 'SILENT_IDLE_OR_RECOVERABLE')

    def test_agy_timer_strip_is_busy_and_excluded_from_progress(self):
        def sample(seconds):
            screen = BODY + f'\n────\n>\n────\n● [12:00:{seconds:02}] 5m timer running\n────\n? for shortcuts'
            return self.observe(Snapshot('unknown', screen, registered=False, kind='agy'), 'UNKNOWN')
        first, second = sample(1), sample(2)
        self.assertTrue(first['busy_signatures'])
        self.assertEqual(first['screen_hash'], second['screen_hash'])


if __name__ == "__main__":
    unittest.main()
