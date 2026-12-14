"""Offline registry and recovery tests using a temporary private directory."""
from copy import deepcopy
import contextlib
import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import herdr_registry as registry
from herdr_endpoint import Endpoint


class Session:
    def __init__(self, root):
        self.endpoint = Endpoint("demo", str(root / "herdr.sock"), 3, 7, 22, "0.9.5",
                                 ["herdr", "--session", "demo"], {}, {})
        self.rows = {"pane": [], "agent": []}
        self.renames = []
        self.hook = None
        for i in (1, 2):
            identity = dict(pane_id=f"w1:p{i}", terminal_id=f"term_{i}", revision=7, agent="codex",
                            agent_session=dict(kind="id", agent="codex", value=f"sid-{i}"),
                            tokens={"unrelated": "omit-me"}, terminal_title="private text")
            self.rows["pane"].append(dict(identity, label=f"[T1·LU|p{i}] DEV · Task {i}"))
            self.rows["agent"].append(dict(identity, name=f"t1-dev{i}"))

    def __call__(self, argv, **opts):
        assert argv[:3] == self.endpoint.prefix
        kind, command, *args = argv[3:]
        if self.hook:
            self.hook(kind, command, args)
        if command == "list":
            payload = {kind + "s": self.rows[kind]}
        else:
            assert command == "rename"
            self.renames.append(argv[3:])
            pid, value = args
            target = next(row for row in self.rows[kind] if row["pane_id"] == pid)
            key = "label" if kind == "pane" else "name"
            assert not target.get(key)
            target[key] = value
            payload = {kind: target}
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": payload}), "")


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "private" / "roster-registry.json"
        self.live = Session(self.root)
        self.pane = self.live.rows["pane"][0]
        self.agent = self.live.rows["agent"][0]
        self.patches = [patch.object(registry, "resolve_endpoint", return_value=self.live.endpoint),
                        patch.object(Endpoint, "verify"), patch.object(Path, "home", return_value=self.root),
                        patch.object(registry.os, "statvfs", return_value=SimpleNamespace(f_bavail=25_000_000_000,
                                                                                          f_frsize=1))]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.kw = dict(registry_path=self.path, runner=self.live)

    def record(self, panes=("w1:p1",)):
        return registry.record_registry("demo", panes, **self.kw)

    def seed(self, panes=("w1:p1",)):
        result = self.record(panes)
        self.assertTrue(result["ok"], result)
        self.assertFalse(self.live.renames)
        self.agent.pop("name")
        self.pane.pop("label")
        return self.path.read_bytes()

    def reconcile(self, apply=False, exclusive=None):
        return registry.reconcile("demo", apply=apply, exclusive=apply if exclusive is None else exclusive, **self.kw)

    def test_registry_schema_and_data_minimization(self):
        raw = self.seed()
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        self.assertNotIn(b"private text", raw)
        self.assertNotIn(b"omit-me", raw)
        data = json.loads(raw)
        self.assertEqual(data["schema_version"], 1)
        entry, = data["entries"]
        self.assertEqual(entry["agent_name"], "t1-dev1")
        self.assertEqual(entry["native_session_id"], "sid-1")
        self.assertEqual(entry["endpoint"]["inode"], 7)
        self.assertFalse(entry["stale"])

    def test_previews_are_read_only_even_when_registry_absent(self):
        self.assertEqual(self.reconcile()["errors"], ["REGISTRY_MISSING"])
        self.assertFalse(self.path.parent.exists())
        raw = self.seed()
        timestamp = self.path.stat().st_mtime_ns
        with patch.object(registry, "_capacity", side_effect=AssertionError), \
                patch.object(registry, "_locked", side_effect=AssertionError):
            result = self.reconcile()
        self.assertTrue(result["ok"] and result["read_only"])
        self.assertFalse(result["input_sent"])
        self.assertEqual([op["field"] for op in result["planned"]], ["pane_label", "agent_name"])
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(timestamp, self.path.stat().st_mtime_ns)
        self.assertFalse(self.live.renames)

    def test_apply_requires_explicit_window_and_is_idempotent(self):
        self.seed()
        denied = self.reconcile(True, False)
        self.assertEqual(denied["errors"], ["EXCLUSIVE_WINDOW_REQUIRED"])
        self.assertEqual(len(denied["planned"]), 2)
        self.assertFalse(self.live.renames)
        applied = self.reconcile(True)
        self.assertTrue(applied["ok"], applied)
        self.assertTrue(applied["registry_written"])
        self.assertEqual(applied["planned"], applied["completed"])
        self.assertEqual(self.agent["name"], "t1-dev1")
        self.assertEqual(self.pane["label"], "[T1·LU|p1] DEV · Task 1")
        data = json.loads(self.path.read_bytes())
        self.assertEqual(data["entries"][0]["revision"], 7)
        timestamp = self.path.stat().st_mtime_ns
        again = self.reconcile(True)
        self.assertTrue(again["ok"])
        self.assertEqual(again["planned"], [])
        self.assertFalse(again["registry_written"])
        self.assertEqual(again["unchanged"], ["w1:p1"])
        self.assertEqual(self.path.stat().st_mtime_ns, timestamp)
        self.assertEqual(len(self.live.renames), 2)

    def test_single_missing_field_does_not_touch_the_other(self):
        self.seed()
        self.agent["name"] = "t1-dev1"
        self.assertTrue(self.reconcile(True)["ok"])
        self.assertEqual([cmd[0] for cmd in self.live.renames], ["pane"])

    def test_low_space_refuses_registration_and_recovery(self):
        low = SimpleNamespace(f_bavail=registry.FLOOR_BYTES + registry.WRITE_PEAK - 1, f_frsize=1)
        with patch.object(registry.os, "statvfs", return_value=low):
            self.assertEqual(self.record()["errors"], ["LOW_SPACE"])
            self.assertFalse(self.path.parent.exists())
        raw = self.seed()
        with patch.object(registry.os, "statvfs", return_value=low):
            self.assertTrue(self.reconcile()["ok"])
            self.assertEqual(self.reconcile(True)["errors"], ["LOW_SPACE"])
        self.assertFalse(self.live.renames)
        self.assertEqual(self.path.read_bytes(), raw)

    def test_capacity_subtracts_active_reservations_only(self):
        path = self.root / ".local/state/agent-goal-disk/write-test.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"peak_bytes": 5000000000}')
        with path.open() as fh:
            registry.fcntl.flock(fh, registry.fcntl.LOCK_EX)
            self.assertEqual(self.record()["errors"], ["LOW_SPACE"])
        self.assertTrue(self.record()["ok"])
        self.assertTrue(path.exists())

    def test_no_registration_from_unsupported_identity_or_unnamed_panes(self):
        for key, value in [("name", ""), ("name", "Upper"), ("terminal_id", ""), ("revision", True),
                           ("agent_session", None), ("agent_session", {"kind": "path", "value": "id"})]:
            with self.subTest(key=key), patch.dict(self.agent, {key: value}):
                self.assertFalse(self.record()["ok"])
        for label in ("", "  ", "[T2·LU|p2] Wrong", "[T2·LU|p1] Bad\nname"):
            with self.subTest(label=label), patch.dict(self.pane, label=label):
                self.assertFalse(self.record()["ok"])
        self.assertFalse(self.path.exists())

    def test_registry_integrity_checks(self):
        raw = self.seed()
        for field, value in (("stale", True), ("recorded_at", "yesterday"), ("extra", "x"),
                             ("schema_version", 2), ("schema_version", True)):
            with self.subTest(field=field):
                self.path.write_text(json.dumps({**json.loads(raw), field: value}))
                self.assertFalse(self.reconcile(True)["ok"])
        for field, value in (("stale", True), ("source", "unverified"), ("revision", "7"),
                             ("agent_name", "BAD"), ("last_verified_at", None)):
            data = json.loads(raw)
            data["entries"][0][field] = value
            self.path.write_text(json.dumps(data))
            self.assertFalse(self.reconcile(True)["ok"])
        self.path.write_text('{"stale": false, "stale": true}')
        self.assertEqual(self.reconcile(True)["errors"], ["DUPLICATE_KEY"])
        self.assertFalse(self.live.renames)

    def test_weak_permissions_or_symlinks_are_rejected(self):
        self.seed()
        self.path.chmod(0o644)
        self.assertEqual(self.reconcile(True)["errors"], ["REGISTRY_PERMISSIONS"])
        other = self.path.with_name("other")
        self.path.rename(other)
        self.path.symlink_to(other)
        self.assertFalse(self.reconcile(True)["ok"])
        self.assertFalse(self.live.renames)

    def test_five_exact_matches_and_revision(self):
        raw = self.seed()
        for field, value in (("session", "other"), ("pane_id", "w1:p3"), ("terminal_id", "term_3"),
                             ("native_session_id", "sid-3"), ("revision", 9), ("expected_cli", "claude")):
            data = json.loads(raw)
            entry = data["entries"][0]
            entry[field] = value
            if field == "pane_id":
                entry["pane_label"] = "[T1·LU|p3] DEV"
            self.path.write_text(json.dumps(data))
            with self.subTest(field=field):
                self.assertFalse(self.reconcile(True)["ok"])
        for field, value in (("inode", 9), ("device", 0), ("socket", "/elsewhere")):
            data = json.loads(raw)
            data["entries"][0]["endpoint"][field] = value
            self.path.write_text(json.dumps(data))
            self.assertEqual(self.reconcile(True)["errors"], ["SERVER_CHANGED"])
        self.path.write_bytes(raw)
        for target, field, value in ((self.agent, "name", "different"), (self.pane, "label", "existing"),
                                     (self.live.rows["agent"][1], "name", "t1-dev1"),
                                     (self.live.rows["pane"][1], "label", "[T1·LU|p1] DEV · Task 1")):
            with patch.dict(target, {field: value}):
                self.assertFalse(self.reconcile(True)["ok"])
        self.assertFalse(self.live.renames)

    def test_missing_or_duplicate_raw_candidates_are_never_collapsed(self):
        self.seed()
        for kind in ("agent", "pane"):
            group = self.live.rows[kind]
            for invalid in (group[1:], [*group, deepcopy(group[0])], [*group, dict(group[0], pane_id="w1:p3")]):
                with patch.dict(self.live.rows, {kind: invalid}):
                    self.assertFalse(self.reconcile(True)["ok"])
        self.assertFalse(self.live.renames)

    def test_batch_stops_before_first_change_on_a_late_conflict(self):
        self.seed(["w1:p1", "w1:p2"])
        self.live.rows["agent"][1]["name"] = "occupied"
        self.assertEqual(self.reconcile(True)["errors"], ["LABEL_CONFLICT"])
        self.assertFalse(self.live.renames)

    def test_drift_during_preflight_prevents_writes(self):
        self.seed()
        calls = 0

        def drift(kind, cmd, args):
            nonlocal calls
            calls += 1
            if calls == 3:
                self.agent["name"] = "another"

        self.live.hook = drift
        self.assertFalse(self.reconcile(True)["ok"])
        self.assertFalse(self.live.renames)

    def test_partial_failure_is_reported_without_retry_or_revert(self):
        original = self.seed()

        def fail(kind, cmd, args):
            if (kind, cmd) == ("agent", "rename"):
                raise subprocess.TimeoutExpired(args, 8)

        self.live.hook = fail
        report = self.reconcile(True)
        self.assertFalse(report["ok"])
        self.assertEqual([op["field"] for op in report["completed"]], ["pane_label"])
        self.assertEqual(report["unconfirmed"]["field"], "agent_name")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(len(self.live.renames), 1)
        self.assertEqual([op["field"] for op in self.reconcile()["planned"]], ["agent_name"])

    def test_rename_reply_revision_jump_is_never_adopted(self):
        original = self.seed()

        def drift(kind, cmd, args):
            if cmd == "rename":
                self.agent["revision"] = self.pane["revision"] = 8

        self.live.hook = drift
        self.assertEqual(self.reconcile(True)["errors"], ["RENAME_UNCONFIRMED"])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(len(self.live.renames), 1)

    def test_unexpected_post_rename_revision_stops_without_adopting_it(self):
        original = self.seed()

        def drift(kind, cmd, args):
            if self.live.renames:
                self.agent["revision"] = self.pane["revision"] = 99

        self.live.hook = drift
        report = self.reconcile(True)
        self.assertFalse(report["ok"])
        self.assertEqual(len(self.live.renames), 1)
        self.assertEqual(report["completed"], [])
        self.assertEqual(self.path.read_bytes(), original)

    def test_busy_endpoint_or_registry_never_overwrites(self):
        self.seed()
        for folder in (self.root, self.path.parent):
            with registry._locked(folder):
                self.assertEqual(self.reconcile(True)["errors"], ["WRITER_BUSY"])
        self.assertFalse(self.live.renames)

    def test_replace_failure_preserves_previous_registry_and_removes_temp(self):
        raw = self.seed()
        with patch.object(registry.os, "replace", side_effect=OSError):
            self.assertFalse(self.record(["w1:p2"])["ok"])
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_cli_round_trip_keeps_dry_run_as_default(self):
        import herdr_roster

        def cli(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = herdr_roster.main([*args, "--session", "demo", "--registry", str(self.path), "--json"])
            self.assertEqual(code, 0, out.getvalue())
            return json.loads(out.getvalue())

        with patch.object(registry, "read_bounded", side_effect=lambda argv, **kw: self.live(argv).stdout.encode()):
            self.assertTrue(cli("record-registry", "--pane", "w1:p1")["registry_written"])
            self.agent.pop("name")
            self.assertTrue(cli("reconcile")["read_only"])
            self.assertFalse(self.live.renames)
            applied = cli("reconcile", "--apply", "--exclusive")
            self.assertEqual(len(applied["completed"]), 1)
            self.assertEqual(cli("reconcile", "--dry-run")["planned"], [])


if __name__ == "__main__":
    unittest.main()
