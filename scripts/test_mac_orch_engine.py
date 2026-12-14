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
import install_mac_orch  # noqa: E402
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
                    "toolCall": {"toolCallId": "tc-1", "kind": "edit", "locations": [{"path": target_path}]},
                    "options": [
                        {"optionId": "allow-always", "name": "Always", "kind": "allow_always"},
                        {"optionId": "allow-once", "name": "Once", "kind": "allow_once"},
                        {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                    ],
                },
            })
            perm_line = sys.stdin.readline().strip()
            perm_reply = json.loads(perm_line) if perm_line else {}
            outcome = (perm_reply.get("result") or {}).get("outcome") or {}
            decision = outcome.get("optionId") or outcome.get("outcome", "unknown")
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
        self.assertIsInstance(drivers.ClaudeStreamJsonDriver(mg_bin="mg"), drivers.HarnessDriver)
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
            # R3-A4: only allow_once is ever selected, never allow_always.
            self.assertIn("chunk-1:perm=allow-once", res.output_tail)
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
            self.assertIn("perm=reject-once", res.output_tail)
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
        fake_home = self.root / "fake_home"
        shim_dir = fake_home / ".local/bin"
        shim_dir.mkdir(parents=True, exist_ok=True)
        for tool in ("mg", "agy-home", "agy", "herdr"):
            p = shim_dir / tool
            p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            p.chmod(0o755)

        isolated_env = {"HOME": str(fake_home), "PATH": "/usr/bin:/bin"}
        drv = drivers.HerdrNativeDriver(environ=isolated_env)
        self.assertEqual(drv.mg_bin, str(shim_dir / "mg"))
        self.assertEqual(drv.agy_home_bin, str(shim_dir / "agy-home"))
        self.assertEqual(drv.herdr_bin, str(shim_dir / "herdr"))

        # PATH shim takes precedence over HOME fallback, and MAC_ORCH_MG_BIN overrides both
        path_dir = self.root / "path_shims"
        path_dir.mkdir(parents=True, exist_ok=True)
        path_mg = path_dir / "mg"
        path_mg.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path_mg.chmod(0o755)
        self.assertEqual(
            drivers.resolve_tool_bin("mg", "MAC_ORCH_MG_BIN", environ={"HOME": str(fake_home), "PATH": str(path_dir)}),
            str(path_mg),
        )
        self.assertEqual(
            drivers.resolve_tool_bin(
                "mg",
                "MAC_ORCH_MG_BIN",
                environ={"HOME": str(fake_home), "PATH": str(path_dir), "MAC_ORCH_MG_BIN": "/custom/mg-bin"},
            ),
            "/custom/mg-bin",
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
        self.assertNotIn("--dangerously-bypass-hook-trust", cx_cmd)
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

    @unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/mock", "HERDR_SOCKET_PATH": ""})
    @unittest.mock.patch("herdr_endpoint._socket_identity", new=lambda path: (1, 2))
    def test_herdr_agy_escape_banner_dismissal_and_interrupt_slice(self) -> None:
        calls: list[list[str]] = []
        signals_sent: list[tuple[int, int]] = []
        border = "─" * 119
        footer = "Gemini 4 Carbon (Medium) · acct · 周配额 41% · 5h 66% · 上下文 4.4%"
        banner_screen = f"Auto mode enabled (Press Esc to dismiss)\n{footer}\n"
        clean_empty_screen = "\n".join((border, ">", border, footer))
        read_counter = {"n": 0}
        agent_names: dict[str, str] = {}

        def fake_runner(argv, **kwargs):
            calls.append(list(argv))
            sub = argv[3:]  # [herdr, --session, S, ...]
            if sub == ["status", "--json"]:
                client = dict(session="test-orch-sess", protocol=22)
                server = dict(client, running=True, status="running", compatible=True, endpoint_compatible=True,
                              socket="/mock/herdr/sessions/test-orch-sess/herdr.sock")
                return subprocess.CompletedProcess(argv, 0, json.dumps(dict(client=client, server=server)))
            if sub[:2] == ["agent", "rename"]:
                agent_names[sub[2]] = sub[3]
            if sub[:2] == ["agent", "list"]:
                agents = [{"pane_id": p, "name": n} for p, n in agent_names.items()]
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"result": {"agents": agents}}), stderr="")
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

        # R3-B1: an empty composer in a pane now owned by another agent name gets no keys or signals.
        agent_names["w1:p9"] = "someone-else"
        before = len(calls)
        moved = drv.interrupt_slice(handle, escalate_sigterm=False)
        self.assertFalse(moved["interrupted"])
        self.assertEqual(moved["reason"], "PANE_IDENTITY_MISMATCH")
        self.assertFalse(any(c[3:5] == ["pane", "send-keys"] for c in calls[before:]))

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
        broker_init = resource_broker.Broker(self.broker_root)
        try:
            broker_init.register_standard_resources()
        finally:
            broker_init.db.close()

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
        promoted = reap_data["promoted"][0]
        self.assertEqual(promoted["id"], a2["id"])

        # Release promoted ticket cleanly with mandatory lease token
        rc_rel, rel_json, _ = self._run_cli("release", "--ticket", a2["id"], "--token", promoted["token"])
        self.assertEqual(rc_rel, 0)
        self.assertEqual(json.loads(rel_json)["released"]["status"], "RELEASED")

        # Owner-authenticated non-forced `unlock --token` subcommand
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
            "unlock", "rstudio-clauder:default", "--token", a3["token"], "--reason", "CLI_SMOKE_UNLOCK"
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

        # R3-B4: --skip-disk-gate is refused outside the explicit test switch.
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MAC_ORCH_ALLOW_MISSING_DISK_GATE", None)
            rc_skip, _, skip_err = self._run_cli(
                "up", "--spec", str(spec_file), "--no-merge", "--skip-disk-gate", "--json"
            )
        self.assertEqual(rc_skip, 2)
        self.assertIn("SKIP_DISK_GATE_TEST_ONLY", skip_err)

        gate_env = {
            "MAC_ORCH_ALLOW_MISSING_DISK_GATE": "1",
            "MAC_ORCH_DISK_GATE_BIN": str(self.base / "no-such-agent-goal-disk"),
        }
        with unittest.mock.patch.dict(os.environ, gate_env):
            rc_up, up_out, _ = self._run_cli(
                "up", "--spec", str(spec_file), "--no-merge", "--skip-disk-gate", "--json"
            )
            self.assertEqual(rc_up, 0)
            self.assertEqual(json.loads(up_out)["status"], "ready_to_merge")

            rc_m, m_out, _ = self._run_cli("merge", "--run", "cli-run-01")
        self.assertEqual(rc_m, 0)
        self.assertEqual(json.loads(m_out)["status"], "done")
        self.assertEqual((self.repo / "cli_out.txt").read_text(encoding="utf-8").strip(), "ok")
        # R3-B4: the detached `_integration` checkout is removed when the merge run finishes.
        self.assertFalse((self.repo / ".worktrees" / "cli-run-01" / "_integration").exists())

        rc_rb, rb_out, _ = self._run_cli("rollback-info")
        self.assertEqual(rc_rb, 0)
        self.assertIn("rollback_to_v052.py --apply", rb_out)
        # R3-A10: the queue-db restore is listed only as a warned, non-default command.
        self.assertIn("不推荐", rb_out)
        self.assertLess(rb_out.index("不推荐"), rb_out.index("--restore-queue-db"))

        rc_top, top_out, _ = self._run_cli("top", "--iterations", "1", "--interval", "0.05")
        self.assertEqual(rc_top, 0)
        self.assertIn("mac-orch top", top_out)

        rc_int, int_out, _ = self._run_cli("interrupt", "--run", "cli-run-01")
        self.assertEqual(rc_int, 0)
        self.assertEqual(json.loads(int_out)["run_id"], "cli-run-01")

    def test_codex_control_driver_mock_rpc_and_socket_mode_check(self) -> None:
        calls: list[tuple[str, dict]] = []
        polls = {"n": 0}

        class FakeDaemonRPC:
            def __init__(self, socket_path=None, timeout=20.0):
                self.socket_path = socket_path

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def request(self, method: str, params=None):
                calls.append((method, dict(params or {})))
                # Shapes follow codex-rs app-server-protocol v2 (ThreadStartResponse / TurnStartResponse).
                if method == "thread/start":
                    return {"thread": {"id": "thr-001", "path": "", "status": {"type": "idle"}}}
                if method == "turn/start":
                    return {"turn": {"id": "turn-1", "status": "inProgress"}}
                if method == "thread/turns/list":
                    polls["n"] += 1
                    status = "inProgress" if polls["n"] == 1 else "completed"
                    return {"data": [{"id": "turn-1", "status": status}]}
                return {}

        sock_path = self.base / "missing.sock"
        self.assertFalse(drivers.CodexControlDriver.is_socket_available(sock_path))

        drv = drivers.CodexControlDriver(socket_path=sock_path, rpc_factory=FakeDaemonRPC, sleep_fn=lambda _: None)
        with unittest.mock.patch.object(drivers.CodexControlDriver, "is_socket_available", return_value=True):
            handle = drv.spawn_slice(
                {"run_id": "r-rpc", "slice_id": "s-rpc", "cwd": str(self.repo)},
                initial_prompt="Inspect schema mismatch_fixture",
            )
            self.assertEqual(handle.rpc_thread_id, "thr-001")
            res = drv.wait_turn(handle, timeout_sec=5.0)
            # R3-A3: an inProgress turn is not "completed"; the driver polls until the turn settles.
            self.assertEqual(res.status, "completed")
            self.assertEqual(polls["n"], 2)
            int_res = drv.interrupt_slice(handle)
            self.assertTrue(int_res["interrupted"])
        self.assertEqual(
            [m for m, _ in calls],
            ["thread/start", "turn/start", "thread/turns/list", "thread/turns/list", "turn/interrupt"],
        )
        self.assertEqual(calls[1][1]["threadId"], "thr-001")
        self.assertEqual(calls[-1][1], {"threadId": "thr-001", "turnId": "turn-1"})


class R2HardeningDriversAndStreamJsonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.fake_home = self.base / "home"
        self.bin_dir = self.fake_home / ".local/bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.mg_shim = self.bin_dir / "mg"
        self._write_mg_stream_shim()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_mg_stream_shim(self) -> None:
        shim_code = textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json
            import os
            from pathlib import Path
            import sys
            import time

            # Record exact argv for verification
            argv_log = os.environ.get("MOCK_MG_ARGV_LOG")
            if argv_log:
                Path(argv_log).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")

            mode = os.environ.get("MOCK_CLAUDE_MODE", "normal")
            if mode == "write_file":
                Path("stream_created.txt").write_text("from_claude_stream_json\\n", encoding="utf-8")

            def emit(obj):
                sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\\n")
                sys.stdout.flush()

            emit({{"type": "system", "subtype": "init", "session_id": "cc-stream-001"}})
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                user_msg = json.loads(line)
                if mode == "slow":
                    for _ in range(200):
                        time.sleep(0.05)
                # Replay user message (--replay-user-messages)
                emit(user_msg)
                prompt_text = ((user_msg.get("message") or {{}}).get("content") or "")
                if mode == "503":
                    emit({{
                        "type": "result",
                        "subtype": "error_during_execution",
                        "is_error": True,
                        "session_id": "cc-stream-001",
                        "result": "API Error: 503 Service Unavailable",
                    }})
                    continue
                emit({{
                    "type": "assistant",
                    "session_id": "cc-stream-001",
                    "message": {{
                        "role": "assistant",
                        "content": [{{"type": "text", "text": f"handled:{{prompt_text}}"}}],
                    }},
                }})
                emit({{
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "session_id": "cc-stream-001",
                    "result": f"handled:{{prompt_text}}",
                }})
            """
        )
        self.mg_shim.write_text(shim_code, encoding="utf-8")
        self.mg_shim.chmod(0o755)

    def test_claude_stream_json_driver_path_shim_multi_turn_tee_outage_and_interrupt(self) -> None:
        work_dir = self.base / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        argv_log = self.base / "mg_argv.json"
        tee_log = self.base / "claude_tee.jsonl"

        shim_env = {
            **os.environ,
            "HOME": str(self.fake_home),
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '')}",
            "MOCK_MG_ARGV_LOG": str(argv_log),
        }
        drv = drivers.ClaudeStreamJsonDriver(environ=shim_env)
        self.assertEqual(drv.mg_bin, str(self.mg_shim))

        handle = drv.spawn_slice(
            {
                "run_id": "r-csj",
                "slice_id": "s-csj",
                "driver": "claude_stream_json",
                "station": "linxi",
                "key": "team-k",
                "cwd": str(work_dir),
                "stream_log_path": str(tee_log),
                "initial_prompt": "turn-one",
            }
        )
        try:
            res1 = drv.wait_turn(handle, timeout_sec=10.0)
            self.assertEqual(res1.status, "completed")
            self.assertIn("handled:turn-one", res1.output_tail)
            self.assertEqual(handle.metadata.get("claude_session_id"), "cc-stream-001")

            recorded_argv = json.loads(argv_log.read_text(encoding="utf-8"))
            self.assertEqual(
                recorded_argv[:10],
                [
                    "cc",
                    "linxi",
                    "-k",
                    "team-k",
                    "--",
                    "-p",
                    "--input-format",
                    "stream-json",
                    "--output-format",
                    "stream-json",
                ],
            )
            self.assertIn("--verbose", recorded_argv)
            self.assertIn("--replay-user-messages", recorded_argv)
            self.assertIn("--dangerously-skip-permissions", recorded_argv)

            # Second turn over same live stream-json process without screen-scraping
            drv.send_turn(handle, "turn-two")
            res2 = drv.wait_turn(handle, timeout_sec=10.0)
            self.assertEqual(res2.status, "completed")
            self.assertIn("handled:turn-two", res2.output_tail)
            self.assertTrue(tee_log.is_file())
            self.assertGreaterEqual(len(tee_log.read_text(encoding="utf-8").splitlines()), 5)
        finally:
            drv.teardown_slice(handle)

        # 503 gateway outage classification
        drv_503 = drivers.ClaudeStreamJsonDriver(environ={**shim_env, "MOCK_CLAUDE_MODE": "503"})
        h_503 = drv_503.spawn_slice(
            {"run_id": "r-503", "slice_id": "s-503", "cwd": str(work_dir), "initial_prompt": "probe"}
        )
        try:
            r_503 = drv_503.wait_turn(h_503, timeout_sec=10.0)
            self.assertEqual(r_503.status, "gateway_outage")
            self.assertEqual(r_503.gateway_error, "HTTP_503")
        finally:
            drv_503.teardown_slice(h_503)

        # Deterministic SIGINT -> SIGTERM process-group interrupt
        drv_slow = drivers.ClaudeStreamJsonDriver(environ={**shim_env, "MOCK_CLAUDE_MODE": "slow"})
        h_slow = drv_slow.spawn_slice(
            {"run_id": "r-slow", "slice_id": "s-slow", "cwd": str(work_dir), "initial_prompt": "sleep"}
        )
        try:
            int_info = drv_slow.interrupt_slice(h_slow, escalate_sigterm=True, grace_sec=0.1)
            self.assertTrue(int_info["interrupted"])
            self.assertTrue(int_info["sigint_sent"])
        finally:
            drv_slow.teardown_slice(h_slow)

    def test_engine_end_to_end_with_claude_stream_json_driver(self) -> None:
        repo = self.base / "csj_repo"
        _init_git_repo(repo)
        shim_env = {
            **os.environ,
            "HOME": str(self.fake_home),
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '')}",
            "MOCK_CLAUDE_MODE": "write_file",
        }
        eng = engine.OrchestratorEngine(
            state_dir=self.base / "state",
            broker_root=self.base / "broker",
            driver_factory=lambda s: drivers.select_driver(s, environ=shim_env),
            enforce_disk_gate=False,
        )
        spec = {
            "run_id": "run-csj-e2e",
            "goal": "Verify claude_stream_json driver in OrchestratorEngine.",
            "repo_root": str(repo),
            "base_branch": "main",
            "slices": [
                {
                    "slice_id": "csj-1",
                    "driver": "claude_stream_json",
                    "station": "linxi",
                    "writable_paths": ["stream_created.txt"],
                    "initial_prompt": "Create stream_created.txt",
                    "gate_cmd": f"{sys.executable} -c \"from pathlib import Path; assert Path('stream_created.txt').is_file()\"",
                }
            ],
        }
        state = eng.run_up(spec)
        self.assertEqual(state["status"], "done")
        self.assertEqual(
            (repo / "stream_created.txt").read_text(encoding="utf-8").strip(),
            "from_claude_stream_json",
        )

    def test_herdr_interrupt_preserves_unsubmitted_draft_and_wait_turn_separates_timeout(self) -> None:
        border = "─" * 119
        footer = "Gemini 4 Carbon (Medium) · acct · 周配额 41% · 5h 66% · 上下文 4.4%"
        draft_screen = "\n".join((border, "> UNSUBMITTED_HUMAN_DRAFT", border, footer))
        calls: list[list[str]] = []
        signals: list[tuple[int, int]] = []

        def runner_with_draft_and_timeout(argv, **kwargs):
            calls.append(list(argv))
            sub = argv[3:]
            if sub[:2] == ["pane", "read"]:
                return subprocess.CompletedProcess(argv, 0, stdout=draft_screen, stderr="")
            if sub[:2] == ["pane", "send-keys"]:
                return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")
            if sub[:2] == ["agent", "wait"]:
                # Simulate rc=0 JSON payload reporting timeout/still-working (must NOT become 'completed'!)
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"result": {"status": "timeout", "timed_out": True}}),
                    stderr="",
                )
            return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

        drv = drivers.HerdrNativeDriver(
            herdr_bin="/mock/herdr",
            mg_bin="mg",
            runner=runner_with_draft_and_timeout,
            sleep_fn=lambda _: None,
            killpg_fn=lambda pgid, sig: signals.append((pgid, int(sig))),
        )
        handle = drivers.SliceHandle(
            run_id="r-h",
            slice_id="s-h",
            driver_kind="herdr",
            agent_kind="agy",
            cwd=str(self.base),
            herdr_session="test-sess",
            pane_id="w1:p2",
            pgid=51515,
        )

        # 1) Unsubmitted draft must block C-c and SIGINT when force=False
        preserved = drv.interrupt_slice(handle, force=False)
        self.assertFalse(preserved["interrupted"])
        self.assertTrue(preserved["draft_preserved"])
        self.assertEqual(preserved["reason"], "COMPOSER_NOT_EMPTY")
        self.assertEqual(signals, [])
        self.assertFalse(any(c[3:5] == ["pane", "send-keys"] for c in calls))

        # 1b) R3-B1: a failed screen read (check-draft unknown) is not an empty composer either
        def runner_read_fails(argv, **kwargs):
            calls.append(list(argv))
            if argv[3:5] == ["pane", "read"]:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="read failed")
            return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

        drv_unknown = drivers.HerdrNativeDriver(
            herdr_bin="/mock/herdr",
            mg_bin="mg",
            runner=runner_read_fails,
            sleep_fn=lambda _: None,
            killpg_fn=lambda pgid, sig: signals.append((pgid, int(sig))),
        )
        unknown = drv_unknown.interrupt_slice(handle, force=False)
        self.assertFalse(unknown["interrupted"])
        self.assertEqual(unknown["reason"], "COMPOSER_NOT_EMPTY")
        self.assertEqual(unknown["compose_report"]["compose_state"], "unknown")
        self.assertEqual(signals, [])
        self.assertFalse(any(c[3:5] == ["pane", "send-keys"] for c in calls))

        # 2) force=True overrides draft check when explicitly forced
        forced = drv.interrupt_slice(handle, force=True)
        self.assertTrue(forced["interrupted"])
        self.assertFalse(forced["draft_preserved"])
        self.assertIn((51515, int(signal.SIGINT)), signals)

        # 3) wait_turn must classify agent wait timeout distinctly as status='timeout'
        wait_res = drv.wait_turn(handle, timeout_sec=0.5)
        self.assertEqual(wait_res.status, "timeout")
        self.assertNotEqual(wait_res.status, "completed")

    def test_engine_explicit_resource_registration_and_token_release(self) -> None:
        repo = self.base / "res_repo"
        _init_git_repo(repo)
        broker_dir = self.base / "explicit_broker"
        state_dir = self.base / "explicit_state"

        # Register standard resources explicitly before running engine
        b = resource_broker.Broker(broker_dir)
        try:
            b.register_standard_resources()
        finally:
            b.db.close()

        eng = engine.OrchestratorEngine(
            state_dir=state_dir,
            broker_root=broker_dir,
            enforce_disk_gate=False,
        )
        spec = {
            "run_id": "run-explicit-res",
            "goal": "Acquire and release explicit standard resource with token.",
            "repo_root": str(repo),
            "base_branch": "main",
            "slices": [
                {
                    "slice_id": "s-stata",
                    "driver": "local_cmd",
                    "agent_kind": "claude",
                    "resources": ["stata-workbench:17485"],
                    "writable_paths": ["done.txt"],
                    "implement_cmd": f"{sys.executable} -c \"from pathlib import Path; Path('done.txt').write_text('1\\n')\"",
                    "gate_cmd": "true",
                }
            ],
        }
        res_state = eng.run_up(spec)
        self.assertEqual(res_state["status"], "done")

        b_check = resource_broker.Broker(broker_dir)
        try:
            snap = b_check.list_locks_snapshot()
            self.assertEqual(snap["active_count"], 0)
        finally:
            b_check.db.close()

    def test_install_mac_orch_check_dry_run_human_gate_and_sandbox_apply(self) -> None:
        sandbox_home = self.base / "install_sandbox_home"
        real_home = self.base / "simulated_real_home"
        real_home.mkdir(parents=True, exist_ok=True)
        src_script = SCRIPTS_DIR / "mac_orch.py"

        # 1) Read-only --check creates zero files or directories
        chk = install_mac_orch.check_installation(
            home_dir=sandbox_home,
            bin_dir=sandbox_home / ".local/bin",
            source_script=src_script,
        )
        self.assertEqual(chk["status"], "NOT_INSTALLED")
        self.assertFalse(sandbox_home.exists())

        # 2) Agent environment targeting live real_home without human approval is blocked
        with self.assertRaises(install_mac_orch.InstallError) as err:
            install_mac_orch.apply_installation(
                home_dir=real_home,
                bin_dir=real_home / ".local/bin",
                source_script=src_script,
                real_home=real_home,
                environ={"HERDR_ENV": "1"},
                stdin_isatty=True,
                stdout_isatty=True,
            )
        self.assertEqual(err.exception.code, "HUMAN_APPROVAL_REQUIRED")

        # 3) --dry-run CLI performs zero writes
        out_dry = io.StringIO()
        with contextlib.redirect_stdout(out_dry):
            rc_dry = install_mac_orch.main(["--home", str(sandbox_home), "--dry-run"])
        self.assertEqual(rc_dry, 0)
        self.assertFalse(json.loads(out_dry.getvalue())["writes_performed"])
        self.assertFalse(sandbox_home.exists())

        # 4) Isolated sandbox --apply --yes writes wrapper under install.lock & verifies entrypoint smoke
        out_app = io.StringIO()
        with contextlib.redirect_stdout(out_app):
            rc_app = install_mac_orch.main(["--home", str(sandbox_home), "--apply", "--yes"])
        self.assertEqual(rc_app, 0)
        receipt = json.loads(out_app.getvalue())
        self.assertEqual(receipt["status"], "INSTALLED_AND_VERIFIED")
        self.assertTrue(receipt["evidence_layers"]["file_written"])
        self.assertTrue(receipt["evidence_layers"]["entrypoint_smoke_passed"])
        self.assertTrue((sandbox_home / ".local/state/multi-agent-collaboration/install.lock").is_file())
        self.assertTrue((sandbox_home / ".local/bin/mac-orch").is_file())


if __name__ == "__main__":
    unittest.main()
