#!/usr/bin/env python3
"""Regression tests for the PR #124 R3 BLOCKERs found on 9b7b3d9 (R3-B1..B5) and the advisories fixed with them."""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from orch import drivers  # noqa: E402
from orch import engine  # noqa: E402
from orch import merge_queue as mq_mod  # noqa: E402
from orch import workspace_isolator as isolator  # noqa: E402
import resource_broker  # noqa: E402
from resource_broker import AGENT_FORCE_BLOCK_ENV_VARS, ResourceBusy  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.excludesFile=/dev/null", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True, capture_output=True)
    for key, val in (
        ("user.name", "R3 Tester"),
        ("user.email", "r3@example.local"),
        ("commit.gpgsign", "false"),
        ("core.excludesFile", "/dev/null"),
    ):
        _git(repo, "config", key, val)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (repo / "README.md").write_text("readme v1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")


def _write_fake_gate(path: Path, log: Path) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        f"echo \"$@\" >> '{log}'\n"
        "echo '{\"status\": \"ALLOW\"}'\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


class _TmpCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.repo = self.base / "repo"
        self.state_dir = self.base / "state"
        self.broker_root = self.base / "broker"
        _init_repo(self.repo)

    def tearDown(self) -> None:
        self.tmp.cleanup()


class InterruptSafetyTests(_TmpCase):
    """R3-B1 / R3-A6: no keys to unknown composers, no signals to finished slices or reused PIDs."""

    def _save_run(self, eng: engine.OrchestratorEngine, run_id: str, slices: dict) -> None:
        eng.store.save(
            run_id,
            {"schema": "mac-orch-run-state-v1", "run_id": run_id, "status": "running", "stage": "implement",
             "slices": slices},
        )

    def _victim(self) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)

        def _reap() -> None:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

        self.addCleanup(_reap)
        return proc

    def test_finished_slices_get_no_signal_and_keep_their_stage(self) -> None:
        eng = engine.OrchestratorEngine(state_dir=self.state_dir, broker_root=self.broker_root, enforce_disk_gate=False)
        victim = self._victim()
        handle = {"run_id": "r-fin", "slice_id": "s1", "driver_kind": "local_cmd", "agent_kind": "local_cmd",
                  "cwd": str(self.base), "pid": victim.pid, "pgid": victim.pid,
                  "metadata": {"proc_fingerprint": drivers.process_fingerprint(victim.pid)}}
        self._save_run(eng, "r-fin", {"s1": {"slice_id": "s1", "driver": "local_cmd", "stage": "failed",
                                             "status": "failed", "handle": handle}})
        out = eng.interrupt_run("r-fin")
        self.assertEqual(out["interrupted_slices"], [])
        time.sleep(0.2)
        self.assertIsNone(victim.poll())
        self.assertEqual(eng.store.load("r-fin")["slices"]["s1"]["status"], "failed")

    def test_restored_handle_signals_only_when_process_start_time_matches(self) -> None:
        eng = engine.OrchestratorEngine(state_dir=self.state_dir, broker_root=self.broker_root, enforce_disk_gate=False)
        reused = self._victim()
        own = self._victim()
        own_fp = drivers.process_fingerprint(own.pid)
        if not own_fp:
            self.skipTest("ps cannot run here (e.g. seatbelt sandbox); fingerprint check fails closed")

        def running(pid: int, fp: str) -> dict:
            return {"slice_id": "s", "driver": "local_cmd", "stage": "implement", "status": "running",
                    "handle": {"run_id": "r", "slice_id": "s", "driver_kind": "local_cmd", "agent_kind": "local_cmd",
                               "cwd": str(self.base), "pid": pid, "pgid": pid, "metadata": {"proc_fingerprint": fp}}}

        # A pid recorded with another process's start time is treated as reused: no signal.
        self._save_run(eng, "r-reused", {"s": running(reused.pid, "Thu Jan  1 00:00:00 1970")})
        out = eng.interrupt_run("r-reused")
        self.assertEqual(out["interrupted_slices"], ["s"])
        receipt = eng.store.load("r-reused")["slices"]["s"]["interrupt_receipt"]
        self.assertEqual(receipt["process_identity"], "PID_REUSED_SKIPPED")
        time.sleep(0.2)
        self.assertIsNone(reused.poll())

        # The process the handle really launched still gets SIGINT.
        self._save_run(eng, "r-own", {"s": running(own.pid, own_fp)})
        eng.interrupt_run("r-own")
        own.wait(timeout=10)
        self.assertEqual(own.returncode, -int(signal.SIGINT))
        self.assertEqual(eng.store.load("r-own")["slices"]["s"]["interrupt_receipt"]["process_identity"], "MATCHED")


