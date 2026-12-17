"""Offline diagnostics and public CLI contracts, with no running Herdr."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import herdr_roster as roster
from herdr_endpoint import EndpointError


class DoctorTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.capacity = dict(available_bytes=1, swap_total_bytes=4096, swap_used_bytes=2048)
        self.panes = [{"pane_id": f"w1:p{i}", "terminal_title": "private-text"} for i in range(3)]
        self.agents = [{"pane_id": "w1:p0", "name": "alpha"}]
        self.info = {"w1:p1": "agy.real", "w1:p2": "zsh"}
        for change in (patch.dict(os.environ, {"XDG_CONFIG_HOME": "/mock", "HERDR_SOCKET_PATH": ""}),
                       patch("herdr_endpoint._socket_identity", return_value=(1, 2)),
                       patch.object(roster, "_host_capacity", return_value=self.capacity)):
            change.start()
            self.addCleanup(change.stop)

    def runner(self, argv, **kwargs):
        self.assertEqual(argv[:3], ["herdr", "--session", "demo"])
        self.assertEqual(kwargs["env"]["XDG_CONFIG_HOME"], "/mock")
        command = tuple(argv[3:])
        self.calls.append(command)
        if command == ("status", "--json"):
            client = {"session": "demo", "protocol": 22}
            data = dict(client=client, server=dict(client, status="running", running=True, compatible=True,
                        endpoint_compatible=True, version="0.9.5", socket="/mock/herdr/sessions/demo/herdr.sock"))
        elif command == ("pane", "list"):
            data = {"result": {"panes": self.panes}}
        elif command == ("agent", "list"):
            data = {"result": {"agents": self.agents}}
        elif command[:3] == ("pane", "process-info", "--pane"):
            pid = command[3]
            name = self.info[pid]
            info = dict(pane_id=pid, foreground_processes=[dict(argv0=name, name=name)])
            data = {"result": {"process_info": info}}
        else:
            self.fail(f"Unexpected command {command}")
        return subprocess.CompletedProcess(argv, 0, json.dumps(data))

    def inspect(self):
        return roster.doctor("demo", runner=self.runner, herdr_bin="herdr")

    def caller_fixture(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.lock = Path(home.name) / ".local/state/agent-goal-disk/admission.lock"
        self.lock.parent.mkdir(parents=True)
        self.lock.write_bytes(b"keep")
        workspace, surface = (f"00000000-0000-4000-8000-00000000000{x}" for x in "ab")
        env = patch.dict(os.environ, dict(HOME=home.name, HERDR_SESSION="demo", HERDR_PANE_ID="w1:p0",
                                          CMUX_WORKSPACE_ID=workspace.upper(), CMUX_SURFACE_ID=surface,
                                          CODEX_THREAD_ID="native-fixture"))
        env.start()
        self.addCleanup(env.stop)
        identity = dict(terminal_id="term_1", revision=3, agent="codex",
                        agent_session=dict(kind="id", value="native-fixture", agent="codex"))
        for row in (self.agents[0], self.panes[0]):
            row.update(identity)
        self.cmux = dict(app="cmux", caller=dict(workspace_ref="workspace:1", surface_ref="surface:2",
                                                workspace_id=workspace, surface_id=surface,
                                                surface_type="terminal", is_browser_surface=False))
        self.ps = b"  1\n"

        def probe(argv, **kwargs):
            self.assertGreater(kwargs["limit"], 0)
            if argv == ["cmux", "--json", "--id-format", "both", "identify"]:
                return json.dumps(self.cmux).encode()
            self.assertEqual(argv, ["/bin/ps", "-p", "1", "-o", "pid="])
            return self.ps

        commands = patch.object(roster, "read_bounded", side_effect=probe)
        self.probe = commands.start()
        self.addCleanup(commands.stop)

    def caller(self):
        return roster.doctor("demo", caller=True, runner=self.runner, herdr_bin="herdr")

    def test_caller_probes_only_sender_and_does_not_certify_input_or_admission(self):
        self.caller_fixture()
        result = self.caller()
        self.assertEqual(result["rc"], 0, result)
        self.assertEqual(result["registration"], "REGISTERED")
        self.assertEqual(result["delivery"], "UNTESTED")
        self.assertFalse(result["input_sent"])
        self.assertTrue(result["read_only"])
        self.assertEqual(self.calls, [("status", "--json"), ("pane", "list"), ("agent", "list")])
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(result["checks"]["disk"]["scope"], "admission_lock_only")
        self.assertEqual(self.lock.read_bytes(), b"keep")
        for value in ("native-fixture", "private-text", "term_1", "workspace:1", "alpha"):
            self.assertNotIn(value, json.dumps(result))

    def test_caller_rejects_missing_foreign_and_malformed_context_before_query(self):
        self.caller_fixture()
        for key, value, error in (("HERDR_SESSION", "", "CALLER_CONTEXT_MISSING"),
                                  ("HERDR_SESSION", "elsewhere", "CALLER_SESSION_MISMATCH"),
                                  ("HERDR_PANE_ID", "not-a-pane", "INVALID_PANE"),
                                  ("HERDR_PANE_ID", "", "CALLER_CONTEXT_MISSING")):
            with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                result = self.caller()
                self.assertEqual(result["rc"], 3)
                self.assertEqual(result["checks"]["herdr"]["status"], error)
                self.assertEqual(result["checks"]["cmux"]["status"], "OK")
        self.assertFalse(self.calls)

    def test_caller_registration_cannot_be_inferred_from_a_display_label(self):
        self.caller_fixture()
        for changed, expected in ((dict(name=""), "MISSING_NAME"), (dict(name="Bad Name"), "INVALID_NAME"),
                                  (dict(agent_session=None), "IDENTITY_UNCONFIRMED"),
                                  (dict(terminal_id="other"), "CALLER_IDENTITY_MISMATCH")):
            with self.subTest(expected=expected), patch.dict(self.agents[0], changed):
                result = self.caller()
                self.assertEqual((result["rc"], result["registration"]), (4, expected))
        with patch.dict(os.environ, CODEX_THREAD_ID="another"):
            self.assertEqual(self.caller()["registration"], "CALLER_IDENTITY_MISMATCH")
        self.agents.append(dict(pane_id="w1:p2", name="alpha"))
        self.assertEqual(self.caller()["registration"], "AMBIGUOUS_NAME")
        self.agents.clear()
        self.assertEqual(self.caller()["registration"], "PANE_UNRECOGNIZED")

    def test_two_incomplete_or_ambiguous_rows_cannot_verify_identity(self):
        self.caller_fixture()
        for changed in (dict(agent=None), dict(revision=None), dict(launch_pending=True), dict(terminal_id="bad id"),
                        dict(agent_session=dict(kind="id", value="native-fixture", agent="other"))):
            with patch.dict(self.agents[0], changed), patch.dict(self.panes[0], changed):
                self.assertEqual(self.caller()["registration"], "IDENTITY_UNCONFIRMED")
        with patch.dict(os.environ):
            os.environ.pop("CODEX_THREAD_ID")
            self.assertEqual(self.caller()["registration"], "CALLER_IDENTITY_MISMATCH")
        self.panes[1]["terminal_id"] = "term_1"
        self.assertEqual(self.caller()["registration"], "IDENTITY_UNCONFIRMED")

    def test_failures_are_independent_and_output_is_private(self):
        self.caller_fixture()
        self.lock.unlink()
        self.probe.side_effect = [PermissionError("private-text"), subprocess.TimeoutExpired(["private-text"], 3)]
        with patch.object(roster, "resolve_endpoint", side_effect=EndpointError("CONNECTION_REFUSED")):
            result = self.caller()
        self.assertEqual(result["rc"], 3)
        self.assertEqual({k: v["status"] for k, v in result["checks"].items()},
                         dict(herdr="CONNECTION_REFUSED", cmux="CALLER_ACCESS_DENIED", ps="TIMEOUT", disk="LOCK_MISSING"))
        self.assertNotIn("private-text", json.dumps(result))
        self.assertFalse(self.lock.exists())

    def test_failed_herdr_list_does_not_imply_the_peer_is_offline(self):
        self.caller_fixture()
        def denied(argv, **kwargs):
            if argv[-2:] == ["agent", "list"]:
                return subprocess.CompletedProcess(argv, 1, "", "private-text Operation not permitted")
            return self.runner(argv, **kwargs)
        result = roster.doctor("demo", caller=True, runner=denied, herdr_bin="herdr")
        self.assertEqual(result["checks"]["herdr"]["status"], "CALLER_ACCESS_DENIED")
        self.assertEqual(result["registration"], "UNKNOWN")
        self.assertNotIn("private-text", json.dumps(result))

    def test_duplicate_json_keys_cannot_hide_a_different_name_or_caller(self):
        self.caller_fixture()
        def duplicate(argv, **kwargs):
            response = self.runner(argv, **kwargs)
            response.stdout = response.stdout.replace('"name": "alpha"', '"name":"other","name":"alpha"')
            return response
        self.probe.side_effect = [b'{"caller":{},"caller":{}}', b"1"]
        result = roster.doctor("demo", caller=True, runner=duplicate, herdr_bin="herdr")
        self.assertEqual(result["registration"], "UNKNOWN")
        for check in ("herdr", "cmux"):
            self.assertEqual(result["checks"][check]["status"], "DUPLICATE_KEY")

    def test_cmux_requires_matching_terminal_uuids_and_valid_refs(self):
        self.caller_fixture()
        caller = self.cmux["caller"]
        for changed in (dict(workspace_ref="?"), dict(surface_ref="-"), dict(surface_type="browser"),
                        dict(is_browser_surface=True), dict(surface_id=caller["workspace_id"]),
                        dict(workspace_id=caller["surface_id"]), dict(workspace_id="invalid")):
            with self.subTest(changed=changed), patch.dict(caller, changed):
                self.assertEqual(self.caller()["rc"], 3)
        with patch.dict(os.environ, CMUX_WORKSPACE_ID=""):
            self.assertEqual(self.caller()["checks"]["cmux"]["status"], "CALLER_UNBOUND")

    def test_focused_window_and_wrong_pid_do_not_pass(self):
        self.caller_fixture()
        self.cmux["focused"] = self.cmux.pop("caller")
        self.ps = b"11"
        result = self.caller()
        self.assertEqual(result["checks"]["cmux"]["status"], "CALLER_UNBOUND")
        self.assertEqual(result["checks"]["ps"]["status"], "INVALID_RESPONSE")

    def test_lock_busy_missing_permissions_and_links_are_distinct(self):
        self.caller_fixture()
        with self.lock.open("rb") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.caller()["checks"]["disk"]["status"], "LOCK_BUSY")
        with patch.object(roster.os, "open", side_effect=PermissionError()):
            self.assertEqual(self.caller()["checks"]["disk"]["status"], "CALLER_ACCESS_DENIED")
        actual = self.lock.rename(self.lock.with_name("other"))
        self.lock.symlink_to(actual)
        self.assertEqual(self.caller()["checks"]["disk"]["status"], "INVALID_LOCK")
        self.assertEqual(actual.read_bytes(), b"keep")

    def test_caller_cli_exit_code_and_name_preview_are_explicit(self):
        self.caller_fixture()
        self.agents[0]["name"] = None
        preview = self.caller()
        with patch.object(roster, "doctor", return_value=preview) as doctor, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(roster.main(["doctor", "--session", "demo", "--caller", "--json"]), 4)
            doctor.assert_called_once_with("demo", caller=True)
        with patch("herdr_registry.ensure_caller_name", return_value={"ok": True}) as ensure, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(roster.main(["reconcile", "--session", "demo", "--ensure-caller-name", "alpha"]), 0)
            self.assertEqual(ensure.call_args.args, ("demo", "w1:p0", "alpha"))
            self.assertFalse(ensure.call_args.kwargs["apply"])

    def test_low_disk_keeps_diagnostics_without_screen_or_mutation(self):
        with patch("builtins.open", side_effect=AssertionError("unexpected file")):
            result = self.inspect()
        self.assertEqual(result["available_bytes"], 1)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["protocol"], 22)
        self.assertEqual(result["server_version"], "0.9.5")
        self.assertEqual(result["roster_status"], "ROSTER_UNINITIALIZED")
        self.assertEqual(result["unrecognized_panes"], [dict(pane_id="w1:p1", foreground_kind="agy",
                                                           reason="AGENT_UNRECOGNIZED_BY_HERDR")])
        self.assertNotIn("private-text", json.dumps(result))
        self.assertTrue(result["read_only"])
        self.assertFalse(result["input_sent"])
        self.assertEqual(len(self.calls), 5)

    def test_missing_registration_name_and_shell(self):
        self.info["w1:p1"] = "bash"
        self.assertEqual(self.inspect()["roster_status"], "OK")
        self.agents[0]["name"] = None
        self.assertEqual(self.inspect()["roster_status"], "ROSTER_UNINITIALIZED")

    def test_duplicates_and_wrong_snapshot_refused(self):
        self.agents.append(self.agents[0])
        self.assertEqual(self.inspect()["errors"], ["TARGET_NOT_UNIQUE"])
        self.agents[-1] = {"pane_id": "w1:p4"}
        self.assertEqual(self.inspect()["errors"], ["INCONSISTENT_SNAPSHOT"])

    def test_changed_endpoint_cancels_before_read(self):
        with patch("herdr_endpoint._socket_identity", side_effect=[(1, 2), (1, 3)]):
            self.assertEqual(self.inspect()["errors"], ["SERVER_CHANGED"])
        self.assertEqual(self.calls, [("status", "--json")])

    def test_partial_result_includes_disk_and_has_distinct_exit(self):
        output = io.StringIO()
        with patch.object(roster, "resolve_endpoint", side_effect=EndpointError("SOCKET_MISSING")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(roster.main(["doctor", "--session", "demo", "--json"]), 3)
        result = json.loads(output.getvalue())
        self.assertEqual(result["errors"], ["SOCKET_MISSING"])
        self.assertIsNone(result["protocol"])
        self.assertEqual(result["swap_used_bytes"], 2048)

    def test_registry_cli_preview_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private" / "roster-registry.json"
            for mode in ([], ["--dry-run"]):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    rc = roster.main(["reconcile", "--session", "demo", "--json", "--registry", str(path), *mode])
                self.assertEqual(rc, 3)
                self.assertEqual(json.loads(output.getvalue())["errors"], ["REGISTRY_MISSING"])
                self.assertFalse(path.parent.exists())

    def test_registry_cli_demands_explicit_choices(self):
        for args in (["--apply", "--dry-run"], ["--exclusive"], ["--registry", "relative"], ["--app"]):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                roster.main(["reconcile", "--session", "demo", *args])

    def test_explicit_write_dispatch(self):
        with patch("herdr_registry.reconcile", return_value={"ok": True}) as apply, \
                patch("herdr_registry.record_registry", return_value={"ok": True}) as record, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(roster.main(["reconcile", "--session", "demo", "--apply", "--exclusive"]), 0)
            self.assertEqual(roster.main(["record-registry", "--session", "demo", "--pane", "w1:p1"]), 0)
        self.assertTrue(apply.call_args.kwargs["exclusive"] and apply.call_args.kwargs["apply"])
        self.assertEqual(record.call_args.args, ("demo", ["w1:p1"]))


if __name__ == "__main__":
    unittest.main()
