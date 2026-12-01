import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import herdr_collab_hygiene_guard as guard


def event(command, tool="Bash"):
    field = "command" if tool == "Bash" else "cmd"
    return {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {field: command}}


class HygieneTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.rows = {
            "agent": [{"name": "reviewer", "pane_id": "w1:p1", "terminal_id": "term_a"}],
            "pane": [{"pane_id": "w1:p1", "workspace_id": "w1", "label": "review"},
                     {"pane_id": "w1:p2", "workspace_id": "w1", "label": ""}],
            "workspace": [{"workspace_id": "w1", "label": "Research"}]}

    def query(self, session, group, deadline):
        self.calls.append((session, group, deadline))
        return self.rows[group]

    def action(self, command, tool="Bash"):
        return guard.evaluate(event(command, tool), self.query)[0]

    def test_direct_sleep_and_read(self):
        self.assertEqual("deny", self.action("sleep 30; herdr agent read reviewer"))
        self.assertEqual("warn", self.action("sleep 5 && /opt/homebrew/bin/herdr pane read w1:p2"))
        self.assertEqual("allow", self.action("herdr pane read w1:p1 --lines 10"))

    def test_pane_read_options_before_target_with_trailing_session(self):
        self.assertEqual([("other", "w1:p2", "read")], guard.operations(
            "sleep 1; herdr pane read --source visible --lines=1 --ansi w1:p2 --session other"))

    def test_session_on_piped_read_after_completion_message(self):
        command = (
            'herdr --session other agent prompt w1:p8 "[DONE:x] checked --session decoy" 2>&1 | tail -3; '
            'sleep 20; herdr pane read w1:p8 --session other --source recent --lines 12 2>&1 '
            '| grep -n "checked" | head -3'
        )
        self.assertEqual([("other", "w1:p8", "read")], guard.operations(command))

    def test_task_session_selector_at_each_argument_boundary(self):
        args = ["agent", "prompt", "reviewer", "'[TASK:x] check'", "--wait"]
        self.rows["workspace"][0]["label"] = "cnm"
        with patch.dict(os.environ, {"HERDR_SESSION": "local"}, clear=True):
            for selector in ("--session other", "--session=other"):
                for position in range(len(args) + 1):
                    cmd = "herdr " + " ".join(args[:position] + [selector] + args[position:])
                    with self.subTest(cmd=cmd):
                        self.calls.clear()
                        self.assertEqual("warn", self.action(cmd))
                        self.assertEqual([("other", g) for g in ("agent", "pane", "workspace")],
                                         [call[:2] for call in self.calls])

    def test_session_selector_stops_at_double_dash_and_preserves_quoted_text(self):
        # pane send-text joins the trailing argv verbatim, including the standalone --.
        message = "'[TASK:x] document --session=decoy and --session other'"
        with patch.dict(os.environ, {"HERDR_SESSION": "home"}, clear=True):
            for args, expected in ((f"pane send-text w1:p2 {message} -- --session=other", None),
                                   (f"--session=other pane send-text w1:p2 {message} -- --session home", "other"),
                                   (f"--session other pane send-text w1:p2 {message} --session=home", "home")):
                with self.subTest(args=args):
                    self.calls.clear()
                    self.assertEqual("warn" if expected == "other" else "deny", self.action("herdr " + args))
                    self.assertEqual({expected}, {call[0] for call in self.calls})

    def test_poll_uses_selected_session_registration_for_same_pane_id(self):
        def query(session, group, deadline):
            self.assertEqual("agent", group)
            return self.rows[group] if session == "registered" else []

        for first, last, expected in (("registered", "shell", "warn"), ("shell", "registered", "deny")):
            with self.subTest(last=last):
                command = f"sleep 5; herdr --session={first} pane read w1:p1 --lines 2 --session {last}"
                self.assertEqual(expected, guard.evaluate(event(command), query)[0])

    def test_quotes_comments_and_examples_are_data(self):
        for command in ["echo 'sleep 30; herdr pane read w1:p1'", "sleep 4 # herdr agent read reviewer",
                        "cat <<'NOTE'\nsleep 1; herdr pane read w1:p1\nNOTE",
                        "herdr agent prompt reviewer 'audit: sleep 1; herdr pane read w1:p1'"]:
            with self.subTest(command=command):
                self.assertEqual("allow", self.action(command))
        self.assertEqual([], self.calls)

    def test_recognized_target_and_current_session(self):
        self.assertEqual("allow", self.action("herdr --session test agent prompt reviewer '[TASK:abc] run'"))
        self.assertEqual([("test", g) for g in ("agent", "pane", "workspace")],
                         [c[:2] for c in self.calls])
        self.assertEqual(1, len({c[2] for c in self.calls}))

    def test_default_workspace_and_unlabeled_destination(self):
        self.assertEqual("deny", self.action("herdr pane send-text w1:p2 '[TASK:abc] run'"))
        self.rows["workspace"][0]["label"] = "cnm"
        self.assertEqual("deny", self.action("herdr agent prompt reviewer '[TASK:abc] run'"))
        self.assertEqual("allow", self.action("herdr agent prompt reviewer '[DONE:x] quoted [TASK:x]'"))
        self.assertEqual("allow", self.action("herdr agent prompt reviewer '[ACK:x] ok'"))
        self.assertEqual("warn", self.action("herdr pane send-text w1:p1 '[DONE:abc] ok'"))

    def test_rule_b_local_and_cross_session(self):
        task = "agent prompt reviewer '[TASK:abc] run'"
        self.rows["workspace"][0]["label"] = "cnm"
        with patch.dict(os.environ, {"HERDR_SESSION": "home"}, clear=True):
            self.assertEqual("deny", self.action("herdr " + task))
            self.assertEqual("deny", self.action("herdr --session home " + task))
            self.assertEqual("warn", self.action("herdr --session=ccc " + task))
            self.assertEqual("deny", self.action("sleep 1; herdr --session ccc agent read reviewer"))
            self.assertEqual("warn", self.action("herdr --session ccc pane send-text w1:p1 '[DONE:abc] ok'"))
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual("warn", self.action("herdr --session home " + task))

    def test_rule_b_socket_overrides_stale_session_name(self):
        task = "pane send-text w1:p2 '[TASK:x] run'"
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "herdr"
            current = config / "sessions" / "home" / "herdr.sock"
            current.parent.mkdir(parents=True)
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(current))
                alias = Path(tmp) / "alias.sock"
                alias.symlink_to(current)
                env = {"XDG_CONFIG_HOME": tmp, "HERDR_SESSION": "ccc", "HERDR_SOCKET_PATH": str(alias)}
                with patch.dict(os.environ, env, clear=True):
                    self.assertEqual("deny", self.action("herdr --session home " + task))
                    self.assertEqual("warn", self.action("herdr --session ccc " + task))
                    os.environ["HERDR_SOCKET_PATH"] = str(Path(tmp) / "missing.sock")
                    self.assertEqual("warn", self.action("herdr --session ccc " + task))
                (config / "herdr.sock").symlink_to(current)
                with patch.dict(os.environ, env, clear=True):
                    self.assertEqual("deny", self.action("herdr --session default " + task))

    def test_cross_session_warning_reaches_hook_stderr(self):
        payload = event("herdr --session ccc agent prompt reviewer '[TASK:x] private_body'")
        self.rows["workspace"][0]["label"] = "cnm"
        evaluate = guard.evaluate
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"HERDR_SESSION": "home"}, clear=True), patch.object(
                guard, "evaluate", lambda value: evaluate(value, self.query)), patch(
                "sys.stdin", io.StringIO(json.dumps(payload))), contextlib.redirect_stdout(
                stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(0, guard.main())
        self.assertEqual("", stdout.getvalue())
        self.assertEqual(guard.NAME_ADVISORY, stderr.getvalue().strip())

    def test_ordinary_command_edit_and_other_events(self):
        self.assertEqual("allow", self.action("ls", "functions.exec_command"))
        self.assertEqual("allow", self.action("sleep 1; herdr agent read reviewer", "Write"))
        self.assertEqual("allow", guard.evaluate({"hook_event_name": "PostToolUse"}, self.query)[0])
        self.assertEqual([], self.calls)

    def test_read_deadline_and_invalid_response_only_warn(self):
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("herdr", 0.5)) as run:
            self.assertEqual("warn", guard.evaluate(event("sleep 1; herdr agent read reviewer"))[0])
            self.assertLessEqual(run.call_args.kwargs["timeout"], 0.5)
            self.assertEqual(["agent", "list"], run.call_args.args[0][-2:])
        self.rows["agent"] = [{"name": "reviewer"}, {"name": "reviewer"}]
        self.assertEqual("warn", self.action("sleep 1; herdr agent read reviewer"))

    def test_agent_and_workspace_uncertainty(self):
        self.rows["workspace"] = []
        self.assertEqual("warn", self.action("herdr agent prompt reviewer '[TASK:abc] run'"))

    def test_late_result_and_queued_callback(self):
        with patch.object(guard.time, "monotonic", side_effect=[10.0, 10.1, 10.501]):
            self.assertEqual("warn", self.action("sleep 1; herdr agent read reviewer"))
        self.assertEqual("allow", self.action("herdr --session=test agent prompt reviewer '[ACK:x] ok' --wait"))

    def test_codex_shell_argv_and_default_workspace(self):
        self.rows["workspace"][0]["label"] = " CNM "
        command = ["/bin/zsh", "-lc", "herdr agent prompt reviewer '[TASK:x] proceed'"]
        self.assertEqual("deny", self.action(command, "shell"))
        self.assertEqual("allow", self.action(["echo", "sleep 1; herdr agent read reviewer"], "shell"))

    def test_codex_function_exec_separates_literal_calls_from_text(self):
        call = 'await tools.exec_command({cmd:"sleep 1; herdr agent read reviewer"})'
        payload = {"tool_name": "functions.exec", "hook_event_name": "PreToolUse"}
        for source, expected in [(call, "deny"), ("// " + call, "allow"),
                                 ("const example = " + json.dumps(call), "allow"),
                                 ("await tools.exec_command({cmd: fromConfig})", "allow")]:
            for data in (source, {"code": source}):
                with self.subTest(source=source):
                    self.assertEqual(expected, guard.evaluate(dict(payload, tool_input=data), self.query)[0])

    def test_hook_protocol_and_no_prompt_echo(self):
        for tool, expected_rc in (("functions.exec_command", 2), ("Bash", 0)):
            payload = event("herdr pane send-text w1:p2 '[TASK:x] private_body'", tool)
            stdout, stderr = io.StringIO(), io.StringIO()
            with patch("sys.stdin", io.StringIO(json.dumps(payload))), patch.object(
                    guard, "evaluate", return_value=("deny", guard.NAME)), contextlib.redirect_stdout(
                    stdout), contextlib.redirect_stderr(stderr):
                self.assertEqual(expected_rc, guard.main())
            self.assertNotIn("private_body", stdout.getvalue() + stderr.getvalue())
            if tool == "Bash":
                details = json.loads(stdout.getvalue())["hookSpecificOutput"]
                self.assertEqual("deny", details["permissionDecision"])
                self.assertEqual("PreToolUse", details["hookEventName"])
            else:
                self.assertEqual(guard.NAME, stderr.getvalue().strip())


if __name__ == "__main__":
    unittest.main()
