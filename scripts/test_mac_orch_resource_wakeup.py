#!/usr/bin/env python3
"""Offline unit and integration tests for v0.6.0 unified resource broker, adapters, reaper, and wakeup."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import unittest
from unittest.mock import patch
import uuid

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import mac_orch  # noqa: E402
from resource_broker import Broker, ResourceBusy, os_lock, resolve_default_herdr_bin  # noqa: E402
from orch.resource_adapters import (  # noqa: E402
    ResourceAdapterRegistry,
    default_resource_Specs,
    probe_rstudio_clauder,
    probe_stata_workbench,
    probe_tcp_port,
    probe_word_zotero,
)


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class ResourceAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_default_resource_specs_isolate_non_global_word_lock(self):
        specs = default_resource_Specs(broker_root=self.root)
        names = [s["name"] for s in specs]
        self.assertEqual(
            names,
            ["stata-workbench:17485", "rstudio-clauder:default", "word-zotero", "powerpoint"],
        )
        word_spec = next(s for s in specs if s["name"] == "word-zotero")
        self.assertEqual(word_spec["external_locks"], [str(self.root / "word-automation.lock")])

    def test_stata_workbench_probe_via_verified_script_and_closed_port(self):
        repo = self.root / "stata-repo"
        tools = repo / "tools"
        tools.mkdir(parents=True)
        verified = tools / "verified_workbench.py"

        verified.write_text(
            'import json\nprint(json.dumps({"state": "BUSY", "busy": True}))\n',
            encoding="utf-8",
        )
        busy_obs = probe_stata_workbench(17485, stata_workbench_repo=repo)
        self.assertEqual(busy_obs["state"], "BUSY")
        self.assertFalse(busy_obs["idle"])
        self.assertFalse(busy_obs["safe_to_reclaim"])

        verified.write_text(
            'import json\nprint(json.dumps({"state": "IDLE", "busy": False}))\n',
            encoding="utf-8",
        )
        idle_obs = probe_stata_workbench(17485, stata_workbench_repo=repo)
        self.assertEqual(idle_obs["state"], "IDLE")
        self.assertTrue(idle_obs["idle"])
        self.assertTrue(idle_obs["safe_to_reclaim"])

        # Ephemeral unbound port without STATA_WORKBENCH_REPO reports IDLE without launching anything.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            free_port = s.getsockname()[1]
        closed_obs = probe_stata_workbench(free_port, stata_workbench_repo="")
        self.assertEqual(closed_obs["state"], "IDLE")
        self.assertTrue(closed_obs["safe_to_reclaim"])

    def test_stata_workbench_http_loopback_probe_busy_vs_idle(self):
        state_holder = {"busy": True}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = json.dumps({"busy": state_holder["busy"]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, fmt, *args):
                return

        try:
            server = HTTPServer(("127.0.0.1", 0), Handler)
        except PermissionError:
            self.skipTest("Loopback bind unavailable in restricted sandbox")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        busy_res = probe_stata_workbench(port, stata_workbench_repo="")
        self.assertEqual(busy_res["state"], "BUSY")
        self.assertFalse(busy_res["safe_to_reclaim"])

        state_holder["busy"] = False
        idle_res = probe_stata_workbench(port, stata_workbench_repo="")
        self.assertEqual(idle_res["state"], "IDLE")
        self.assertTrue(idle_res["safe_to_reclaim"])

    def test_rstudio_clauder_allows_async_jobs_while_blocking_foreground_sync(self):
        clauder_dir = self.root / "clauder"
        clauder_dir.mkdir()
        session_json = clauder_dir / "default.json"

        # Registered async background job_ids with idle foreground console -> IDLE / safe_to_reclaim
        session_json.write_text(
            json.dumps({
                "foreground_busy": False,
                "console_state": "IDLE",
                "async_job_ids": ["job-cma-m0", "job-cma-m1"],
            }),
            encoding="utf-8",
        )
        obs_async = probe_rstudio_clauder("default", state_dir=clauder_dir)
        self.assertEqual(obs_async["state"], "IDLE")
        self.assertTrue(obs_async["safe_to_reclaim"])
        self.assertEqual(obs_async["reason"], "IDLE_WITH_ASYNC_JOBS")
        self.assertEqual(obs_async["details"]["async_job_ids"], ["job-cma-m0", "job-cma-m1"])

        # Foreground synchronous console active -> BUSY
        session_json.write_text(
            json.dumps({
                "foreground_busy": True,
                "foreground_pid": os.getpid(),
                "async_job_ids": ["job-cma-m0"],
            }),
            encoding="utf-8",
        )
        obs_fg = probe_rstudio_clauder("default", state_dir=clauder_dir)
        self.assertEqual(obs_fg["state"], "BUSY")
        self.assertFalse(obs_fg["safe_to_reclaim"])

        # Held session lock -> BUSY
        session_lock = clauder_dir / "default.lock"
        with os_lock(session_lock):
            obs_locked = probe_rstudio_clauder("default", state_dir=clauder_dir)
            self.assertEqual(obs_locked["state"], "BUSY")
            self.assertFalse(obs_locked["safe_to_reclaim"])

    def test_word_zotero_probe_lock_pending_and_open_document_boundary_cases(self):
        lock_file = self.root / "word-automation.lock"
        with os_lock(lock_file):
            locked_obs = probe_word_zotero(word_lock_path=lock_file)
            self.assertEqual(locked_obs["state"], "BUSY")
            self.assertFalse(locked_obs["safe_to_reclaim"])

        pending_file = self.root / "word-automation.pending.json"
        pending_file.write_text('{"in_flight": true}\n', encoding="utf-8")
        pending_obs = probe_word_zotero(word_lock_path=lock_file)
        self.assertEqual(pending_obs["state"], "BUSY")
        pending_file.unlink()

        def fake_runner_not_running(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", "")

        idle_obs = probe_word_zotero(word_lock_path=lock_file, runner=fake_runner_not_running)
        self.assertEqual(idle_obs["state"], "IDLE")
        self.assertTrue(idle_obs["safe_to_reclaim"])

        def fake_runner_open_doc(argv, **kwargs):
            if "pgrep" in argv[0]:
                return subprocess.CompletedProcess(argv, 0, "42424\n", "")
            return subprocess.CompletedProcess(argv, 0, "p42424\nn/Users/test/chapter4_draft.docx\n", "")

        if Path("/usr/sbin/lsof").is_file():
            open_doc_obs = probe_word_zotero(word_lock_path=lock_file, runner=fake_runner_open_doc)
            self.assertEqual(open_doc_obs["state"], "BUSY")
            self.assertFalse(open_doc_obs["safe_to_reclaim"])

    def test_tcp_port_probe_bindable_vs_bound(self):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
        except PermissionError:
            self.skipTest("Loopback bind unavailable in restricted sandbox")
        try:
            port = sock.getsockname()[1]
            bound_obs = probe_tcp_port(port)
            self.assertEqual(bound_obs["state"], "BUSY")
            self.assertFalse(bound_obs["bindable"])
        finally:
            sock.close()

        free_obs = probe_tcp_port(port)
        self.assertEqual(free_obs["state"], "IDLE")
        self.assertTrue(free_obs["bindable"])


class BrokerWakeupAndReaperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.broker_root = self.root / "resources"
        self.b = Broker(self.broker_root)
        self.addCleanup(self.b.db.close)

        self.herdr_log = self.root / "herdr_calls.jsonl"
        self.draft_state_file = self.root / "draft_state.txt"
        self.draft_state_file.write_text("empty\n", encoding="utf-8")
        self.pane_status_file = self.root / "pane_status.json"
        self.pane_status_file.write_text(
            json.dumps({"result": {"panes": [
                {"pane_id": "w1:p1", "agent_status": "idle"},
                {"pane_id": "w1:p2", "agent_status": "idle"},
                {"pane_id": "w1:p3", "agent_status": "idle"},
            ]}}),
            encoding="utf-8",
        )

        self.mock_roster = _write_executable(
            self.root / "mock-herdr-roster",
            f"""#!{sys.executable}
