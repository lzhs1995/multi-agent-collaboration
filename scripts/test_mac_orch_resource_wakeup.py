#!/usr/bin/env python3
"""Offline unit and integration tests for v0.6.0 unified resource broker, sidecar schema, adapters, reaper, and wakeup."""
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
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
import unittest
from unittest.mock import patch
import uuid

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import downgrade_mac_orch_db  # noqa: E402
import mac_orch  # noqa: E402
import word_restricted_broker  # noqa: E402
from resource_broker import (  # noqa: E402
    AGENT_FORCE_BLOCK_ENV_VARS,
    LEGACY_TICKET_COLUMNS,
    Broker,
    ResourceBusy,
    _verify_human_force_authorization,
    canonical_ticket_row_sha256,
    os_lock,
    resolve_default_herdr_bin,
)
from orch.resource_adapters import (  # noqa: E402
    ResourceAdapterRegistry,
    default_resource_Specs,
    probe_cmux_surface_uuid,
    probe_rstudio_clauder,
    probe_stata_workbench,
    probe_tcp_port,
    probe_word_zotero,
)


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _signed_disposition(dir_path: Path, row: dict, *, name: str = "disp.json") -> Path:
    p = dir_path / name
    p.write_text(
        json.dumps(
            {
                "approved_by_human": True,
                "ticket_id": row["id"],
                "original_row_sha256": canonical_ticket_row_sha256(row),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return p


class ResourceAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_default_resource_specs_isolate_locks_and_accept_stata_rstudio_locks(self):
        stata_lk = self.root / "stata.lock"
        rstudio_lk = self.root / "rstudio.lock"
        specs = default_resource_Specs(
            broker_root=self.root,
            stata_lock_path=stata_lk,
            rstudio_lock_path=rstudio_lk,
        )
        names = [s["name"] for s in specs]
        self.assertEqual(
            names,
            ["stata-workbench:17485", "rstudio-clauder:default", "word-zotero", "powerpoint"],
        )
        by_name = {s["name"]: s for s in specs}
        self.assertEqual(by_name["word-zotero"]["external_locks"], [str(self.root / "word-automation.lock")])
        self.assertEqual(by_name["stata-workbench:17485"]["external_locks"], [str(stata_lk)])
        self.assertEqual(by_name["rstudio-clauder:default"]["external_locks"], [str(rstudio_lk)])

        # nlm-account:* must NEVER report safe_to_reclaim=True in ResourceAdapterRegistry
        reg = ResourceAdapterRegistry()
        nlm_obs = reg.probe("nlm-account:google-fixture")
        self.assertFalse(nlm_obs["safe_to_reclaim"])
        self.assertEqual(nlm_obs["family"], "nlm-account")

    def test_cmux_surface_uuid_probe_uses_uuids_flag_and_never_infers_task_death(self):
        seen_argv: list[list[str]] = []

        def fake_runner(argv, **kwargs):
            seen_argv.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, '{"surfaces":[]}\n', "")

        obs = probe_cmux_surface_uuid(
            "09DBA370-CCB5-4BA4-B088-823569AAF850",
            cmux_bin="/fake/cmux",
            runner=fake_runner,
        )
        self.assertEqual(seen_argv[0][:3], ["/fake/cmux", "--id-format", "uuids"])
        self.assertFalse(obs["observed"])
        self.assertFalse(obs["task_liveness_inferred"])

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
        self.draft_output_file = self.root / "draft_output.txt"
        self.draft_exit_file = self.root / "draft_exit.txt"
        self.draft_output_file.write_text('{"compose_state": "empty"}\n', encoding="utf-8")
        self.draft_exit_file.write_text("0\n", encoding="utf-8")

        self.pane_status_file = self.root / "pane_status.json"
        self.pane_status_file.write_text(
            json.dumps({
                "result": {
                    "panes": [
                        {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle"},
                        {"pane_id": "w1:p2", "agent": "claude", "agent_status": "idle"},
                        {"pane_id": "w1:p3", "agent": "claude", "agent_status": "idle"},
                    ]
                }
            }),
            encoding="utf-8",
        )
        self.agent_list_file = self.root / "agent_list.json"
        self.agent_list_file.write_text(json.dumps({"result": {"agents": []}}), encoding="utf-8")

        self.mock_roster = _write_executable(
            self.root / "mock-herdr-roster",
            f"""#!{sys.executable}
import json, pathlib, sys
log_path = pathlib.Path({repr(str(self.herdr_log))})
raw_out = pathlib.Path({repr(str(self.draft_output_file))}).read_text()
rc = int(pathlib.Path({repr(str(self.draft_exit_file))}).read_text().strip())
with log_path.open("a", encoding="utf-8") as f:
    f.write(json.dumps({{"tool": "herdr-roster", "argv": sys.argv[1:], "rc": rc}}) + "\\n")
sys.stdout.write(raw_out)
sys.exit(rc)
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
if "agent" in args and "list" in args:
    print(pathlib.Path({repr(str(self.agent_list_file))}).read_text())
    sys.exit(0)
print(json.dumps({{"ok": True}}))
sys.exit(0)
""",
        )

    def _read_calls(self):
        if not self.herdr_log.exists():
            return []
        return [json.loads(line) for line in self.herdr_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    # ------------------------------------------------------------------
    # R2-B4 & R2-A1: Sidecar table, 12-col invariance, explicit register, downgrade
    # ------------------------------------------------------------------
    def test_sidecar_table_preserves_12_col_tickets_and_word_restricted_digest_plus_downgrade(self):
        # Fresh Broker.__init__ must keep tickets at 12 columns and user_version=0 before orchestrator writes
        cols_init = [r[1] for r in self.b.db.execute("PRAGMA table_info(tickets)").fetchall()]
        self.assertEqual(cols_init, list(LEGACY_TICKET_COLUMNS))
        self.assertFalse(self.b._has_table("ticket_orch_meta"))
        self.assertEqual(self.b.db.execute("PRAGMA user_version").fetchone()[0], 0)

        # Unconfigured resources must NOT be implicitly registered by acquire_or_enqueue
        with self.assertRaisesRegex(ValueError, "RESOURCE_NOT_CONFIGURED"):
            self.b.acquire_or_enqueue("t-unconf", "", "", "stata-workbench:17485")

        # Create a v0.5.2 ticket and pin its exact word_restricted_broker.digest
        self.b.configure("word-zotero", [self.root / "w.lock"])
        legacy_t = self.b.request("word-zotero", "legacy-word-task", str(uuid.uuid4()), str(uuid.uuid4()))
        legacy_granted = self.b.grant(legacy_t["id"], ttl=3600)
        digest_before = word_restricted_broker.digest(legacy_granted)
        self.assertEqual(digest_before, canonical_ticket_row_sha256(legacy_granted))

        # Perform orchestrator writes on another resource
        stata_lk = self.root / "custom-stata.lock"
        registered = self.b.register_standard_resources(stata_lock_path=stata_lk, extra_ports=[18120])
        self.assertEqual(len(registered), 5)
        self.assertEqual(self.b.db.execute("PRAGMA user_version").fetchone()[0], 600)
        self.assertTrue(self.b._has_table("ticket_orch_meta"))

        orch_lease = self.b.acquire_or_enqueue(
            "orch-stata-1",
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            "stata-workbench:17485",
            herdr_session="sess-1",
            pane_id="w1:p1",
            agent_name="worker-cc",
            agent_kind="claude",
            holder_pid=os.getpid(),
            ttl_seconds=600.0,
        )
        self.assertEqual(orch_lease["status"], "ACTIVE")

        # Verify tickets STILL has strictly 12 columns and legacy row digest is byte-identical!
        cols_after = [r[1] for r in self.b.db.execute("PRAGMA table_info(tickets)").fetchall()]
        self.assertEqual(cols_after, list(LEGACY_TICKET_COLUMNS))
        self.assertEqual(word_restricted_broker.digest(self.b.get(legacy_t["id"])), digest_before)

        # Test downgrade_mac_orch_db.py --dry-run (zero mutation) and --apply
        dry = downgrade_mac_orch_db.run_downgrade(self.broker_root, apply=False)
        self.assertEqual(dry["status"], "DRY_RUN_OK")
        self.assertTrue(dry["meta_table_present"])
        self.assertEqual(dry["user_version_before"], 600)
        self.assertTrue(self.b._has_table("ticket_orch_meta"))

        applied = downgrade_mac_orch_db.run_downgrade(self.broker_root, apply=True)
        self.assertEqual(applied["status"], "DOWNGRADED_TO_V052")
        self.assertEqual(applied["user_version_after"], 0)
        self.assertEqual(applied["meta_rows_exported"], 1)
        self.assertTrue(Path(applied["backup_path"]).is_file())
        self.assertEqual(stat.S_IMODE(Path(applied["backup_path"]).stat().st_mode), 0o600)
        self.assertFalse(self.b._has_table("ticket_orch_meta"))
        self.assertEqual(word_restricted_broker.digest(self.b.get(legacy_t["id"])), digest_before)

    # ------------------------------------------------------------------
    # R1-B1: Unexpired v0.5.2 leases >900s protected & v0.5.2 waiter not pre-flipped
    # ------------------------------------------------------------------
    def test_unexpired_v052_lease_past_900s_protected_and_v052_waiter_not_preflipped(self):
        self.b.configure("shared-tool")
        holder_req = self.b.request("shared-tool", "v052-holder", str(uuid.uuid4()), str(uuid.uuid4()))
        holder = self.b.grant(holder_req["id"], ttl=3600)
        waiter = self.b.request("shared-tool", "v052-waiter", str(uuid.uuid4()), str(uuid.uuid4()))

        registry = ResourceAdapterRegistry()
        registry.register_override(
            "shared-tool",
            lambda r: {"resource": r, "state": "IDLE", "idle": True, "safe_to_reclaim": True, "reason": "IDLE"},
        )

        # 1000 seconds elapsed (>900s default TTL), but 2600s remain before v0.5.2 expires!
        t_mid = float(holder["expires"]) - 2600.0
        reap_mid = self.b.reclaim_stale_tickets(now=t_mid, adapter_registry=registry)
        self.assertEqual(reap_mid["reclaimed"], [])
        self.assertEqual(self.b.get(holder["id"])["status"], "ACTIVE")

        with self.assertRaisesRegex(ResourceBusy, "ACTIVE_HOLDER_ALIVE_USE_FORCE_OR_TOKEN"):
            self.b.unlock("shared-tool", now=t_mid, adapter_registry=registry)

        inspected = self.b.inspect_locks(now=t_mid, adapter_registry=registry)
        self.assertFalse(inspected[0]["stale_candidate"])
        self.assertIsNone(inspected[0]["active"]["held_seconds"])
        self.assertFalse(inspected[0]["waiting"][0]["stale_candidate"])

        # mac-orch locks table renders legacy held_seconds=None as "unknown"
        out_locks = io.StringIO()
        with contextlib.redirect_stdout(out_locks):
            mac_orch.main(["--state-dir", str(self.root / "st"), "--broker-root", str(self.broker_root), "locks"])
        self.assertIn("unknown", out_locks.getvalue())

        # Once truly past v0.5.2 expires (t + 4000s), reap reclaims holder, and leaves v0.5.2 waiter WAITING!
        t_expired = float(holder["expires"]) + 400.0
        reap_after = self.b.reclaim_stale_tickets(now=t_expired, adapter_registry=registry)
        self.assertEqual(len(reap_after["reclaimed"]), 1)
        self.assertEqual(reap_after["promoted"], [])
        self.assertEqual(self.b.get(waiter["id"])["status"], "WAITING")

        # Original v0.5.2 waiter can now call v0.5.2 grant() cleanly without RESOURCE_LEASE_BUSY!
        granted_waiter = self.b.grant(waiter["id"], ttl=600)
        self.assertEqual(granted_waiter["status"], "ACTIVE")

    # ------------------------------------------------------------------
    # R2-B1: Exact 3-tuple owner required on WAITING cancel/unlock; no false stale waiter
    # ------------------------------------------------------------------
    def test_waiting_cancel_and_unlock_require_exact_3tuple_owner_and_never_mark_long_wait_stale(self):
        self.b.register_standard_resources()
        t0 = 1_700_000_000.0
        ws_a, sf_a = str(uuid.uuid4()), str(uuid.uuid4())
        ws_b, sf_b = str(uuid.uuid4()), str(uuid.uuid4())

        holder = self.b.acquire_or_enqueue(
            "holder-task",
            ws_a,
            sf_a,
            "stata-workbench:17485",
            holder_pid=os.getpid(),
            ttl_seconds=86400.0,
            now=t0,
        )
        self.assertEqual(holder["status"], "ACTIVE")

        # v0.5.2 waiter queued behind holder
        waiter = self.b.request("stata-workbench:17485", "waiter-task", ws_b, sf_b)
        self.assertEqual(waiter["status"], "WAITING")

        # Even 5 days later, a legacy WAITING ticket without dead holder_pid is NOT stale_candidate!
        inspected = self.b.inspect_locks(now=t0 + 432_000.0)
        stata_entry = next(x for x in inspected if x["resource"] == "stata-workbench:17485")
        self.assertFalse(stata_entry["waiting"][0]["stale_candidate"])

        # Non-owner cancel_ticket and unlock(waiting_id) MUST fail with WAITING_TICKET_OWNER_REQUIRED
        with self.assertRaisesRegex(ResourceBusy, "WAITING_TICKET_OWNER_REQUIRED"):
            self.b.cancel_ticket(waiter["id"], reason="UNOWNED_ATTEMPT")
        with self.assertRaisesRegex(ResourceBusy, "WAITING_TICKET_OWNER_REQUIRED"):
            self.b.unlock(waiter["id"], reason="UNOWNED_UNLOCK")
        with self.assertRaisesRegex(ResourceBusy, "WAITING_TICKET_OWNER_REQUIRED"):
            self.b.cancel_ticket(
                waiter["id"],
                task_id="mismatch-fixture-task",
                workspace_uuid=ws_b,
                surface_uuid=sf_b,
            )
        self.assertEqual(self.b.get(waiter["id"])["status"], "WAITING")

        # Exact 3-tuple owner cancels its own WAITING ticket cleanly
        cancelled = self.b.unlock(
            waiter["id"],
            task_id="waiter-task",
            workspace_uuid=ws_b,
            surface_uuid=sf_b,
            reason="OWNER_SELF_CANCEL",
        )
        self.assertEqual(cancelled["unlocked"]["status"], "CANCELLED")

    # ------------------------------------------------------------------
    # R2-B2 & R2-A4: Mandatory token, v0.5.2 _release delegation, NLM/owned exclusions, non-shortening heartbeat
    # ------------------------------------------------------------------
    def test_release_and_wake_enforces_token_and_v052_word_nlm_receipts_and_non_shortening_heartbeat(self):
        self.b.register_standard_resources()
        self.b.configure("nlm-account:fixture")

        # 1) word-zotero release_and_wake requires token AND full 6-zero native receipt
        w_req = self.b.request("word-zotero", "word-task-1", str(uuid.uuid4()), str(uuid.uuid4()))
        w_lease = self.b.grant(w_req["id"], ttl=3600)
        with self.assertRaisesRegex(ResourceBusy, "LEASE_OWNER_MISMATCH"):
            self.b.release_and_wake(w_lease["id"], token=None)
        with self.assertRaisesRegex(ResourceBusy, "DRAIN_REQUIRED"):
            self.b.release_and_wake(w_lease["id"], token=w_lease["token"])
        with self.assertRaisesRegex(ResourceBusy, "NATIVE_RELEASE_RECEIPT_REQUIRED"):
            self.b.release_and_wake(
                w_lease["id"],
                token=w_lease["token"],
                release_proof={"pending": False, "own_processes_empty": True},
            )

        # Tokenless heartbeat refused; valid heartbeat NEVER shortens a 3600s expires!
        with self.assertRaisesRegex(ResourceBusy, "LEASE_OWNER_MISMATCH"):
            self.b.heartbeat(w_lease["id"], token=None)
        orig_expires = float(w_lease["expires"])
        hb = self.b.heartbeat(w_lease["id"], token=w_lease["token"], now=time.time())
        self.assertGreaterEqual(float(hb["expires"]), orig_expires)

        #Interrupted v0.5.2 pgid (dead process group on tickets.pgid) must NOT be reaped before expires!
        short_proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        short_proc.wait(timeout=5)
        self.b.db.execute("UPDATE tickets SET pgid=? WHERE id=?", (short_proc.pid, w_lease["id"]))
        reap_pgid = self.b.reclaim_stale_tickets(now=time.time() + 10.0)
        self.assertEqual(reap_pgid["reclaimed"], [])
        self.b.db.execute("UPDATE tickets SET pgid=NULL WHERE id=?", (w_lease["id"],))

        # Valid 6-zero receipt releases word-zotero cleanly via release_and_wake
        receipt_p = self.root / "six-zero.json"
        receipt_p.write_text(
            json.dumps({
                "task_id": "word-task-1",
                "documents": 0,
                "windows": 0,
                "modal": False,
                "zotero_current_doc": False,
                "zotero_current_window": False,
                "pending": False,
            }),
            encoding="utf-8",
        )
        rel_word = self.b.release_and_wake(
            w_lease["id"],
            token=w_lease["token"],
            release_proof={
                "pending": False,
                "own_processes_empty": True,
                "observed_receipt": {
                    "path": str(receipt_p),
                    "sha256": hashlib.sha256(receipt_p.read_bytes()).hexdigest(),
                },
            },
        )
        self.assertEqual(rel_word["released"]["status"], "RELEASED")

        # 2) nlm-account:* refuses receiptless release_and_wake AND is NEVER auto-reclaimed even after expiry
        n_req = self.b.request("nlm-account:fixture", "nlm-task", str(uuid.uuid4()), str(uuid.uuid4()))
        n_lease = self.b.grant(n_req["id"], ttl=60)
        self.b.db.execute("UPDATE tickets SET invocations=1, expires=? WHERE id=?", (1000.0, n_lease["id"]))
        with self.assertRaises(ResourceBusy):
            self.b.release_and_wake(n_lease["id"], token=n_lease["token"], reconcile=True)
        reap_nlm = self.b.reclaim_stale_tickets(now=5000.0)
        self.assertEqual(reap_nlm["reclaimed"], [])
        with self.assertRaisesRegex(ResourceBusy, "NLM_ACCOUNT_REQUIRES_TERMINAL_RELEASE"):
            self.b.unlock("nlm-account:fixture", now=5000.0)

    # ------------------------------------------------------------------
    # R2-B3 & R1-A4: Human gate on --force + non-TTY mac-orch top
    # ------------------------------------------------------------------
    def test_force_requires_human_tty_or_signed_disposition_and_non_tty_top_exits(self):
        self.b.register_standard_resources()
        lease = self.b.acquire_or_enqueue(
            "protected-holder",
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            "rstudio-clauder:default",
            holder_pid=os.getpid(),
            ttl_seconds=900.0,
        )

        # 1) Non-TTY / agent environment MUST refuse --force
        with self.assertRaisesRegex(ResourceBusy, "FORCE_REQUIRES_HUMAN_CONFIRMATION"):
            self.b.unlock("rstudio-clauder:default", force=True)
        with self.assertRaisesRegex(ResourceBusy, "FORCE_REQUIRES_HUMAN_CONFIRMATION"):
            self.b.reclaim_stale_tickets(force_ticket_id=lease["id"])

        # Fake TTY still refuses if ANY agent env var is present!
        class FakeTty(io.StringIO):
            def isatty(self):
                return True

        raw_row = self.b.get(lease["id"])
        for env_key in AGENT_FORCE_BLOCK_ENV_VARS:
            with self.assertRaisesRegex(ResourceBusy, "FORCE_REQUIRES_HUMAN_CONFIRMATION"):
                _verify_human_force_authorization(
                    raw_row,
                    input_fn=lambda _: f"CONFIRM {raw_row['id'][:8]}",
                    environ={env_key: "1"},
                    stdin=FakeTty(),
                    stdout=FakeTty(),
                )

        # Clean human TTY with exact CONFIRM <first8> succeeds (wrong phrase refused)
        with self.assertRaisesRegex(ResourceBusy, "FORCE_REQUIRES_HUMAN_CONFIRMATION"):
            _verify_human_force_authorization(
                raw_row,
                input_fn=lambda _: "CONFIRM wrong000",
                environ={},
                stdin=FakeTty(),
                stdout=FakeTty(),
            )
        tty_auth = _verify_human_force_authorization(
            raw_row,
            input_fn=lambda _: f"CONFIRM {raw_row['id'][:8]}",
            environ={},
            stdin=FakeTty(),
            stdout=FakeTty(),
        )
        self.assertEqual(tty_auth["force_auth_mode"], "interactive_tty_confirm")

        # 2) R3-B2: a disposition file alone never authorizes --force, because any agent can write one.
        good_disp = _signed_disposition(self.root, raw_row)
        with self.assertRaisesRegex(ResourceBusy, "FORCE_REQUIRES_HUMAN_CONFIRMATION"):
            self.b.unlock("rstudio-clauder:default", force=True, disposition_path=good_disp)
        self.assertEqual(self.b.get(lease["id"])["status"], "ACTIVE")
        for env_key in ("HERDR_ENV", "CLAUDECODE"):
            with self.assertRaisesRegex(ResourceBusy, "FORCE_REQUIRES_HUMAN_CONFIRMATION"):
                _verify_human_force_authorization(
                    raw_row,
                    disposition_path=good_disp,
                    input_fn=lambda _: f"CONFIRM {raw_row['id'][:8]}",
                    environ={env_key: "1"},
                    stdin=FakeTty(),
                    stdout=FakeTty(),
                )
        bad_disp = self.root / "bad-disp.json"
        bad_disp.write_text(
            json.dumps({"approved_by_human": True, "ticket_id": raw_row["id"], "original_row_sha256": "0" * 64}),
            encoding="utf-8",
        )
        with self.assertRaisesRegex(ResourceBusy, "FORCE_REQUIRES_HUMAN_CONFIRMATION"):
            _verify_human_force_authorization(
                raw_row,
                disposition_path=bad_disp,
                input_fn=lambda _: f"CONFIRM {raw_row['id'][:8]}",
                environ={},
                stdin=FakeTty(),
                stdout=FakeTty(),
            )

        # A human on a clean terminal still types CONFIRM; the matching disposition is kept as evidence.
        clean_env = {k: v for k, v in os.environ.items() if k not in AGENT_FORCE_BLOCK_ENV_VARS}
        with patch.dict(os.environ, clean_env, clear=True), patch.object(sys, "stdin", FakeTty()), patch.object(
            sys, "stdout", FakeTty()
        ):
            unlocked = self.b.unlock(
                "rstudio-clauder:default",
                force=True,
                disposition_path=good_disp,
                input_fn=lambda _: f"CONFIRM {raw_row['id'][:8]}",
            )
        self.assertEqual(unlocked["unlocked"]["status"], "RECLAIMED_STALE")
        proof = json.loads(unlocked["unlocked"]["release_proof"])
        self.assertEqual(proof["force_auth"]["force_auth_mode"], "interactive_tty_confirm")
        self.assertEqual(proof["force_auth"]["disposition_path"], str(good_disp.resolve()))

        # 3) Non-TTY mac-orch top without --iterations runs exactly 1 frame and returns 0 without hanging
        top_out = io.StringIO()
        with patch.object(mac_orch, "collect_gateways_parallel", return_value=[]), patch.object(
            mac_orch, "collect_herdr_sessions_fast", return_value=[]
        ), contextlib.redirect_stdout(top_out):
            rc_top = mac_orch.main([
                "--state-dir", str(self.root / "st"),
                "--broker-root", str(self.broker_root),
                "top",
                "--interval", "0.5",
            ])
        self.assertEqual(rc_top, 0)
        self.assertIn("mac-orch top", top_out.getvalue())

    # ------------------------------------------------------------------
    # R1-A5 & R2-A2: Token-free prompt, 0600 receipt, claim-wakeup, strict JSON draft, unknown/Codex deferral
    # ------------------------------------------------------------------
    def test_dead_pid_reclaim_promotes_waiting_with_token_redacted_prompt_and_claim_wakeup(self):
        self.b.register_standard_resources()
        short_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        short_proc.wait(timeout=5)
        dead_pid = short_proc.pid

        t0 = 1_700_000_000.0
        ws2, sf2 = str(uuid.uuid4()), str(uuid.uuid4())
        first = self.b.acquire_or_enqueue(
            "slice-dead-holder",
            "",
            "",
            "stata-workbench:17485",
            herdr_session="sess-orch",
            pane_id="w1:p1",
            agent_name="worker-1",
            agent_kind="claude",
            holder_pid=dead_pid,
            ttl_seconds=900.0,
            now=t0,
        )
        second = self.b.acquire_or_enqueue(
            "slice-queued-waiter",
            ws2,
            sf2,
            "stata-workbench:17485",
            herdr_session="sess-orch",
            pane_id="w1:p2",
            agent_name="worker-2",
            agent_kind="claude",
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
        promoted = reap_result["promoted"][0]
        self.assertEqual(promoted["id"], second["id"])
        self.assertEqual(promoted["status"], "ACTIVE")
        self.assertTrue(promoted["wakeup"]["woken"])
        self.assertFalse(promoted["wakeup"]["delivery_verified"])

        # Prompt MUST target verified pane_id ("w1:p2") and MUST NOT contain the secret token!
        calls = self._read_calls()
        roster_calls = [c for c in calls if c["tool"] == "herdr-roster"]
        prompt_calls = [c for c in calls if c["tool"] == "herdr" and "prompt" in c["argv"]]
        self.assertEqual(roster_calls[0]["argv"], ["check-draft", "--session", "sess-orch", "--pane", "w1:p2"])
        self.assertEqual(prompt_calls[0]["argv"][:5], ["--session", "sess-orch", "agent", "prompt", "w1:p2"])
        sent_text = prompt_calls[0]["argv"][5]
        self.assertIn(f"ticket={second['id']}", sent_text)
        self.assertIn("claim-wakeup", sent_text)
        self.assertNotIn(promoted["token"], sent_text)

        # Wakeup receipt file must have 0600 permissions
        receipt_file = Path(promoted["wakeup"]["receipt_path"])
        self.assertTrue(receipt_file.is_file())
        self.assertEqual(stat.S_IMODE(receipt_file.stat().st_mode), 0o600)

        # claim-wakeup rejects non-owners and returns token to exact 3-tuple owner
        with self.assertRaisesRegex(ResourceBusy, "WAKEUP_OWNER_MISMATCH"):
            self.b.claim_wakeup(
                second["id"],
                task_id="other-task",
                workspace_uuid=ws2,
                surface_uuid=sf2,
            )
        claimed = self.b.claim_wakeup(
            second["id"],
            task_id="slice-queued-waiter",
            workspace_uuid=ws2,
            surface_uuid=sf2,
        )
        self.assertEqual(claimed["token"], promoted["token"])

    def test_wakeup_defers_on_draft_non_json_unknown_pane_mismatch_and_unrecognized_or_codex_pane(self):
        self.b.register_standard_resources()
        t0 = time.time()

        # Case A: Non-JSON stdout ("empty" plain text) from check-draft -> treated as "unknown" (deferred!)
        self.draft_output_file.write_text("empty\n", encoding="utf-8")
        self.draft_exit_file.write_text("0\n", encoding="utf-8")
        h1 = self.b.acquire_or_enqueue("h1", "", "", "rstudio-clauder:default", holder_pid=os.getpid(), now=t0)
        w1 = self.b.acquire_or_enqueue(
            "w1-nonjson",
            "",
            "",
            "rstudio-clauder:default",
            herdr_session="sess-r",
            pane_id="w1:p2",
            agent_kind="claude",
            holder_pid=os.getpid(),
            now=t0 + 1,
        )
        r1 = self.b.release_and_wake(
            h1["id"],
            token=h1["token"],
            now=t0 + 5,
            herdr_bin=str(self.mock_herdr),
            roster_bin=str(self.mock_roster),
        )
        self.assertFalse(r1["promoted"]["wakeup"]["woken"])
        self.assertTrue(r1["promoted"]["wakeup"]["deferred"])
        self.assertEqual(r1["promoted"]["wakeup"]["compose_state"], "unknown")

        # Case B: Unrecognized pane (no agent field in herdr pane list & no agent_kind in meta) + check-draft JSON "empty"
        self.draft_output_file.write_text('{"compose_state": "empty"}\n', encoding="utf-8")
        self.pane_status_file.write_text(
            json.dumps({
                "result": {
                    "panes": [
                        {"pane_id": "w1:p2", "agent_status": "unknown"},
                        {"pane_id": "w1:p3", "label": "[T1·RD|p3] IMPL-CX: slice", "agent_status": "unknown"},
                    ]
                }
            }),
            encoding="utf-8",
        )
        self.herdr_log.unlink(missing_ok=True)
        w2 = self.b.acquire_or_enqueue(
            "w2-unrecognized",
            "",
            "",
            "rstudio-clauder:default",
            herdr_session="sess-r",
            pane_id="w1:p2",
            agent_name="plain-worker",
            holder_pid=os.getpid(),
            now=t0 + 6,
        )
        w3 = self.b.acquire_or_enqueue(
            "w3-label-codex",
            "",
            "",
            "rstudio-clauder:default",
            herdr_session="sess-r",
            pane_id="w1:p3",
            agent_name="plain-worker-3",
            holder_pid=os.getpid(),
            now=t0 + 7,
        )
        r2 = self.b.release_and_wake(
            w1["id"],
            token=r1["promoted"]["token"],
            now=t0 + 10,
            herdr_bin=str(self.mock_herdr),
            roster_bin=str(self.mock_roster),
        )
        self.assertEqual(r2["promoted"]["id"], w2["id"])
        self.assertFalse(r2["promoted"]["wakeup"]["woken"])
        self.assertTrue(r2["promoted"]["wakeup"]["deferred"])
        self.assertEqual(r2["promoted"]["wakeup"]["reason"], "UNKNOWN_AGENT_KIND_WAKE_VIA_RECEIPT_ONLY")

        # Case C: Pane recognized as Codex via Herdr ``label`` key -> CODEX_TUI_WAKE_VIA_RECEIPT_ONLY
        r3 = self.b.release_and_wake(
            w2["id"],
            token=r2["promoted"]["token"],
            now=t0 + 12,
            herdr_bin=str(self.mock_herdr),
            roster_bin=str(self.mock_roster),
        )
        self.assertEqual(r3["promoted"]["id"], w3["id"])
        self.assertFalse(r3["promoted"]["wakeup"]["woken"])
        self.assertEqual(r3["promoted"]["wakeup"]["reason"], "CODEX_TUI_WAKE_VIA_RECEIPT_ONLY")

        # Case D: Mismatched pane_id vs agent_name in herdr agent list -> TARGET_PANE_AGENT_MISMATCH
        self.pane_status_file.write_text(
            json.dumps({"result": {"panes": [
                {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle"},
                {"pane_id": "w1:p2", "agent": "claude", "agent_status": "idle"},
            ]}}),
            encoding="utf-8",
        )
        self.agent_list_file.write_text(
            json.dumps({"result": {"agents": [{"name": "worker-on-p1", "pane_id": "w1:p1", "agent": "claude"}]}}),
            encoding="utf-8",
        )
        w4 = self.b.acquire_or_enqueue(
            "w4-mismatch",
            "",
            "",
            "rstudio-clauder:default",
            herdr_session="sess-r",
            pane_id="w1:p2",
            agent_name="worker-on-p1",
            agent_kind="claude",
            holder_pid=os.getpid(),
            now=t0 + 13,
        )
        r4 = self.b.release_and_wake(
            w3["id"],
            token=r3["promoted"]["token"],
            now=t0 + 15,
            herdr_bin=str(self.mock_herdr),
            roster_bin=str(self.mock_roster),
        )
        self.assertEqual(r4["promoted"]["id"], w4["id"])
        self.assertFalse(r4["promoted"]["wakeup"]["woken"])
        self.assertIn("TARGET_PANE_AGENT_MISMATCH", r4["promoted"]["wakeup"]["reason"])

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
            agent_kind="claude",
            ttl_seconds=60.0,
            now=t0,
        )

        self.pane_status_file.write_text(
            json.dumps({"result": {"panes": [{"pane_id": "w1:p1", "agent": "claude", "agent_status": "working"}]}}),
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

        self.pane_status_file.write_text(
            json.dumps({"result": {"panes": [{"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle"}]}}),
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
        finally:
            ro_broker.db.close()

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

        self.assertEqual(hashlib.sha256(db_path.read_bytes()).hexdigest(), expected_sha)
        self.assertFalse(Path(str(db_path) + "-wal").exists())
        self.assertFalse(Path(str(db_path) + "-shm").exists())

    def test_guarded_herdr_wrapper_preference_and_cli_register_acquire_claim_unlock(self):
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

        cli_root = self.root / "cli-resources"
        ws_u, sf_u = str(uuid.uuid4()), str(uuid.uuid4())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_reg = mac_orch.main([
                "--state-dir", str(self.root / "st"),
                "--broker-root", str(cli_root),
                "register-resources",
                "--stata-lock", str(self.root / "stata-cli.lock"),
            ])
        self.assertEqual(rc_reg, 0)

        out.truncate(0)
        out.seek(0)
        with contextlib.redirect_stdout(out):
            rc_acq = mac_orch.main([
                "--state-dir", str(self.root / "st"),
                "--broker-root", str(cli_root),
                "acquire",
                "--resource", "stata-workbench:17485",
                "--task-id", "cli-owner-1",
                "--workspace-uuid", ws_u,
                "--surface-uuid", sf_u,
                "--agent-kind", "claude",
            ])
        self.assertEqual(rc_acq, 0)
        acq_doc = json.loads(out.getvalue())
        self.assertEqual(acq_doc["status"], "ACTIVE")

        out.truncate(0)
        out.seek(0)
        with contextlib.redirect_stdout(out):
            rc_claim = mac_orch.main([
                "--state-dir", str(self.root / "st"),
                "--broker-root", str(cli_root),
                "claim-wakeup",
                "--ticket", acq_doc["id"],
                "--task-id", "cli-owner-1",
                "--workspace-uuid", ws_u,
                "--surface-uuid", sf_u,
            ])
        self.assertEqual(rc_claim, 0)
        self.assertEqual(json.loads(out.getvalue())["token"], acq_doc["token"])

        out.truncate(0)
        out.seek(0)
        with contextlib.redirect_stdout(out):
            rc_rel = mac_orch.main([
                "--state-dir", str(self.root / "st"),
                "--broker-root", str(cli_root),
                "release",
                "--ticket", acq_doc["id"],
                "--token", acq_doc["token"],
            ])
        self.assertEqual(rc_rel, 0)
        self.assertEqual(json.loads(out.getvalue())["released"]["status"], "RELEASED")


if __name__ == "__main__":
    unittest.main()