class ResourceQueueTests(_TmpCase):
    """R3-B3: a busy resource never leaves an orphan orchestrator WAITING ticket in the v0.5.2 queue."""

    def setUp(self) -> None:
        super().setUp()
        b = resource_broker.Broker(self.broker_root)
        b.register_standard_resources(word_lock_path=str(self.base / "word.lock"))
        req = b.request("powerpoint", "v052-task-X", str(uuid.uuid4()), str(uuid.uuid4()))
        self.holder = b.grant(req["id"], ttl=3600)
        b.db.close()

    def test_busy_resource_withdraws_own_waiting_ticket_and_next_v052_task_gets_grant(self) -> None:
        eng = engine.OrchestratorEngine(state_dir=self.state_dir, broker_root=self.broker_root, enforce_disk_gate=False)
        res = eng.run_up({"run_id": "r-busy", "repo_root": str(self.repo), "base_branch": "main",
                          "slices": [{"slice_id": "s1", "driver": "local_cmd", "implement_cmd": "true",
                                      "resources": ["powerpoint"], "gate_cmd": "true"}]})
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["slices"]["s1"]["resource_tickets"], [])
        self.assertEqual(isolator.list_port_leases(state_dir=self.state_dir), {})

        b = resource_broker.Broker(self.broker_root)
        statuses = {r["task_id"]: r["status"] for r in b.status() if r["resource"] == "powerpoint"}
        self.assertEqual(statuses["r-busy:s1"], "WITHDRAWN")
        b.release(self.holder["id"], self.holder["token"], {"pending": False, "own_processes_empty": True})
        nxt = b.request("powerpoint", "v052-task-Y", str(uuid.uuid4()), str(uuid.uuid4()))
        self.assertEqual(b.grant(nxt["id"], ttl=600)["status"], "ACTIVE")
        b.db.close()

    def test_reap_cancels_orchestrator_waiting_ticket_of_dead_holder_but_not_v052_waiters(self) -> None:
        b = resource_broker.Broker(self.broker_root)
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        orphan = b.acquire_or_enqueue("orch-dead:s1", str(uuid.uuid4()), str(uuid.uuid4()), "powerpoint",
                                      holder_pid=dead.pid, ttl_seconds=900.0)
        self.assertEqual(orphan["status"], "WAITING")
        legacy = b.request("powerpoint", "v052-waiter", str(uuid.uuid4()), str(uuid.uuid4()))
        self.assertEqual(legacy["status"], "WAITING")

        report = b.reclaim_stale_tickets(promote_next=False)
        self.assertEqual([t["id"] for t in report["cancelled_orphans"]], [orphan["id"]])
        self.assertEqual(b.get(orphan["id"])["status"], "CANCELLED")
        self.assertEqual(b.get(legacy["id"])["status"], "WAITING")
        self.assertEqual(b.get(self.holder["id"])["status"], "ACTIVE")
        b.db.close()


class ForceProtectionTests(_TmpCase):
    """R3-B2: even a human --force keeps NLM terminal-receipt protection."""

    def test_force_on_nlm_account_is_refused_before_any_confirmation_prompt(self) -> None:
        b = resource_broker.Broker(self.broker_root)
        b.configure("nlm-account:fixture", [str(self.base / "nlm.lock")], {})
        req = b.request("nlm-account:fixture", "nlm-holder", str(uuid.uuid4()), str(uuid.uuid4()))
        lease = b.grant(req["id"], ttl=3600)
        prompts: list[str] = []
        clean_env = {k: v for k, v in os.environ.items() if k not in AGENT_FORCE_BLOCK_ENV_VARS}
        with patch.dict(os.environ, clean_env, clear=True):
            with self.assertRaisesRegex(ResourceBusy, "NLM_ACCOUNT_REQUIRES_TERMINAL_RELEASE"):
                b.unlock(lease["id"], force=True, input_fn=lambda p: prompts.append(p) or "")
            with self.assertRaisesRegex(ResourceBusy, "NLM_ACCOUNT_REQUIRES_TERMINAL_RELEASE"):
                b.reclaim_stale_tickets(force_ticket_id=lease["id"], input_fn=lambda p: prompts.append(p) or "")
        self.assertEqual(prompts, [])
        self.assertEqual(b.get(lease["id"])["status"], "ACTIVE")
        b.db.close()