import json, pathlib, sys
log_path = pathlib.Path({repr(str(self.herdr_log))})
state = pathlib.Path({repr(str(self.draft_state_file))}).read_text().strip()
with log_path.open("a", encoding="utf-8") as f:
    f.write(json.dumps({{"tool": "herdr-roster", "argv": sys.argv[1:], "compose_state": state}}) + "\\n")
print(json.dumps({{"compose_state": state}}))
sys.exit(0 if state == "empty" else (2 if state == "draft" else 3))
""",
        )

        self.mock_herdr = _write_executable(
            self.root / "mock-herdr",
            f"""#!{sys.executable}
import json, pathlib, sys
log_path = pathlib.Path({repr(str(self.herdr_log))})
args = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as f:
    f.write(json.dumps({{"tool": "herdr", "argv": args}}) + "\\n")
if "pane" in args and "list" in args:
    print(pathlib.Path({repr(str(self.pane_status_file))}).read_text())
    sys.exit(0)
print(json.dumps({{"ok": True}}))
sys.exit(0)
""",
        )

    def _read_calls(self):
        if not self.herdr_log.exists():
            return []
        return [json.loads(line) for line in self.herdr_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_register_standard_resources_idempotent(self):
        first = self.b.register_standard_resources(extra_ports=[18120])
        self.assertEqual(len(first), 5)
        self.assertTrue(all(not item["already_present"] for item in first))

        second = self.b.register_standard_resources(extra_ports=[18120])
        self.assertEqual(len(second), 5)
        self.assertTrue(all(item["already_present"] for item in second))

    def test_contention_queue_positions_and_heartbeat_without_crash(self):
        self.b.register_standard_resources()
        t0 = 1_700_000_000.0

        slice_a = self.b.acquire_or_enqueue(
            "slice-a",
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            "stata-workbench:17485",
            herdr_session="sess-empirical",
            pane_id="w1:p1",
            agent_name="stata-a",
            holder_pid=os.getpid(),
            ttl_seconds=600.0,
            now=t0,
        )
        self.assertEqual(slice_a["status"], "ACTIVE")
        self.assertTrue(slice_a["granted"])
        self.assertFalse(slice_a["queued"])
        self.assertEqual(slice_a["position"], 0)
        self.assertIsNotNone(slice_a["token"])
        self.assertEqual(slice_a["heartbeat_at"], t0)

        slice_b = self.b.acquire_or_enqueue(
            "slice-b",
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            "stata-workbench:17485",
            herdr_session="sess-empirical",
            pane_id="w1:p2",
            agent_name="stata-b",
            ttl_seconds=600.0,
            now=t0 + 12.5,
        )
        self.assertEqual(slice_b["status"], "WAITING")
        self.assertFalse(slice_b["granted"])
        self.assertTrue(slice_b["queued"])
        self.assertEqual(slice_b["position"], 1)
        self.assertEqual(slice_b["holder_task_id"], "slice-a")
        self.assertEqual(slice_b["holder_pane_id"], "w1:p1")
        self.assertAlmostEqual(slice_b["held_seconds"], 12.5, places=2)

        slice_c = self.b.acquire_or_enqueue(
            "slice-c",
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            "stata-workbench:17485",
            herdr_session="sess-empirical",
            pane_id="w1:p3",
            agent_name="stata-c",
            ttl_seconds=600.0,
            now=t0 + 20.0,
        )
        self.assertEqual(slice_c["status"], "WAITING")
        self.assertEqual(slice_c["position"], 2)

        # Heartbeat refreshes timestamp and rejects mismatch_fixture token.
        hb = self.b.heartbeat(slice_a["id"], token=slice_a["token"], now=t0 + 50.0)
        self.assertEqual(hb["heartbeat_at"], t0 + 50.0)
        self.assertEqual(hb["expires"], t0 + 650.0)
        with self.assertRaisesRegex(ResourceBusy, "LEASE_OWNER_MISMATCH"):
            self.b.heartbeat(slice_a["id"], token="mismatch-fixture-token", now=t0 + 55.0)

        snap = self.b.list_locks_snapshot(now=t0 + 60.0)
        self.assertEqual(snap["active_count"], 1)
        self.assertEqual(snap["waiting_count"], 2)
        stata_snap = snap["resources"]["stata-workbench:17485"]
        self.assertEqual(stata_snap["active"]["task_id"], "slice-a")
        self.assertEqual(stata_snap["waiting_count"], 2)
        self.assertEqual([w["task_id"] for w in stata_snap["waiting"]], ["slice-b", "slice-c"])

    def test_dead_pid_reclaim_promotes_waiting_and_sends_lease_granted_prompt(self):
        self.b.register_standard_resources()
        # Spawn a real short-lived subprocess so its PID is guaranteed dead after wait().
        short_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        short_proc.wait(timeout=5)
        dead_pid = short_proc.pid

        t0 = 1_700_000_000.0
        first = self.b.acquire_or_enqueue(
            "slice-dead-holder",
            "",
            "",
            "stata-workbench:17485",
            herdr_session="sess-orch",
            pane_id="w1:p1",
            agent_name="worker-1",
            holder_pid=dead_pid,
            ttl_seconds=900.0,
            now=t0,
        )
        second = self.b.acquire_or_enqueue(
            "slice-queued-waiter",
            "",
            "",
            "stata-workbench:17485",
            herdr_session="sess-orch",
            pane_id="w1:p2",
            agent_name="worker-2",
            holder_pid=os.getpid(),
            ttl_seconds=900.0,
            now=t0 + 5.0,
        )
        self.assertEqual(first["status"], "ACTIVE")
        self.assertEqual(second["status"], "WAITING")

        registry = ResourceAdapterRegistry()
        registry.register_override(
            "stata-workbench:17485",
            lambda r: {"resource": r, "state": "IDLE", "idle": True, "safe_to_reclaim": True, "reason": "SYNTHETIC_IDLE"},
        )
        reap_result = self.b.reclaim_stale_tickets(
            now=t0 + 10.0,
            herdr_bin=str(self.mock_herdr),
            roster_bin=str(self.mock_roster),
            adapter_registry=registry,
        )

        self.assertEqual(len(reap_result["reclaimed"]), 1)
        self.assertEqual(reap_result["reclaimed"][0]["id"], first["id"])
        self.assertEqual(reap_result["reclaimed"][0]["status"], "RECLAIMED_STALE")
        self.assertIn("DEAD_HOLDER_PID", reap_result["reclaimed"][0]["reclaimed_reason"])

        self.assertEqual(len(reap_result["promoted"]), 1)
        promoted = reap_result["promoted"][0]
        self.assertEqual(promoted["id"], second["id"])
        self.assertEqual(promoted["status"], "ACTIVE")
        self.assertTrue(promoted["wakeup"]["woken"])
        self.assertFalse(promoted["wakeup"]["deferred"])

        calls = self._read_calls()
        roster_calls = [c for c in calls if c["tool"] == "herdr-roster"]
        prompt_calls = [c for c in calls if c["tool"] == "herdr" and "prompt" in c["argv"]]
        self.assertEqual(len(roster_calls), 1)
        self.assertEqual(roster_calls[0]["argv"], ["check-draft", "--session", "sess-orch", "--pane", "w1:p2"])
        self.assertEqual(len(prompt_calls), 1)
        self.assertEqual(prompt_calls[0]["argv"][:5], ["--session", "sess-orch", "agent", "prompt", "worker-2"])
        self.assertIn(
            f"[LEASE_GRANTED:stata-workbench:17485 TICKET:{second['id']} TOKEN:{promoted['token']}]",
            prompt_calls[0]["argv"][5],
        )

    def test_composer_draft_defers_wakeup_without_clobbering_input(self):
        self.b.register_standard_resources()
        self.draft_state_file.write_text("draft\n", encoding="utf-8")

        t0 = 1_700_000_000.0
        holder = self.b.acquire_or_enqueue(
            "holder-slice",
            "",
            "",
            "rstudio-clauder:default",
            herdr_session="sess-r",
            pane_id="w1:p1",
            agent_name="r-worker-1",
            holder_pid=os.getpid(),
            now=t0,
        )
        waiter = self.b.acquire_or_enqueue(
            "waiter-with-draft",
            "",
            "",
            "rstudio-clauder:default",
            herdr_session="sess-r",
            pane_id="w1:p2",
            agent_name="r-worker-2",
            holder_pid=os.getpid(),
            now=t0 + 2.0,
        )
        self.assertEqual(waiter["status"], "WAITING")

        res = self.b.release_and_wake(
            holder["id"],
            token=holder["token"],
            release_proof={"summary": "clean synchronous turn"},
            now=t0 + 20.0,
            herdr_bin=str(self.mock_herdr),
            roster_bin=str(self.mock_roster),
        )
        self.assertEqual(res["released"]["status"], "RELEASED")
        self.assertEqual(res["promoted"]["id"], waiter["id"])
        self.assertEqual(res["promoted"]["status"], "ACTIVE")
        self.assertFalse(res["promoted"]["wakeup"]["woken"])
        self.assertTrue(res["promoted"]["wakeup"]["deferred"])
        self.assertEqual(res["promoted"]["wakeup"]["compose_state"], "draft")

        # Zero prompt calls must be dispatched when compose_state == "draft".
        prompt_calls = [c for c in self._read_calls() if c["tool"] == "herdr" and "prompt" in c["argv"]]
        self.assertEqual(prompt_calls, [])

    def test_ttl_reclaim_respects_working_pane_and_busy_adapter_guards(self):
        self.b.register_standard_resources()
        t0 = 1_700_000_000.0
        active = self.b.acquire_or_enqueue(
            "long-stata-run",
            "",
            "",
            "stata-workbench:17485",
            herdr_session="sess-orch",
            pane_id="w1:p1",
            agent_name="stata-runner",
            ttl_seconds=60.0,
            now=t0,
        )

        # Case 1: Herdr pane is actively "working" -> must NOT reclaim even past TTL.
        self.pane_status_file.write_text(
            json.dumps({"result": {"panes": [{"pane_id": "w1:p1", "agent_status": "working"}]}}),
            encoding="utf-8",
        )
        registry = ResourceAdapterRegistry()
        registry.register_override(
            "stata-workbench:17485",
            lambda r: {"resource": r, "state": "IDLE", "idle": True, "safe_to_reclaim": True, "reason": "IDLE"},
        )
        r1 = self.b.reclaim_stale_tickets(
            now=t0 + 120.0,
            herdr_bin=str(self.mock_herdr),
            roster_bin=str(self.mock_roster),
            adapter_registry=registry,
        )
        self.assertEqual(r1["reclaimed"], [])
        self.assertEqual(self.b.get(active["id"])["status"], "ACTIVE")

        # Case 2: Pane is idle, but Stata runtime adapter reports BUSY -> must NOT reclaim.
        self.pane_status_file.write_text(
            json.dumps({"result": {"panes": [{"pane_id": "w1:p1", "agent_status": "idle"}]}}),
            encoding="utf-8",
        )
        registry.register_override(
            "stata-workbench:17485",
            lambda r: {"resource": r, "state": "BUSY", "idle": False, "safe_to_reclaim": False, "reason": "IN_FLIGHT_DO"},
        )
        r2 = self.b.reclaim_stale_tickets(
            now=t0 + 120.0,
            herdr_bin=str(self.mock_herdr),
            roster_bin=str(self.mock_roster),
            adapter_registry=registry,
        )
        self.assertEqual(r2["reclaimed"], [])
        self.assertEqual(self.b.get(active["id"])["status"], "ACTIVE")

        # Case 3: Pane is idle AND adapter confirms IDLE -> safely reclaims!
        registry.register_override(
            "stata-workbench:17485",
            lambda r: {"resource": r, "state": "IDLE", "idle": True, "safe_to_reclaim": True, "reason": "IDLE"},
        )
        r3 = self.b.reclaim_stale_tickets(
            now=t0 + 120.0,
            herdr_bin=str(self.mock_herdr),
            roster_bin=str(self.mock_roster),
            adapter_registry=registry,
        )
        self.assertEqual(len(r3["reclaimed"]), 1)
        self.assertEqual(self.b.get(active["id"])["status"], "RECLAIMED_STALE")

    def test_legacy_schema_migration_inspect_and_manual_unlock(self):
        legacy_dir = self.root / "legacy-db"
        legacy_dir.mkdir()
        db = sqlite3.connect(legacy_dir / "queue.sqlite3")
        try:
            db.executescript("""
                CREATE TABLE resources(name TEXT PRIMARY KEY, external_locks TEXT NOT NULL, release_requirements TEXT NOT NULL DEFAULT '{}');
                CREATE TABLE tickets(id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                  workspace_uuid TEXT NOT NULL, surface_uuid TEXT NOT NULL, resource TEXT NOT NULL,
                  status TEXT NOT NULL, requested REAL NOT NULL, token TEXT, expires REAL, pgid INTEGER,
                  release_proof TEXT, invocations INTEGER NOT NULL DEFAULT 0);
            """)
            lock_path = legacy_dir / "word-automation.lock"
            db.execute(
                "INSERT INTO resources VALUES(?,?,?)",
                ("word-zotero", json.dumps([str(lock_path)]), "{}"),
            )
            db.execute(
                "INSERT INTO tickets VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "legacy-active-1",
                    "legacy-5d-task",
                    str(uuid.uuid4()),
                    str(uuid.uuid4()),
                    "word-zotero",
                    "ACTIVE",
                    1_700_000_000.0,
                    "legacy-tok",
                    1_700_000_600.0,
                    None,
                    None,
                    3,
                ),
            )
            db.execute(
                "INSERT INTO tickets VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "legacy-waiting-2",
                    "legacy-waiting-task",
                    str(uuid.uuid4()),
                    str(uuid.uuid4()),
                    "word-zotero",
                    "WAITING",
                    1_700_000_100.0,
                    None,
                    None,
                    None,
                    None,
                    0,
                ),
            )
            db.commit()
        finally:
            db.close()

        legacy_broker = Broker(legacy_dir)
        self.addCleanup(legacy_broker.db.close)
        registry = ResourceAdapterRegistry()
        registry.register_override(
            "word-zotero",
            lambda r: {"resource": r, "state": "IDLE", "idle": True, "safe_to_reclaim": True, "reason": "SYNTHETIC_WORD_IDLE"},
        )

        inspected = legacy_broker.inspect_locks(now=1_700_432_000.0, adapter_registry=registry)
        self.assertEqual(len(inspected), 1)
        self.assertTrue(inspected[0]["stale_candidate"])
        self.assertEqual(inspected[0]["stale_classification"], "LEGACY_STALE_CANDIDATE")

        cancelled = legacy_broker.cancel_ticket("legacy-waiting-2", reason="ORPHANED_5D_WAITING", now=1_700_432_001.0)
        self.assertEqual(cancelled["status"], "CANCELLED")

        unlocked = legacy_broker.unlock(
            "word-zotero",
            reason="CLEAN_5D_LEGACY_TICKET",
            promote_next=True,
            now=1_700_432_002.0,
            adapter_registry=registry,
        )
        self.assertEqual(unlocked["unlocked"]["status"], "RECLAIMED_STALE")
        self.assertIsNone(unlocked["promoted"])

        snap = legacy_broker.list_locks_snapshot(now=1_700_432_003.0, adapter_registry=registry)
        self.assertEqual(snap["active_count"], 0)
        self.assertEqual(snap["waiting_count"], 0)

    def test_cli_acquire_locks_and_unlock_subcommands(self):
        cli_root = self.root / "cli-resources"
        broker_py = str(SCRIPTS_DIR / "resource_broker.py")

        reg = subprocess.run(
            [sys.executable, "-B", broker_py, "register-standard", "--root", str(cli_root)],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self.assertEqual(len(json.loads(reg.stdout)), 4)

        acq = subprocess.run(
            [
                sys.executable,
                "-B",
                broker_py,
                "acquire",
                "--root",
                str(cli_root),
                "--resource",
                "stata-workbench:17485",
                "--task-id",
                "cli-slice-1",
                "--herdr-session",
                "cli-sess",
                "--pane-id",
                "w1:p1",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        acq_data = json.loads(acq.stdout)
        self.assertEqual(acq_data["status"], "ACTIVE")

        locks = subprocess.run(
            [sys.executable, "-B", broker_py, "locks", "--root", str(cli_root)],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self.assertEqual(json.loads(locks.stdout)["active_count"], 1)

        unl = subprocess.run(
            [
                sys.executable,
                "-B",
                broker_py,
                "unlock",
                "--root",
                str(cli_root),
                "--target",
                "stata-workbench:17485",
                "--force",
                "--reason",
                "CLI_SYNTHETIC_UNLOCK",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self.assertEqual(json.loads(unl.stdout)["unlocked"]["status"], "RECLAIMED_STALE")

    def test_readonly_status_and_locks_preserve_exact_db_sha256_and_schema(self):
        ro_dir = self.root / "ro-legacy"
        ro_dir.mkdir()
        state_dir = self.root / "ro-orch-state"
        db_path = ro_dir / "queue.sqlite3"

        conn = sqlite3.connect(db_path)
        try:
            conn.executescript("""
                CREATE TABLE resources(
                  name TEXT PRIMARY KEY,
                  external_locks TEXT NOT NULL,
                  release_requirements TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE tickets(
                  id TEXT PRIMARY KEY,
                  task_id TEXT NOT NULL,
                  workspace_uuid TEXT NOT NULL,
                  surface_uuid TEXT NOT NULL,
                  resource TEXT NOT NULL,
                  status TEXT NOT NULL,
                  requested REAL NOT NULL,
                  token TEXT,
                  expires REAL,
                  pgid INTEGER,
                  release_proof TEXT,
                  invocations INTEGER NOT NULL DEFAULT 0
                );
            """)
            conn.execute("INSERT INTO resources VALUES(?,?,?)", ("word-zotero", "[]", "{}"))
            conn.execute(
                "INSERT INTO tickets VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "ro-ticket-1",
                    "ro-legacy-task",
                    str(uuid.uuid4()),
                    str(uuid.uuid4()),
                    "word-zotero",
                    "ACTIVE",
                    1_700_000_000.0,
                    "ro-token-1",
                    1_700_000_600.0,
                    None,
                    None,
                    1,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        expected_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
        expected_cols = [
            "id", "task_id", "workspace_uuid", "surface_uuid", "resource",
            "status", "requested", "token", "expires", "pgid", "release_proof", "invocations",
        ]

        ro_broker = Broker(ro_dir, readonly=True)
        try:
            registry = ResourceAdapterRegistry()
            registry.register_override(
                "word-zotero",
                lambda r: {"resource": r, "state": "IDLE", "idle": True, "safe_to_reclaim": True, "reason": "IDLE"},
            )
            inspected = ro_broker.inspect_locks(now=1_700_010_000.0, adapter_registry=registry)
            self.assertEqual(len(inspected), 1)
            self.assertTrue(inspected[0]["stale_candidate"])
            snap = ro_broker.list_locks_snapshot(now=1_700_010_000.0, adapter_registry=registry)
            self.assertEqual(snap["active_count"], 1)
        finally:
            ro_broker.db.close()

        # Verify CLI entrypoints (resource_broker.py locks/inspect-locks + mac_orch.py locks/status)
        isolated_env = dict(os.environ)
        isolated_env["HOME"] = str(self.root)
        isolated_env["MULTI_AGENT_RESOURCE_ROOT"] = str(ro_dir)
        isolated_env["MAC_ORCH_STATE_DIR"] = str(state_dir)

        broker_py = str(SCRIPTS_DIR / "resource_broker.py")
        for subcmd in ("inspect-locks", "locks", "status"):
            res = subprocess.run(
                [sys.executable, "-B", broker_py, subcmd, "--root", str(ro_dir)],
                capture_output=True,
                text=True,
                timeout=10,
                env=isolated_env,
                check=True,
            )
            self.assertTrue(res.stdout.strip())

        buf_out = io.StringIO()
        buf_err = io.StringIO()
        with patch.dict(os.environ, isolated_env, clear=False), patch.object(
            mac_orch, "collect_gateways_parallel", return_value=[]
        ), patch.object(mac_orch, "collect_herdr_sessions_fast", return_value=[]):
            with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                self.assertEqual(
                    mac_orch.main(["--state-dir", str(state_dir), "--broker-root", str(ro_dir), "locks", "--json"]),
                    0,
                )
                self.assertEqual(
                    mac_orch.main(["--state-dir", str(state_dir), "--broker-root", str(ro_dir), "status", "--json"]),
                    0,
                )

        # Zero DDL, zero writes, zero WAL/SHM creation, exact SHA256 preserved!
        self.assertEqual(hashlib.sha256(db_path.read_bytes()).hexdigest(), expected_sha)
        self.assertFalse(Path(str(db_path) + "-wal").exists())
        self.assertFalse(Path(str(db_path) + "-shm").exists())
        verify_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            actual_cols = [r[1] for r in verify_conn.execute("PRAGMA table_info(tickets)").fetchall()]
            res_names = [r[0] for r in verify_conn.execute("SELECT name FROM resources").fetchall()]
        finally:
            verify_conn.close()
        self.assertEqual(actual_cols, expected_cols)
        self.assertEqual(res_names, ["word-zotero"])

    def test_unlock_refuses_live_holder_without_force_or_matching_token(self):
        self.b.register_standard_resources()
        t0 = 1_700_000_000.0
        registry = ResourceAdapterRegistry()
        registry.register_override(
            "stata-workbench:17485",
            lambda r: {"resource": r, "state": "IDLE", "idle": True, "safe_to_reclaim": True, "reason": "IDLE"},
        )
        registry.register_override(
            "rstudio-clauder:default",
            lambda r: {"resource": r, "state": "IDLE", "idle": True, "safe_to_reclaim": True, "reason": "IDLE"},
        )

        # 1. Holder with live PID refuses unforced unlock without matching token
        live_pid_lease = self.b.acquire_or_enqueue(
            "live-pid-task",
            "",
            "",
            "stata-workbench:17485",
            holder_pid=os.getpid(),
            ttl_seconds=600.0,
            now=t0,
        )
        with self.assertRaisesRegex(ResourceBusy, "ACTIVE_HOLDER_ALIVE_USE_FORCE_OR_TOKEN"):
            self.b.unlock("stata-workbench:17485", now=t0 + 10.0, adapter_registry=registry)
        with self.assertRaisesRegex(ResourceBusy, "ACTIVE_HOLDER_ALIVE_USE_FORCE_OR_TOKEN"):
            self.b.unlock(
                "stata-workbench:17485",
                token="mismatch-fixture-token",
                now=t0 + 10.0,
                adapter_registry=registry,
            )
        self.assertEqual(self.b.get(live_pid_lease["id"])["status"], "ACTIVE")

        # Matching token unlocks cleanly without --force!
        by_token = self.b.unlock(
            "stata-workbench:17485",
            token=live_pid_lease["token"],
            reason="OWNER_TOKEN_UNLOCK",
            now=t0 + 15.0,
            adapter_registry=registry,
        )
        self.assertEqual(by_token["unlocked"]["status"], "RECLAIMED_STALE")

        # 2. Holder between operations (holder_pid=None, within real wall-clock TTL) also refuses unforced unlock via mac-orch CLI
        real_now = __import__("time").time()
        between_ops = self.b.acquire_or_enqueue(
            "between-ops-task",
            "",
            "",
            "rstudio-clauder:default",
            holder_pid=None,
            ttl_seconds=900.0,
            now=real_now,
        )
        with self.assertRaisesRegex(ResourceBusy, "ACTIVE_HOLDER_ALIVE_USE_FORCE_OR_TOKEN"):
            self.b.unlock("rstudio-clauder:default", now=real_now + 30.0, adapter_registry=registry)

        out_blocked = io.StringIO()
        with contextlib.redirect_stdout(out_blocked):
            rc_blocked = mac_orch.main([
                "--state-dir", str(self.root / "st"),
                "--broker-root", str(self.broker_root),
                "unlock", "rstudio-clauder:default",
            ])
        self.assertEqual(rc_blocked, 2)
        self.assertIn("ACTIVE_HOLDER_ALIVE_USE_FORCE_OR_TOKEN", out_blocked.getvalue())

        out_token = io.StringIO()
        with contextlib.redirect_stdout(out_token):
            rc_ok = mac_orch.main([
                "--state-dir", str(self.root / "st"),
                "--broker-root", str(self.broker_root),
                "unlock", "rstudio-clauder:default",
                "--token", between_ops["token"],
                "--reason", "CLI_MATCHING_TOKEN",
            ])
        self.assertEqual(rc_ok, 0)
        self.assertEqual(json.loads(out_token.getvalue())["unlocked"]["status"], "RECLAIMED_STALE")

    def test_guarded_herdr_wrapper_preference_and_codex_wakeup_receipt_deferral(self):
        fake_home = self.root / "fake-home"
        guarded_dir = fake_home / ".local" / "bin"
        guarded_dir.mkdir(parents=True)
        guarded_herdr = _write_executable(guarded_dir / "herdr", "#!/bin/sh\nexit 0\n")

        with patch.dict(os.environ, {"HOME": str(fake_home)}, clear=False), patch.object(
            Path, "home", return_value=fake_home
        ):
            os.environ.pop("MAC_ORCH_HERDR_BIN", None)
            os.environ.pop("HERDR_BIN", None)
            self.assertEqual(resolve_default_herdr_bin(), str(guarded_herdr))
            os.environ.pop("MAC_ORCH_ROLLBACK_DIR", None)
            self.assertEqual(
                mac_orch.resolve_rollback_dir(),
                fake_home / ".local/state/multi-agent-collaboration/rollback-v052-20261205",
            )
        with patch.dict(os.environ, {"MAC_ORCH_ROLLBACK_DIR": str(self.root / "custom-rb")}, clear=False):
            self.assertEqual(mac_orch.resolve_rollback_dir(), self.root / "custom-rb")

        # Codex pane wakeup must write receipt JSON and NEVER dispatch herdr agent prompt
        self.b.register_standard_resources()
        self.pane_status_file.write_text(
            json.dumps({
                "result": {
                    "panes": [
                        {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle"},
                        {"pane_id": "w1:p2", "agent": "codex", "agent_status": "idle"},
                    ]
                }
            }),
            encoding="utf-8",
        )

        t0 = 1_700_000_000.0
        holder = self.b.acquire_or_enqueue(
            "claude-holder",
            "",
            "",
            "stata-workbench:17485",
            herdr_session="sess-mixed",
            pane_id="w1:p1",
            agent_name="t1-impl-cc",
            holder_pid=os.getpid(),
            now=t0,
        )
        codex_waiter = self.b.acquire_or_enqueue(
            "codex-waiter",
            "",
            "",
            "stata-workbench:17485",
            herdr_session="sess-mixed",
            pane_id="w1:p2",
            agent_name="t1-impl-cx",
            holder_pid=os.getpid(),
            now=t0 + 3.0,
        )
        self.assertEqual(codex_waiter["status"], "WAITING")

        rel = self.b.release_and_wake(
            holder["id"],
            token=holder["token"],
            now=t0 + 15.0,
            herdr_bin=str(self.mock_herdr),
            roster_bin=str(self.mock_roster),
        )
        promoted = rel["promoted"]
        self.assertEqual(promoted["id"], codex_waiter["id"])
        self.assertEqual(promoted["status"], "ACTIVE")
        wake = promoted["wakeup"]
        self.assertFalse(wake["woken"])
        self.assertTrue(wake["deferred"])
        self.assertEqual(wake["reason"], "CODEX_TUI_WAKE_VIA_RECEIPT_ONLY")

        receipt_file = self.broker_root / "wakeups" / f"{codex_waiter['id']}.json"
        self.assertTrue(receipt_file.is_file())
        receipt_doc = json.loads(receipt_file.read_text(encoding="utf-8"))
        self.assertEqual(receipt_doc["schema"], "mac-orch-wakeup-receipt-v1")
        self.assertEqual(receipt_doc["ticket_id"], codex_waiter["id"])
        self.assertEqual(receipt_doc["token"], promoted["token"])
        self.assertEqual(receipt_doc["agent_kind"], "codex")

        # Confirm zero prompt injection and zero check-draft against Codex TUI
        calls = self._read_calls()
        prompt_calls = [c for c in calls if c["tool"] == "herdr" and "prompt" in c["argv"]]
        roster_calls = [c for c in calls if c["tool"] == "herdr-roster"]
        self.assertEqual(prompt_calls, [])
        self.assertEqual(roster_calls, [])


if __name__ == "__main__":
    unittest.main()
