"""Offline diagnostics and public CLI contracts, with no running Herdr."""
import contextlib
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