class DiskGateTests(_TmpCase):
    """R3-B4: the 40 GB gate fails closed, sizes peaks from the tree, and covers the integration checkout."""

    def test_missing_gate_binary_fails_closed_unless_test_switch_is_set(self) -> None:
        missing = self.base / "no-such-agent-goal-disk"
        env = {k: v for k, v in os.environ.items() if k != isolator.ALLOW_MISSING_DISK_GATE_ENV}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(isolator.WorkspaceIsolationError, "DISK_GATE_BINARY_MISSING"):
                isolator.check_disk_gate(disk_gate_bin=missing)
            with self.assertRaisesRegex(isolator.WorkspaceIsolationError, "DISK_GATE_BINARY_MISSING"):
                isolator.create_slice(run_id="r-miss", slice_id="s1", repo_root=self.repo,
                                      state_dir=self.state_dir, disk_gate_bin=missing)
        self.assertEqual(isolator.list_port_leases(state_dir=self.state_dir), {})
        with patch.dict(os.environ, {isolator.ALLOW_MISSING_DISK_GATE_ENV: "1"}):
            self.assertEqual(isolator.check_disk_gate(disk_gate_bin=missing)["status"], "SKIPPED_NO_BINARY")

    def test_peak_estimate_follows_checkout_size(self) -> None:
        (self.repo / "data.bin").write_bytes(b"x" * 300_000)
        _git(self.repo, "add", "data.bin")
        _git(self.repo, "commit", "-q", "-m", "data")
        tree = isolator.checkout_bytes(self.repo)
        self.assertGreaterEqual(tree, 300_000)
        self.assertEqual(isolator.checkout_peak_bytes(self.repo, copies=3), isolator.DEFAULT_PEAK_BYTES * 3)

        log = self.base / "gate.log"
        gate = _write_fake_gate(self.base / "gate.sh", log)
        isolator.create_slice(run_id="r-size", slice_id="s1", repo_root=self.repo, state_dir=self.state_dir,
                              disk_gate_bin=gate, peak_bytes=1)
        self.assertIn(f"--peak-bytes {tree}", log.read_text(encoding="utf-8"))

    def test_run_admits_all_checkouts_and_removes_detached_integration_worktree(self) -> None:
        log = self.base / "gate.log"
        gate = _write_fake_gate(self.base / "gate.sh", log)
        with patch.dict(os.environ, {"MAC_ORCH_DISK_GATE_BIN": str(gate)}):
            eng = engine.OrchestratorEngine(state_dir=self.state_dir, broker_root=self.broker_root)
            res = eng.run_up({"run_id": "r-gate", "repo_root": str(self.repo), "base_branch": "main",
                              "slices": [{"slice_id": "s1", "driver": "local_cmd", "writable_paths": ["src/a.py"],
                                          "implement_cmd": "printf 'A = 2\\n' > src/a.py", "gate_cmd": "true"}]})
        self.assertEqual(res["status"], "done", res.get("blocker_zh"))
        calls = log.read_text(encoding="utf-8").split()
        # One slice checkout plus the merge checkout: at least two copies admitted up front.
        self.assertIn(str(isolator.DEFAULT_PEAK_BYTES * 2), calls)
        self.assertEqual(res["disk_gate"]["copies"], 2)
        self.assertFalse((self.repo / ".worktrees" / "r-gate" / "_integration").exists())
        self.assertNotIn("_integration", _git(self.repo, "worktree", "list"))
        self.assertEqual(_git(self.repo, "show", "main:src/a.py"), "A = 2")
        self.assertEqual(isolator.list_port_leases(state_dir=self.state_dir), {})


