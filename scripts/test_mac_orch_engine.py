#!/usr/bin/env python3
"""Unit and integration tests for mac-orch Phase 1 & Phase 4 (drivers, engine, CLI)."""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import contextlib
import errno
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import textwrap
import time
import unittest
import unittest.mock
import urllib.error

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import mac_orch  # noqa: E402
from orch import drivers  # noqa: E402
from orch import engine  # noqa: E402
import resource_broker  # noqa: E402


MOCK_ACP_AGENT_SCRIPT = textwrap.dedent(
    """\
    import json
    import sys
    import time

    mode = sys.argv[1] if len(sys.argv) > 1 else "normal"

    def send(obj):
        sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
        sys.stdout.flush()

    session_id = "acp-sess-001"
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get("method")
        req_id = msg.get("id")

        if method == "initialize":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "capabilities": {}}})
        elif method == "initialized":
            continue
        elif method == "session/new":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": session_id}})
        elif method == "session/cancel":
            # Acknowledge cancel by finishing any slow loop on next check
            sys.exit(0)
        elif method == "session/prompt":
            if mode == "slow":
                # Wait until cancelled or interrupted
                for _ in range(200):
                    time.sleep(0.05)
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue

            # Emit streaming update notification
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "chunk-1:"}},
                },
            })
            # Request permission from orchestrator
            target_path = "schemas/contract.json" if mode == "touch_contract" else "src/feature.py"
            send({
                "jsonrpc": "2.0",
                "id": 9001,
                "method": "session/request_permission",
                "params": {
                    "sessionId": session_id,
                    "path": target_path,
                    "options": [
                        {"optionId": "allow-once", "kind": "allow_once"},
                        {"optionId": "reject-once", "kind": "reject_once"},
                    ],
                },
            })
            perm_line = sys.stdin.readline().strip()
            perm_reply = json.loads(perm_line) if perm_line else {}
            perm_res = perm_reply.get("result") or {}
            decision = perm_res.get("decision", "unknown")
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"perm={decision}"}},
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
    """
)


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    git_env.pop("GIT_CONFIG_PARAMETERS", None)
    git_env.pop("GIT_CONFIG_COUNT", None)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "main"], env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "core.excludesFile", "/dev/null"], env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "commit.gpgsign", "false"], env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test User"], env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], env=git_env, check=True, capture_output=True)
    (repo_dir / "schemas").mkdir(parents=True, exist_ok=True)
    (repo_dir / "schemas/contract.json").write_text('{"version": 1}\n', encoding="utf-8")
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-f", "-A"], env=git_env, check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "initial commit"],
        env=git_env,
        check=True,
        capture_output=True,
    )


class AcpStdioDriverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.agent_script = self.root / "mock_acp_agent.py"
        self.agent_script.write_text(MOCK_ACP_AGENT_SCRIPT, encoding="utf-8")
        (self.root / "schemas").mkdir(parents=True, exist_ok=True)
        (self.root / "schemas/contract.json").write_text('{"v": 1}\n', encoding="utf-8")
        (self.root / "src").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_protocol_conformance_across_all_drivers(self) -> None:
        self.assertIsInstance(drivers.OptionalAcpStdioDriver(), drivers.HarnessDriver)
        self.assertIsInstance(drivers.HerdrNativeDriver(herdr_bin="/bin/echo"), drivers.HarnessDriver)
        self.assertIsInstance(drivers.CodexControlDriver(), drivers.HarnessDriver)
        self.assertIsInstance(drivers.LocalCommandDriver(), drivers.HarnessDriver)

    def test_acp_lifecycle_updates_and_allowed_permission(self) -> None:
        drv = drivers.OptionalAcpStdioDriver()
        spec = {
            "run_id": "run-acp-1",
            "slice_id": "s1",
            "driver": "acp",
            "cwd": str(self.root),
            "acp_command": [sys.executable, "-u", str(self.agent_script), "normal"],
            "approval_policy": "never",
            "writable_paths": [str(self.root / "src")],
            "readonly_contracts": [str(self.root / "schemas/contract.json")],
            "initial_prompt": "Build src/feature.py",
        }
        handle = drv.spawn_slice(spec)
        try:
            self.assertEqual(handle.acp_session_id, "acp-sess-001")
            res = drv.wait_turn(handle, timeout_sec=10.0)
            self.assertEqual(res.status, "completed")
            self.assertIn("chunk-1:perm=allow", res.output_tail)
            self.assertEqual(len(res.permission_decisions), 1)
            self.assertTrue(res.permission_decisions[0]["decision"]["approved"])
        finally:
            drv.teardown_slice(handle)

    def test_acp_permission_readonly_boundary_case_denied(self) -> None:
        drv = drivers.OptionalAcpStdioDriver()
        spec = {
            "run_id": "run-acp-2",
            "slice_id": "s2",
            "driver": "acp",
            "cwd": str(self.root),
            "acp_command": [sys.executable, "-u", str(self.agent_script), "touch_contract"],
            "approval_policy": "never",
            "writable_paths": [str(self.root / "src")],
            "readonly_contracts": [str(self.root / "schemas/contract.json")],
            "initial_prompt": "Check contract boundary_case",
        }
        handle = drv.spawn_slice(spec)
        try:
            res = drv.wait_turn(handle, timeout_sec=10.0)
            self.assertEqual(res.status, "completed")
            self.assertIn("perm=deny", res.output_tail)
            self.assertEqual(len(res.permission_decisions), 1)
            self.assertFalse(res.permission_decisions[0]["decision"]["approved"])
            self.assertEqual(
                res.permission_decisions[0]["decision"]["reason"],
                "CONTRACT_READONLY_VIOLATION",
            )
        finally:
            drv.teardown_slice(handle)

    def test_acp_cancel_and_interrupt_escalation(self) -> None:
        drv = drivers.OptionalAcpStdioDriver()
        spec = {
            "run_id": "run-acp-3",
            "slice_id": "s3",
            "driver": "acp",
            "cwd": str(self.root),
            "acp_command": [sys.executable, "-u", str(self.agent_script), "slow"],
            "initial_prompt": "Long running step",
        }
        handle = drv.spawn_slice(spec)
        try:
            info = drv.interrupt_slice(handle, escalate_sigterm=True, grace_sec=0.2)
            self.assertTrue(info["interrupted"])
            self.assertTrue(info["cancel_notified"])
        finally:
            drv.teardown_slice(handle)


class HerdrAndControlDriversTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_herdr_launch_commands_codex_claude_and_agy(self) -> None:
        drv = drivers.HerdrNativeDriver(
            herdr_bin="/opt/homebrew/bin/herdr",
            mg_bin="/Users/lzhs/.local/bin/mg",
            agy_home_bin="/Users/lzhs/.local/bin/agy-home",
        )
        cx_cmd = drv.build_launch_command(
            {
                "slice_id": "s-cx",
                "agent_kind": "codex",
                "station": "chatflowsai-lzhs",
                "model": "gpt-5.4",
                "reasoning_effort": "high",
                "sandbox_mode": "workspace-write",
            },
            initial_prompt="Fix parser edge case",
        )
        self.assertIn("mg cx chatflowsai-lzhs -- -m gpt-5.4", cx_cmd)
        self.assertIn("-c model_reasoning_effort=high", cx_cmd)
        self.assertIn("-c approval_policy=never", cx_cmd)
        self.assertIn("-c sandbox_mode=workspace-write", cx_cmd)
        self.assertIn("--dangerously-bypass-hook-trust", cx_cmd)
        self.assertIn("'Fix parser edge case'", cx_cmd)

        # Missing Codex initial prompt must fail deterministically per R3 rule
        with self.assertRaises(drivers.DriverError) as ctx:
            drv.build_launch_command({"slice_id": "s-cx", "agent_kind": "codex"})
        self.assertEqual(ctx.exception.code, "CODEX_INITIAL_PROMPT_REQUIRED")

        # Long multiline Codex prompt writes prompt file to stay below macOS 1024-byte PTY limit
        long_prompt = "Line1\n" + ("x" * 900)
        cx_long = drv.build_launch_command(
            {"slice_id": "s-long", "agent_kind": "codex", "cwd": str(self.root)},
            initial_prompt=long_prompt,
            prompt_file_dir=self.root,
        )
        self.assertIn("$(cat ", cx_long)
        self.assertTrue((self.root / ".orch-prompt-s-long.txt").is_file())

        cc_cmd = drv.build_launch_command(
            {"slice_id": "s-cc", "agent_kind": "claude", "station": "linxi", "key": "k1"}
        )
        self.assertIn("mg cc linxi -k k1 -- --dangerously-skip-permissions", cc_cmd)

        agy_cmd = drv.build_launch_command({"slice_id": "s-agy", "agent_kind": "agy"})
        self.assertIn("agy-home --dangerously-skip-permissions", agy_cmd)

    def test_herdr_agy_escape_banner_dismissal_and_interrupt_slice(self) -> None:
        calls: list[list[str]] = []
        signals_sent: list[tuple[int, int]] = []
        border = "─" * 119
        footer = "Gemini 4 Carbon (Medium) · acct · 周配额 41% · 5h 66% · 上下文 4.4%"
        banner_screen = f"Auto mode enabled (Press Esc to dismiss)\n{footer}\n"
        clean_empty_screen = "\n".join((border, ">", border, footer))
        read_counter = {"n": 0}

        def fake_runner(argv, **kwargs):
            calls.append(list(argv))
            sub = argv[3:]  # [herdr, --session, S, ...]
            if sub[:2] == ["tab", "create"]:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "result": {
                                "tab": {"tab_id": "w1:t9", "workspace_id": "w1"},
                                "root_pane": {"pane_id": "w1:p9"},
                            }
                        }
                    ),
                    stderr="",
                )
            if sub[:2] == ["pane", "run"]:
                return subprocess.CompletedProcess(argv, 0, stdout='{"result": {"queued": true}}', stderr="")
            if sub[:2] == ["pane", "read"]:
                read_counter["n"] += 1
                out = banner_screen if read_counter["n"] == 1 else clean_empty_screen
                return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")
            if sub[:2] in (["pane", "send-keys"], ["pane", "rename"], ["agent", "rename"], ["pane", "close"]):
                return subprocess.CompletedProcess(argv, 0, stdout='{"result": {}}', stderr="")
            if sub[:2] == ["agent", "prompt"]:
                return subprocess.CompletedProcess(argv, 0, stdout='{"result": {"submitted": true}}', stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

        drv = drivers.HerdrNativeDriver(
            herdr_bin="/mock/herdr",
            runner=fake_runner,
            sleep_fn=lambda _: None,
            killpg_fn=lambda pgid, sig: signals_sent.append((pgid, int(sig))),
        )

        # Protected live session check
        with self.assertRaises(drivers.DriverError) as prot_err:
            drv.spawn_slice({"run_id": "r1", "slice_id": "s1", "herdr_session": "c4-multiagent"})
        self.assertEqual(prot_err.exception.code, "PROTECTED_HERDR_SESSION")

        handle = drv.spawn_slice(
            {
                "run_id": "r1",
                "slice_id": "s-agy",
                "herdr_session": "test-orch-sess",
                "agent_kind": "agy",
                "cwd": str(self.root),
                "pgid": 42424,
            },
            initial_prompt="Inspect module",
        )
        self.assertEqual(handle.pane_id, "w1:p9")
        # Verify Escape was sent before agent prompt
        send_key_idx = next(i for i, c in enumerate(calls) if c[3:6] == ["pane", "send-keys", "w1:p9"] and "Escape" in c)
        prompt_idx = next(i for i, c in enumerate(calls) if c[3:6] == ["agent", "prompt", "w1:p9"])
        self.assertLess(send_key_idx, prompt_idx)

        int_res = drv.interrupt_slice(handle, escalate_sigterm=False)
        self.assertTrue(int_res["interrupted"])
        self.assertTrue(int_res["herdr_ctrl_c"])
        self.assertIn((42424, int(signal.SIGINT)), signals_sent)

    def test_gateway_probe_and_transcript_watcher(self) -> None:
        class FakeResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class FakeOpener:
            def __init__(self, mode: str):
                self.mode = mode

            def open(self, req, timeout=0.5):
                if self.mode == "ok":
                    return FakeResp()
                if self.mode == "503":
                    raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", None, None)
                if self.mode == "eperm":
                    raise urllib.error.URLError(OSError(errno.EPERM, "Operation not permitted"))
                raise urllib.error.URLError(OSError(errno.ECONNREFUSED, "Connection refused"))

        h_ok = drivers.probe_magpie_gateways(
            [("linxi", 3445)], opener_factory=lambda: FakeOpener("ok"), environ={}
        )[0]
        self.assertEqual(h_ok.status, "HEALTHY")

        h_503 = drivers.probe_magpie_gateways(
            [("linxi", 3445)], opener_factory=lambda: FakeOpener("503"), environ={}
        )[0]
        self.assertEqual(h_503.status, "HTTP_OUTAGE")
        self.assertEqual(h_503.http_status, 503)

        h_eperm = drivers.probe_magpie_gateways(
            [("linxi", 3445)], opener_factory=lambda: FakeOpener("eperm"), environ={}
        )[0]
        self.assertEqual(h_eperm.status, "SANDBOX_UNOBSERVED")

        h_sbx_refused = drivers.probe_magpie_gateways(
            [("linxi", 3445)],
            opener_factory=lambda: FakeOpener("refused"),
            environ={"CODEX_SANDBOX": "seatbelt"},
        )[0]
        self.assertEqual(h_sbx_refused.status, "SANDBOX_UNOBSERVED")

        # Transcript incremental byte-offset polling
        tfile = self.root / "transcript.jsonl"
        tfile.write_text('{"type": "message", "text": "step 1 ok"}\n', encoding="utf-8")
        p1 = drivers.TranscriptHealthWatcher.poll(tfile, 0)
        self.assertIsNone(p1["gateway_error"])
        self.assertGreater(p1["offset"], 0)

        with tfile.open("a", encoding="utf-8") as fh:
            fh.write('{"type": "error", "message": "upstream 504 Gateway Timeout"}\n')
        p2 = drivers.TranscriptHealthWatcher.poll(tfile, p1["offset"])
        self.assertEqual(p2["gateway_error"], "HTTP_504")


class EngineWorkflowIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.state_dir = self.base / "state"
        self.broker_root = self.base / "broker"
        _init_git_repo(self.repo)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parallel_slices_contract_implement_verify_merge_done(self) -> None:
        eng = engine.OrchestratorEngine(
            state_dir=self.state_dir,
            broker_root=self.broker_root,
            enforce_disk_gate=False,
        )
        spec = {
            "run_id": "run-e2e-ok",
            "goal": "Add alpha and beta modules cleanly.",
            "repo_root": str(self.repo),
            "base_branch": "main",
            "max_parallel": 2,
            "readonly_contracts": ["schemas/contract.json"],
            "slices": [
                {
                    "slice_id": "alpha",
                    "driver": "local_cmd",
                    "writable_paths": ["alpha.txt"],
                    "implement_cmd": f"{sys.executable} -c \"from pathlib import Path; Path('alpha.txt').write_text('alpha\\n')\"",
                    "gate_cmd": f"{sys.executable} -c \"from pathlib import Path; assert Path('alpha.txt').read_text().strip() == 'alpha'\"",
                },
                {
                    "slice_id": "beta",
                    "driver": "local_cmd",
                    "writable_paths": ["beta.txt"],
                    "implement_cmd": f"{sys.executable} -c \"from pathlib import Path; Path('beta.txt').write_text('beta\\n')\"",
                    "gate_cmd": f"{sys.executable} -c \"from pathlib import Path; assert Path('beta.txt').read_text().strip() == 'beta'\"",
                },
            ],
        }
        state = eng.run_up(spec)
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["stage"], "done")
        self.assertEqual((self.repo / "alpha.txt").read_text(encoding="utf-8").strip(), "alpha")
        self.assertEqual((self.repo / "beta.txt").read_text(encoding="utf-8").strip(), "beta")
        # Ports should differ across parallel slices during isolation and be released after merge
        p_alpha = state["slices"]["alpha"]["port"]
        p_beta = state["slices"]["beta"]["port"]
        self.assertNotEqual(p_alpha, p_beta)
        self.assertEqual(eng.isolator.list_port_leases(), {})

    def test_gate_cmd_failure_halts_before_merge(self) -> None:
        eng = engine.OrchestratorEngine(
            state_dir=self.state_dir,
            broker_root=self.broker_root,
            enforce_disk_gate=False,
        )
        spec = {
            "run_id": "run-gate-fail",
            "goal": "Verify failing gate_cmd blocks merge.",
            "repo_root": str(self.repo),
            "base_branch": "main",
            "slices": [
                {
                    "slice_id": "broken-slice",
                    "driver": "local_cmd",
                    "writable_paths": ["broken.txt"],
                    "implement_cmd": f"{sys.executable} -c \"from pathlib import Path; Path('broken.txt').write_text('x\\n')\"",
                    "gate_cmd": f"{sys.executable} -c \"import sys; sys.stderr.write('unit test failed\\n'); sys.exit(3)\"",
                }
            ],
        }
        state = eng.run_up(spec)
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["slices"]["broken-slice"]["failure_code"], "GATE_CMD_FAILED")
        self.assertFalse((self.repo / "broken.txt").exists())

    def test_contract_synthetic_perturbation_detected_in_verify(self) -> None:
        eng = engine.OrchestratorEngine(
            state_dir=self.state_dir,
            broker_root=self.broker_root,
            enforce_disk_gate=False,
        )
        spec = {
            "run_id": "run-contract-violation",
            "goal": "Detect synthetic_perturbation on readonly contract.",
            "repo_root": str(self.repo),
            "base_branch": "main",
            "readonly_contracts": ["schemas/contract.json"],
            "slices": [
                {
                    "slice_id": "s-perturb",
                    "driver": "local_cmd",
                    "writable_paths": ["out.txt"],
                    "implement_cmd": (
                        f"{sys.executable} -c \"from pathlib import Path; "
                        "Path('schemas/contract.json').write_text('{\\\"version\\\": 99}\\n')\""
                    ),
                    "gate_cmd": "true",
                }
            ],
        }
        state = eng.run_up(spec)
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["slices"]["s-perturb"]["failure_code"], "CONTRACT_READONLY_VIOLATION")

    def test_duration_circuit_breaker_interrupts_runaway_slice(self) -> None:
        eng = engine.OrchestratorEngine(
            state_dir=self.state_dir,
            broker_root=self.broker_root,
            enforce_disk_gate=False,
        )
        spec = {
            "run_id": "run-timeout-cb",
            "goal": "Trip max_duration_seconds circuit breaker cleanly.",
            "repo_root": str(self.repo),
            "base_branch": "main",
            "slices": [
                {
                    "slice_id": "slow-slice",
                    "driver": "local_cmd",
                    "writable_paths": ["slow.txt"],
                    "implement_cmd": f"{sys.executable} -c \"import time; time.sleep(15)\"",
                    "max_duration_seconds": 0.4,
                    "gate_cmd": "true",
                }
            ],
        }
        t0 = time.monotonic()
        state = eng.run_up(spec)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 6.0)
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["slices"]["slow-slice"]["failure_code"], "CIRCUIT_BREAKER_MAX_DURATION")

    def test_blind_review_stage_strips_context_and_blocks_on_blocker(self) -> None:
        eng = engine.OrchestratorEngine(
            state_dir=self.state_dir,
            broker_root=self.broker_root,
            enforce_disk_gate=False,
        )
        checker = self.base / "blind_checker.py"
        checker.write_text(
            textwrap.dedent(
                """\
                import json, os, sys
                bundle = json.loads(open(os.environ["MAC_ORCH_BLIND_BUNDLE"], encoding="utf-8").read())
                assert set(bundle.keys()) == {"mode", "original_goal", "slice_id", "diff"}
                assert "+reviewed_feature" in bundle["diff"]
                if "TRIGGER_BLOCKER" in bundle["original_goal"]:
                    print("BLOCKER: missing edge-case guard")
                    sys.exit(1)
                print("ADVISORY: looks clean")
                """
            ),
            encoding="utf-8",
        )
        spec_block = {
            "run_id": "run-blind-block",
            "goal": "Add feature (TRIGGER_BLOCKER)",
            "repo_root": str(self.repo),
            "base_branch": "main",
            "blind_review": True,
            "blind_review_cmd": f"{sys.executable} {checker}",
            "slices": [
                {
                    "slice_id": "rev-1",
                    "driver": "local_cmd",
                    "writable_paths": ["rev.txt"],
                    "implement_cmd": f"{sys.executable} -c \"from pathlib import Path; Path('rev.txt').write_text('reviewed_feature\\n')\"",
                    "gate_cmd": "true",
                }
            ],
        }
        st_blocked = eng.run_up(spec_block)
        self.assertEqual(st_blocked["status"], "blocked")
        self.assertEqual(st_blocked["slices"]["rev-1"]["failure_code"], "BLIND_REVIEW_BLOCKER")
        self.assertFalse((self.repo / "rev.txt").exists())

    def test_resource_contention_enqueues_waiting_without_crash(self) -> None:
        broker = resource_broker.Broker(self.broker_root)
        try:
            broker.register_standard_resources()
            held = broker.acquire_or_enqueue(
                "existing-holder",
                "",
                "",
                "stata-workbench:17485",
                herdr_session="stata",
                pane_id="w1:p1",
                holder_pid=os.getpid(),
            )
            self.assertEqual(held["status"], "ACTIVE")
        finally:
            broker.db.close()

        eng = engine.OrchestratorEngine(
            state_dir=self.state_dir,
            broker_root=self.broker_root,
            enforce_disk_gate=False,
        )
        spec = {
            "run_id": "run-res-wait",
            "goal": "Queue cleanly when Stata is busy.",
            "repo_root": str(self.repo),
            "base_branch": "main",
            "slices": [
                {
                    "slice_id": "stata-slice",
                    "driver": "local_cmd",
                    "resources": ["stata-workbench:17485"],
                    "writable_paths": ["out.do"],
                    "implement_cmd": "true",
                    "gate_cmd": "true",
                }
            ],
        }
        state = eng.run_up(spec)
        self.assertEqual(state["status"], "blocked")
        self.assertEqual(state["slices"]["stata-slice"]["status"], "waiting_resource")
        self.assertIn("stata-workbench:17485", state["slices"]["stata-slice"]["blocker_zh"])


class MacOrchCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state_dir = self.base / "orch_state"
        self.broker_root = self.base / "broker_state"
        self.repo = self.base / "cli_repo"
        _init_git_repo(self.repo)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(self, *args: str) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        full_argv = [
            "--state-dir",
            str(self.state_dir),
            "--broker-root",
            str(self.broker_root),
            *args,
        ]
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = mac_orch.main(full_argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_status_unicode_wireframe_alignment_and_json(self) -> None:
        # Read-only status before any DB exists must not create state files
        rc, out, _ = self._run_cli("status")
        self.assertEqual(rc, 0)
        self.assertIn("┌", out)
        self.assertIn("├", out)
        self.assertIn("└", out)
        self.assertFalse((self.broker_root / "queue.sqlite3").exists())

        # Every block of table lines must have identical CJK-aware display_width
        current_block: list[str] = []
        blocks: list[list[str]] = []
        for line in out.splitlines():
            if line.startswith(("┌", "│", "├", "└")):
                current_block.append(line)
            elif current_block:
                blocks.append(current_block)
                current_block = []
        if current_block:
            blocks.append(current_block)

        self.assertGreaterEqual(len(blocks), 3)
        for blk in blocks:
            widths = {mac_orch.display_width(row) for row in blk}
            self.assertEqual(len(widths), 1, f"Misaligned table widths {widths} in:\n" + "\n".join(blk))

        rc_json, out_json, _ = self._run_cli("status", "--json")
        self.assertEqual(rc_json, 0)
        parsed = json.loads(out_json)
        self.assertEqual(parsed["schema"], "mac-orch-status-v1")
        self.assertIn("disk", parsed)
        self.assertIn("gateways", parsed)
        self.assertIn("locks", parsed)

    def test_locks_acquire_unlock_reap_and_release_cli(self) -> None:
        rc1, a1_raw, _ = self._run_cli(
            "acquire",
            "--resource",
            "stata-workbench:17485",
            "--task-id",
            "task-a",
            "--holder-pid",
            "99999991",  # non-existent PID -> dead-holder candidate
        )
        self.assertEqual(rc1, 0)
        a1 = json.loads(a1_raw)
        self.assertEqual(a1["status"], "ACTIVE")

        rc2, a2_raw, _ = self._run_cli(
            "acquire",
            "--resource",
            "stata-workbench:17485",
            "--task-id",
            "task-b",
            "--holder-pid",
            str(os.getpid()),
        )
        self.assertEqual(rc2, 0)
        a2 = json.loads(a2_raw)
        self.assertEqual(a2["status"], "WAITING")
        self.assertEqual(a2["position"], 1)

        rc_locks, locks_txt, _ = self._run_cli("locks")
        self.assertEqual(rc_locks, 0)
        self.assertIn("STALE_CANDIDATE", locks_txt)

        # Reap dead-holder ticket -> promotes task-b to ACTIVE
        rc_reap, reap_json, _ = self._run_cli("reap", "--json")
        self.assertEqual(rc_reap, 0)
        reap_data = json.loads(reap_json)
        self.assertEqual(len(reap_data["reclaimed"]), 1)
        self.assertEqual(len(reap_data["promoted"]), 1)
        self.assertEqual(reap_data["promoted"][0]["id"], a2["id"])

        # Release promoted ticket cleanly
        rc_rel, rel_json, _ = self._run_cli("release", "--ticket", a2["id"])
        self.assertEqual(rc_rel, 0)
        self.assertEqual(json.loads(rel_json)["released"]["status"], "RELEASED")

        # Also test manual `unlock` subcommand
        _, a3_raw, _ = self._run_cli(
            "acquire",
            "--resource",
            "rstudio-clauder:default",
            "--task-id",
            "task-c",
            "--holder-pid",
            str(os.getpid()),
        )
        a3 = json.loads(a3_raw)
        rc_un, un_raw, _ = self._run_cli(
            "unlock", "rstudio-clauder:default", "--force", "--reason", "CLI_SMOKE_UNLOCK"
        )
        self.assertEqual(rc_un, 0)
        self.assertEqual(json.loads(un_raw)["unlocked"]["id"], a3["id"])

    def test_init_spec_dry_run_up_no_merge_merge_and_rollback_info(self) -> None:
        spec_file = self.base / "starter-run.json"
        rc_init, _, _ = self._run_cli(
            "init-spec", "--output", str(spec_file), "--repo-root", str(self.repo), "--json"
        )
        self.assertEqual(rc_init, 0)
        self.assertTrue(spec_file.is_file())

        spec_doc = json.loads(spec_file.read_text(encoding="utf-8"))
        spec_doc["run_id"] = "cli-run-01"
        spec_doc["slices"] = [
            {
                "slice_id": "cli-s1",
                "driver": "local_cmd",
                "writable_paths": ["cli_out.txt"],
                "implement_cmd": f"{sys.executable} -c \"from pathlib import Path; Path('cli_out.txt').write_text('ok\\n')\"",
                "gate_cmd": f"{sys.executable} -c \"from pathlib import Path; assert Path('cli_out.txt').is_file()\"",
            }
        ]
        spec_file.write_text(json.dumps(spec_doc, indent=2), encoding="utf-8")

        rc_dry, dry_out, _ = self._run_cli("up", "--spec", str(spec_file), "--dry-run")
        self.assertEqual(rc_dry, 0)
        self.assertEqual(json.loads(dry_out)["status"], "DRY_RUN_OK")

        rc_up, up_out, _ = self._run_cli(
            "up", "--spec", str(spec_file), "--no-merge", "--skip-disk-gate", "--json"
        )
        self.assertEqual(rc_up, 0)
        self.assertEqual(json.loads(up_out)["status"], "ready_to_merge")

        rc_m, m_out, _ = self._run_cli("merge", "--run", "cli-run-01")
        self.assertEqual(rc_m, 0)
        self.assertEqual(json.loads(m_out)["status"], "done")
        self.assertEqual((self.repo / "cli_out.txt").read_text(encoding="utf-8").strip(), "ok")

        rc_rb, rb_out, _ = self._run_cli("rollback-info")
        self.assertEqual(rc_rb, 0)
        self.assertIn(
            "/Users/lzhs/.local/state/multi-agent-collaboration/rollback-v052-20261205/rollback_to_v052.py --apply",
            rb_out,
        )

        rc_top, top_out, _ = self._run_cli("top", "--iterations", "1", "--interval", "0.05")
        self.assertEqual(rc_top, 0)
        self.assertIn("mac-orch top", top_out)

        rc_int, int_out, _ = self._run_cli("interrupt", "--run", "cli-run-01")
        self.assertEqual(rc_int, 0)
        self.assertEqual(json.loads(int_out)["run_id"], "cli-run-01")

    def test_codex_control_driver_mock_rpc_and_socket_mode_check(self) -> None:
        calls: list[tuple[str, dict]] = []

        class FakeDaemonRPC:
            def __init__(self, socket_path=None, timeout=20.0):
                self.socket_path = socket_path

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def request(self, method: str, params=None):
                calls.append((method, dict(params or {})))
                if method == "thread/start":
                    return {"threadId": "thr-001"}
                return {"ok": True}

        sock_path = self.base / "missing.sock"
        self.assertFalse(drivers.CodexControlDriver.is_socket_available(sock_path))

        drv = drivers.CodexControlDriver(socket_path=sock_path, rpc_factory=FakeDaemonRPC)
        with unittest.mock.patch.object(drivers.CodexControlDriver, "is_socket_available", return_value=True):
            handle = drv.spawn_slice(
                {"run_id": "r-rpc", "slice_id": "s-rpc", "cwd": str(self.repo)},
                initial_prompt="Inspect schema mismatch_fixture",
            )
            res = drv.wait_turn(handle, timeout_sec=5.0)
            self.assertEqual(res.status, "completed")
            int_res = drv.interrupt_slice(handle)
            self.assertTrue(int_res["interrupted"])
        self.assertEqual([m for m, _ in calls], ["thread/start", "turn/start", "thread/read", "turn/interrupt"])


if __name__ == "__main__":
    import unittest.mock
    unittest.main()