class MergeAndBoundaryTests(_TmpCase):
    """R3-B5 / R3-A1: a moved base is never stuck in `merging`, and out-of-boundary edits fail the slice."""

    def test_out_of_boundary_edit_fails_slice_and_leaves_base_untouched(self) -> None:
        before = _git(self.repo, "rev-parse", "main")
        eng = engine.OrchestratorEngine(state_dir=self.state_dir, broker_root=self.broker_root, enforce_disk_gate=False)
        res = eng.run_up({"run_id": "r-oob", "repo_root": str(self.repo), "base_branch": "main",
                          "slices": [{"slice_id": "s1", "driver": "local_cmd", "writable_paths": ["src/a.py"],
                                      "implement_cmd": "printf 'A = 2\\n' > src/a.py && printf 'edited\\n' > README.md",
                                      "gate_cmd": "true"}]})
        self.assertEqual(res["status"], "failed")
        slice_doc = res["slices"]["s1"]
        self.assertEqual(slice_doc["failure_code"], "OUT_OF_BOUNDARY_DIRTY_FILES")
        self.assertEqual(slice_doc["out_of_boundary_files"], ["README.md"])
        self.assertEqual(_git(self.repo, "rev-parse", "main"), before)
        self.assertEqual(isolator.list_port_leases(state_dir=self.state_dir), {})

    def test_cleanup_failure_after_fast_forward_is_recorded_as_merged_with_warning(self) -> None:
        spec = isolator.create_slice(run_id="r-mq", slice_id="s1", repo_root=self.repo, state_dir=self.state_dir,
                                     enforce_disk_gate=False, writable_paths=["src/a.py"])
        wt = Path(spec.worktree_path)
        (wt / "src" / "a.py").write_text("A = 3\n", encoding="utf-8")
        _git(wt, "add", "src/a.py")
        _git(wt, "commit", "-q", "-m", "slice change")
        (wt / "stray-note.txt").write_text("left behind\n", encoding="utf-8")

        queue = mq_mod.MergeQueue(state_dir=self.state_dir, enforce_disk_gate=False)
        queue.enqueue(run_id="r-mq", slice_id="s1", repo_root=str(self.repo), branch=spec.branch,
                      base_branch="main", gate_cmd="true", worktree_path=str(wt), cleanup_worktree=True)
        [outcome] = queue.process_all(run_id="r-mq")
        self.assertEqual(outcome["status"], mq_mod.STATUS_MERGED)
        self.assertIn("stray-note.txt", outcome["cleanup_warning"])
        self.assertFalse(outcome["worktree_cleaned"])
        self.assertEqual(_git(self.repo, "show", "main:src/a.py"), "A = 3")
        self.assertEqual(queue.process_all(run_id="r-mq"), [])

    def test_long_codex_prompt_file_is_written_outside_the_worktree(self) -> None:
        drv = drivers.HerdrNativeDriver(herdr_bin="/mock/herdr", mg_bin="mg", sleep_fn=lambda _: None)
        prompt_dir = self.base / "run-state"
        cmd = drv.build_launch_command(
            {"slice_id": "s-long", "agent_kind": "codex", "cwd": str(self.repo), "prompt_dir": str(prompt_dir)},
            initial_prompt="Line1\n" + "x" * 900,
        )
        prompt_file = prompt_dir / ".orch-prompt-s-long.txt"
        self.assertIn(str(prompt_file), cmd)
        self.assertEqual(prompt_file.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.repo / ".orch-prompt-s-long.txt").exists())

    def test_state_json_is_private_because_it_holds_ticket_tokens(self) -> None:
        eng = engine.OrchestratorEngine(state_dir=self.state_dir, broker_root=self.broker_root, enforce_disk_gate=False)
        eng.store.save("r-perm", {"schema": "mac-orch-run-state-v1", "run_id": "r-perm", "slices": {}})
        self.assertEqual(eng.store.state_path("r-perm").stat().st_mode & 0o777, 0o600)


class WriteBoundaryGuardFailClosedTests(_TmpCase):
    """R3-A1: inside a slice the PreToolUse guard denies when it cannot read its spec or payload."""

    GUARD = SCRIPTS_DIR / "orch" / "write_boundary_guard.py"

    def _run(self, payload: str, spec: str | None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k != "MAC_ORCH_SLICE_SPEC"}
        if spec is not None:
            env["MAC_ORCH_SLICE_SPEC"] = spec
        return subprocess.run([sys.executable, "-B", str(self.GUARD)], input=payload, env=env,
                              capture_output=True, text=True, timeout=30)

    def test_ordinary_session_passes_and_slice_without_readable_spec_is_denied(self) -> None:
        edit = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Edit",
                           "tool_input": {"file_path": str(self.repo / "README.md")}})
        self.assertEqual(self._run(edit, None).returncode, 0)

        missing = self._run(edit, str(self.base / "no-such-spec.json"))
        self.assertEqual(missing.returncode, 2)
        self.assertIn("SLICE_SPEC_UNREADABLE", missing.stderr)

        corrupt_spec = self.base / "corrupt.json"
        corrupt_spec.write_text("{not json", encoding="utf-8")
        self.assertEqual(self._run(edit, str(corrupt_spec)).returncode, 2)

        bad_payload = self._run("not json", str(corrupt_spec))
        self.assertEqual(bad_payload.returncode, 2)
        self.assertIn("WRITE_BOUNDARY_GUARD_FAIL_CLOSED", bad_payload.stderr)

    def test_hook_matcher_covers_bash(self) -> None:
        self.assertIn("Bash", isolator.PRETOOL_MATCHER.split("|"))


if __name__ == "__main__":
    unittest.main()
