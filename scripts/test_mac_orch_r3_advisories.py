#!/usr/bin/env python3
"""Regression tests for the PR #124 R3 advisories fixed in v0.6.1 (R3-A5 turn boundary, R3-A9 turns/resume) and gate reuse."""
from __future__ import annotations

import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from orch import drivers  # noqa: E402
from orch import engine  # noqa: E402
from orch import workspace_isolator as isolator  # noqa: E402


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
        ("user.name", "A9 Tester"),
        ("user.email", "a9@example.local"),
        ("commit.gpgsign", "false"),
        ("core.excludesFile", "/dev/null"),
    ):
        _git(repo, "config", key, val)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


class TimelineHerdr:
    """Fake `herdr` CLI whose agent state follows `timeline` [(t, state)] on a fake clock.

    Before the first entry the pane has no detected agent (`agent_not_found`). Replies use the
    herdr 0.9.x shapes: result.agent.agent_status on a match, error.code=timeout otherwise.
    """

    def __init__(self, clock: FakeClock, timeline: list[tuple[float, str]]):
        self.clock = clock
        self.timeline = timeline
        self.calls: list[list[str]] = []

    def state_at(self, t: float) -> str | None:
        state = None
        for start, value in self.timeline:
            if start <= t:
                state = value
        return state

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        sub = list(argv[3:])  # strip "<bin> --session <name>"
        if sub[:2] == ["agent", "wait"]:
            until = [sub[i + 1] for i, a in enumerate(sub) if a == "--until"]
            end = self.clock.t + int(sub[sub.index("--timeout") + 1]) / 1000.0
            if self.state_at(self.clock.t) is None:
                return subprocess.CompletedProcess(
                    argv, 1, stdout=json.dumps({"error": {"code": "agent_not_found", "message": "not found"}}), stderr=""
                )
            for t in [self.clock.t] + [s for s, _ in self.timeline if self.clock.t < s <= end]:
                state = self.state_at(t)
                if state in until:
                    self.clock.t = t
                    body = {"result": {"agent": {"agent_status": state, "pane_id": "w9:p3"}, "type": "agent_info"}}
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(body), stderr="")
            self.clock.t = end
            return subprocess.CompletedProcess(
                argv, 1, stdout=json.dumps({"error": {"code": "timeout", "message": "timed out"}}), stderr=""
            )
        if sub[:2] == ["pane", "read"]:
            return subprocess.CompletedProcess(argv, 0, stdout="agent output tail\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")


class HerdrTurnBoundaryTests(unittest.TestCase):
    """R3-A5: an agent that is idle before it picks up the prompt has not finished a turn."""

    def _wait(self, timeline, *, grace=30.0, timeout=600.0):
        clock = FakeClock()
        fake = TimelineHerdr(clock, timeline)
        drv = drivers.HerdrNativeDriver(herdr_bin="/mock/herdr", mg_bin="mg", runner=fake, sleep_fn=clock.sleep)
        handle = drivers.SliceHandle(
            run_id="r", slice_id="s1", driver_kind="herdr", agent_kind="claude", cwd="/tmp",
            herdr_session="orch-work", pane_id="w9:p3", metadata={"turn_start_grace_sec": grace},
        )
        with patch.object(drivers, "time", types.SimpleNamespace(monotonic=clock.monotonic)):
            res = drv.wait_turn(handle, timeout_sec=timeout)
        return res, fake

    def test_idle_before_the_turn_is_not_completion(self) -> None:
        # Before the fix this returned completed/SETTLED_IDLE at t=0.
        res, fake = self._wait([(0.0, "idle"), (2.0, "working"), (6.0, "idle")])
        self.assertEqual((res.status, res.exit_reason), ("completed", "SETTLED_IDLE"))
        self.assertEqual(res.elapsed_seconds, 6.0)
        first_wait = next(c for c in fake.calls if c[3:5] == ["agent", "wait"])
        self.assertEqual(first_wait[first_wait.index("--until") + 1], "working")

    def test_no_turn_within_grace_is_an_error_not_completion(self) -> None:
        res, _ = self._wait([(0.0, "idle")], grace=10.0)
        self.assertEqual((res.status, res.exit_reason), ("error", "TURN_NOT_STARTED"))
        self.assertGreaterEqual(res.elapsed_seconds, 10.0)
        self.assertLess(res.elapsed_seconds, 12.0)

    def test_pane_without_detected_agent_reports_agent_not_detected(self) -> None:
        res, _ = self._wait([], grace=5.0)
        self.assertEqual((res.status, res.exit_reason), ("error", "AGENT_NOT_DETECTED"))

    def test_agent_detected_late_after_launch_still_completes(self) -> None:
        res, _ = self._wait([(3.0, "idle"), (5.0, "working"), (9.0, "idle")])
        self.assertEqual((res.status, res.elapsed_seconds), ("completed", 9.0))

    def test_blocked_before_start_is_blocked(self) -> None:
        res, _ = self._wait([(0.0, "idle"), (1.0, "blocked")])
        self.assertEqual((res.status, res.exit_reason), ("blocked", "AGENT_BLOCKED_ON_INPUT"))

    def test_long_turn_hits_the_deadline_as_timeout(self) -> None:
        res, _ = self._wait([(0.0, "idle"), (1.0, "working")], timeout=40.0)
        self.assertEqual((res.status, res.exit_reason), ("timeout", "WAIT_TURN_DEADLINE_EXCEEDED"))

    def test_follow_up_turn_ignores_records_written_before_its_prompt(self) -> None:
        # PR #129 review A1: a late record of turn 1 lands after its wait returned and the agent never
        # picks up turn 2. Before send_turn moved the baseline, that record counted as turn 2's start.
        clock = FakeClock()
        fake = TimelineHerdr(clock, [(0.0, "idle")])
        drv = drivers.HerdrNativeDriver(herdr_bin="/mock/herdr", mg_bin="mg", runner=fake, sleep_fn=clock.sleep)
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "t.jsonl"
            transcript.write_text('{"type": "assistant", "message": "turn one"}\n', encoding="utf-8")
            handle = drivers.SliceHandle(
                run_id="r", slice_id="s1", driver_kind="herdr", agent_kind="claude", cwd=tmp,
                herdr_session="orch-work", pane_id="w9:p3", transcript_path=str(transcript),
                transcript_offset=transcript.stat().st_size, metadata={"turn_start_grace_sec": 10.0},
            )
            with transcript.open("a", encoding="utf-8") as fh:
                fh.write('{"type": "assistant", "message": "late tail of turn one"}\n')
            with patch.object(drv, "_wait_composer_empty", return_value={"compose_state": "empty"}), \
                    patch.object(drivers, "time", types.SimpleNamespace(monotonic=clock.monotonic)):
                drv.send_turn(handle, "repair turn")
                self.assertEqual(handle.transcript_offset, transcript.stat().st_size)
                res = drv.wait_turn(handle, timeout_sec=600.0)
        self.assertEqual((res.status, res.exit_reason), ("error", "TURN_NOT_STARTED"))


def _spawn_runner(calls: list[list[str]], *, foreground: str):
    """Fake herdr for spawn_slice; `foreground` is the pane's foreground program ("zsh" = idle shell)."""

    def runner(argv, **kwargs):
        calls.append(list(argv))
        sub = list(argv[3:])
        if sub[:2] == ["pane", "process-info"]:
            fg_pid = 100 if foreground == "zsh" else 200
            info = {"pane_id": "w9:p3", "shell_pid": 100, "foreground_process_group_id": fg_pid,
                    "foreground_processes": [{"name": foreground, "pid": fg_pid}]}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"result": {"process_info": info}}), stderr="")
        if sub[:2] == ["tab", "create"]:
            body = {"result": {"tab": {"tab_id": "w9:t2", "workspace_id": "w9"}, "root_pane": {"pane_id": "w9:p8"}}}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(body), stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    return runner


class ExternalPaneTests(unittest.TestCase):
    """R3-A5: a caller-supplied pane must be an idle shell and keeps its owner's name."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _spawn(self, foreground: str, *, pane_id: str = "w9:p3"):
        calls: list[list[str]] = []
        drv = drivers.HerdrNativeDriver(
            herdr_bin="/mock/herdr", mg_bin="mg", runner=_spawn_runner(calls, foreground=foreground),
            sleep_fn=lambda _: None, transcript_watcher=drivers.TranscriptHealthWatcher(home=self.base),
        )
        spec = {"run_id": "r", "slice_id": "s1", "agent_kind": "codex", "herdr_session": "orch-work",
                "pane_id": pane_id, "cwd": str(self.base), "initial_prompt": "Implement module_a"}
        try:
            return drv.spawn_slice(spec), calls
        except drivers.DriverError as exc:
            return exc, calls

    def test_pane_running_an_agent_is_refused_before_any_input(self) -> None:
        exc, calls = self._spawn("agy.real")
        self.assertIsInstance(exc, drivers.DriverError)
        self.assertEqual(exc.code, "EXTERNAL_PANE_BUSY")
        self.assertEqual([c[3:5] for c in calls], [["pane", "process-info"]])

    def test_idle_shell_pane_is_used_without_renaming_it(self) -> None:
        handle, calls = self._spawn("zsh")
        subs = [c[3:5] for c in calls]
        self.assertIn(["pane", "run"], subs)
        self.assertNotIn(["pane", "rename"], subs)
        self.assertFalse(handle.metadata["owned_pane"])

    def test_pane_created_by_mac_orch_is_still_named(self) -> None:
        handle, calls = self._spawn("zsh", pane_id="")
        subs = [c[3:5] for c in calls]
        self.assertNotIn(["pane", "process-info"], subs)
        self.assertIn(["pane", "rename"], subs)
        self.assertEqual(handle.pane_id, "w9:p8")


GATE_SCRIPT = """\
import os, pathlib, sys
log, rel, want = sys.argv[1:4]
with open(log, "a", encoding="utf-8") as fh:
    fh.write(os.environ.get("MAC_ORCH_SLICE_ID", "?") + "\\n")
path = pathlib.Path(rel)
have = path.read_text(encoding="utf-8").strip() if path.exists() else ""
print("have=" + have)
sys.exit(0 if have == want else 1)
"""


def writes(rel: str, text: str):
    """Scripted turn: the agent writes `text` to `rel` in its worktree and finishes."""

    def act(cwd: Path) -> drivers.TurnResult:
        (cwd / rel).parent.mkdir(parents=True, exist_ok=True)
        (cwd / rel).write_text(text, encoding="utf-8")
        return drivers.TurnResult(status="completed", exit_reason="FAKE_DONE")

    return act


def outage(cwd: Path) -> drivers.TurnResult:
    return drivers.TurnResult(status="gateway_outage", exit_reason="TRANSCRIPT_HTTP_503", gateway_error="HTTP_503")


class ScriptedDriver:
    """In-process driver: each wait_turn runs the next scripted turn inside the slice worktree."""

    def __init__(self, turns, *, followup: bool = True, handle_fields: dict | None = None):
        self.turns = list(turns)
        self.followup = followup
        self.handle_fields = {"driver_kind": "scripted", "agent_kind": "scripted", **(handle_fields or {})}
        self.prompts: list[str] = []

    def spawn_slice(self, slice_spec, *, initial_prompt=None):
        self.prompts.append(str(initial_prompt or ""))
        return drivers.SliceHandle(run_id=str(slice_spec["run_id"]), slice_id=str(slice_spec["slice_id"]),
                                   cwd=str(slice_spec["cwd"]), **self.handle_fields)

    def send_turn(self, handle, prompt):
        if not self.followup:
            raise drivers.DriverError("CODEX_COMPOSER_SEND_FORBIDDEN", "no follow-up turns over this driver")
        self.prompts.append(prompt)
        return {"submitted": True}

    def wait_turn(self, handle, *, timeout_sec=120.0):
        return self.turns.pop(0)(Path(handle.cwd))

    def interrupt_slice(self, handle, **kwargs):
        return {"interrupted": True}


class _EngineCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()
        self.repo = self.base / "repo"
        _init_repo(self.repo)
        self.gate = self.base / "gate.py"
        self.gate.write_text(GATE_SCRIPT, encoding="utf-8")
        self.gate_log = self.base / "gate.log"
        self.queue: dict[str, list[ScriptedDriver]] = {}
        self.spawned: list[str] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def engine(self, factory=None) -> engine.OrchestratorEngine:
        def scripted(spec):
            sid = str(spec.get("slice_id") or "")
            self.spawned.append(sid)
            return self.queue[sid].pop(0)

        return engine.OrchestratorEngine(state_dir=self.base / "state", broker_root=self.base / "broker",
                                         driver_factory=factory or scripted, enforce_disk_gate=False)

    def gate_cmd(self, rel: str, want: str) -> list[str]:
        return [sys.executable, "-B", str(self.gate), str(self.gate_log), rel, want]

    def gate_runs(self) -> list[str]:
        return self.gate_log.read_text(encoding="utf-8").split() if self.gate_log.exists() else []

    def slice(self, sid: str, rel: str, want: str, **extra) -> dict:
        return {"slice_id": sid, "driver": "local_cmd", "writable_paths": [rel], "initial_prompt": f"write {rel}",
                "gate_cmd": self.gate_cmd(rel, want), **extra}

    def spec(self, run_id: str, *slices: dict, **extra) -> dict:
        return {"run_id": run_id, "repo_root": str(self.repo), "base_branch": "main", "max_parallel": 1,
                "slices": list(slices), **extra}

    def main_file(self, rel: str) -> str:
        return _git(self.repo, "show", f"main:{rel}")


class MaxTurnsTests(_EngineCase):
    """R3-A9: max_turns counts real turns; extra turns only carry a failed gate back to the agent."""

    def test_failed_gate_goes_back_to_the_agent_while_turns_remain(self) -> None:
        drv = ScriptedDriver([writes("src/a.py", "A = 0\n"), writes("src/a.py", "A = 2\n")])
        self.queue["s1"] = [drv]
        res = self.engine().run_up(self.spec("r-turns", self.slice("s1", "src/a.py", "A = 2", max_turns=2)))
        self.assertEqual(res["status"], "done")
        self.assertEqual(res["slices"]["s1"]["turns_used"], 2)
        self.assertEqual(len(drv.prompts), 2)
        self.assertIn("第 2/2 轮", drv.prompts[1])
        self.assertIn("have=A = 0", drv.prompts[1])
        self.assertEqual(self.main_file("src/a.py"), "A = 2")
        # Two verify runs (fail, pass); the merge reuses the passing one on the unmoved base.
        self.assertEqual(self.gate_runs(), ["s1", "s1"])

    def test_default_is_one_turn_and_a_failed_gate_fails_the_slice(self) -> None:
        drv = ScriptedDriver([writes("src/a.py", "A = 0\n")])
        self.queue["s1"] = [drv]
        res = self.engine().run_up(self.spec("r-one", self.slice("s1", "src/a.py", "A = 2")))
        sdoc = res["slices"]["s1"]
        self.assertEqual((res["status"], sdoc["failure_code"]), ("failed", "GATE_CMD_FAILED"))
        self.assertEqual(sdoc["blocker_zh"], "验收门禁未通过 (退出码 1)")
        self.assertEqual(len(drv.prompts), 1)

    def test_driver_without_follow_up_turns_fails_with_the_reason(self) -> None:
        self.queue["s1"] = [ScriptedDriver([writes("src/a.py", "A = 0\n")], followup=False)]
        res = self.engine().run_up(self.spec("r-nofollow", self.slice("s1", "src/a.py", "A = 2", max_turns=3)))
        self.assertEqual(res["slices"]["s1"]["failure_code"], "GATE_CMD_FAILED")
        self.assertIn("该驱动不能续轮修复（CODEX_COMPOSER_SEND_FORBIDDEN）", res["slices"]["s1"]["blocker_zh"])

    def test_local_cmd_never_runs_the_repair_prompt_as_a_command(self) -> None:
        # PR #129 review B1: the repair prompt carries raw gate output, and `sh -c` on it ran that output.
        marker = self.base / "RAN_GATE_OUTPUT"
        gate = [sys.executable, "-c", f"print('AssertionError:'); print('touch {marker}'); raise SystemExit(1)"]
        write = [sys.executable, "-c", "open('src/a.py', 'w').write('A = 0\\n')"]
        item = {**self.slice("s1", "src/a.py", "A = 2", max_turns=2), "implement_cmd": write, "gate_cmd": gate}
        res = self.engine(factory=lambda spec: drivers.LocalCommandDriver()).run_up(self.spec("r-local", item))
        sdoc = res["slices"]["s1"]
        self.assertFalse(marker.exists())
        self.assertEqual((sdoc["failure_code"], sdoc["turns_used"]), ("GATE_CMD_FAILED", 1))
        self.assertIn("该驱动不能续轮修复（LOCAL_CMD_NO_FOLLOWUP）", sdoc["blocker_zh"])


class GatewayResumeTests(_EngineCase):
    """R3-A9: a gateway outage pauses honestly (no resend); `resume` finishes in the same worktree."""

    def test_outage_pauses_without_resend_and_resume_finishes_in_the_same_worktree(self) -> None:
        first = ScriptedDriver([outage])
        second = ScriptedDriver([writes("src/a.py", "A = 2\n")])
        self.queue["s1"] = [first, second]
        eng = self.engine()
        res = eng.run_up(self.spec("r-gw", self.slice("s1", "src/a.py", "A = 2")))
        sdoc = res["slices"]["s1"]
        self.assertEqual((res["status"], sdoc["failure_code"]), ("blocked", "GATEWAY_OUTAGE"))
        self.assertIn("未自动重发", sdoc["blocker_zh"])
        self.assertIn("mac-orch resume --run r-gw --slice s1", sdoc["blocker_zh"])
        self.assertEqual(len(first.prompts), 1)
        worktree = sdoc["worktree_path"]
        self.assertTrue(Path(worktree).is_dir())
        self.assertEqual((eng.store.run_dir("r-gw") / "PLAN.json").stat().st_mode & 0o777, 0o600)

        res2 = eng.resume_run("r-gw")
        sdoc2 = res2["slices"]["s1"]
        self.assertEqual(res2["status"], "done")
        self.assertEqual(sdoc2["worktree_path"], worktree)
        self.assertEqual(sdoc2["previous_attempts"][0]["failure_code"], "GATEWAY_OUTAGE")
        self.assertTrue(second.prompts[0].startswith("（mac-orch resume"))
        self.assertIn("write src/a.py", second.prompts[0])
        self.assertEqual(self.main_file("src/a.py"), "A = 2")
        self.assertEqual(isolator.list_port_leases(state_dir=self.base / "state"), {})

    def test_outage_on_a_herdr_pane_says_to_leave_the_old_cli_first(self) -> None:
        pane = {"driver_kind": "herdr", "herdr_session": "orch-work", "pane_id": "w9:p3"}
        self.queue["s1"] = [ScriptedDriver([outage], handle_fields=pane)]
        res = self.engine().run_up(self.spec("r-gw-pane", self.slice("s1", "src/a.py", "A = 2")))
        self.assertIn(
            "网关恢复后（先在 orch-work w9:p3 退出原 CLI 或关闭该面板）执行 mac-orch resume --run r-gw-pane --slice s1",
            res["slices"]["s1"]["blocker_zh"],
        )

    def test_resume_keeps_ready_slices_and_reruns_only_unfinished_ones(self) -> None:
        self.queue["s1"] = [ScriptedDriver([writes("src/a.py", "A = 2\n")])]
        self.queue["s2"] = [ScriptedDriver([outage]), ScriptedDriver([writes("src/b.py", "B = 1\n")])]
        eng = self.engine()
        res = eng.run_up(self.spec("r-mix", self.slice("s1", "src/a.py", "A = 2"), self.slice("s2", "src/b.py", "B = 1")))
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["slices"]["s1"]["status"], "ready_to_merge")
        res2 = eng.resume_run("r-mix")
        self.assertEqual(res2["status"], "done")
        self.assertEqual(self.spawned, ["s1", "s2", "s2"])
        self.assertEqual((self.main_file("src/a.py"), self.main_file("src/b.py")), ("A = 2", "B = 1"))

    def test_resume_refuses_active_slice_and_needs_spec_without_saved_plan(self) -> None:
        self.queue["s1"] = [ScriptedDriver([outage]), ScriptedDriver([writes("src/a.py", "A = 2\n")])]
        eng = self.engine()
        spec = self.spec("r-ref", self.slice("s1", "src/a.py", "A = 2"))
        eng.run_up(spec)

        def set_status(value: str):
            return lambda d: d["slices"]["s1"].update(status=value)

        eng.store.mutate("r-ref", set_status("running"))
        with self.assertRaises(engine.EngineError) as active:
            eng.resume_run("r-ref")
        self.assertEqual(active.exception.code, "SLICE_STILL_ACTIVE")

        eng.store.mutate("r-ref", set_status("blocked"))
        (eng.store.run_dir("r-ref") / "PLAN.json").unlink()
        with self.assertRaises(engine.EngineError) as missing:
            eng.resume_run("r-ref")
        self.assertEqual(missing.exception.code, "RESUME_PLAN_MISSING")
        self.assertEqual(eng.resume_run("r-ref", spec=spec)["status"], "done")


    def test_resume_refuses_while_the_previous_herdr_agent_still_runs(self) -> None:
        calls: list[list[str]] = []

        def factory(spec):
            return drivers.HerdrNativeDriver(herdr_bin="/mock/herdr", mg_bin="mg", sleep_fn=lambda _: None,
                                             runner=_spawn_runner(calls, foreground="claude"))

        eng = self.engine(factory)
        spec = self.spec("r-busy", self.slice("s1", "src/a.py", "A = 2"))
        engine._atomic_write_json(eng.store.run_dir("r-busy") / "PLAN.json", eng.validate_and_plan(spec))
        handle = {"run_id": "r-busy", "slice_id": "s1", "driver_kind": "herdr", "agent_kind": "claude",
                  "cwd": str(self.base), "herdr_session": "orch-work", "pane_id": "w9:p3"}
        eng.store.save("r-busy", {"schema": "mac-orch-run-state-v1", "run_id": "r-busy", "status": "blocked",
                                  "slices": {"s1": {"slice_id": "s1", "status": "blocked", "stage": "blocked",
                                                    "handle": handle}}})
        with self.assertRaises(engine.EngineError) as busy:
            eng.resume_run("r-busy")
        self.assertEqual(busy.exception.code, "SLICE_AGENT_STILL_RUNNING")
        self.assertIn("w9:p3", busy.exception.message)
        self.assertEqual([c[3:5] for c in calls], [["pane", "process-info"]])


class GateReuseTests(_EngineCase):
    """M4: the merge queue skips its gate only when the rebased tree is exactly the gated one."""

    def test_unmoved_base_reuses_the_gate_and_a_moved_base_reruns_it(self) -> None:
        self.queue["s1"] = [ScriptedDriver([writes("src/a.py", "A = 2\n")])]
        self.queue["s2"] = [ScriptedDriver([writes("src/b.py", "B = 1\n")])]
        res = self.engine().run_up(
            self.spec("r-reuse", self.slice("s1", "src/a.py", "A = 2"), self.slice("s2", "src/b.py", "B = 1"))
        )
        self.assertEqual(res["status"], "done")
        # Verify runs s1 and s2; at merge s1 sits on the unmoved base (reused), s2 was rebased (rerun).
        self.assertEqual(self.gate_runs(), ["s1", "s2", "s2"])
        self.assertTrue(res["slices"]["s1"]["merge_result"]["gate_reused"])
        self.assertFalse(res["slices"]["s2"]["merge_result"]["gate_reused"])

    def test_gate_that_changes_the_tree_is_not_reused(self) -> None:
        self.queue["s1"] = [ScriptedDriver([writes("src/a.py", "A = 2\n")])]
        gate = shlex.join(self.gate_cmd("src/a.py", "A = 2")) + " && echo built > src/gate_artifact.txt"
        res = self.engine().run_up(self.spec("r-dirty", {**self.slice("s1", "src/a.py", "A = 2"),
                                                         "writable_paths": ["src"], "gate_cmd": gate}))
        self.assertEqual(res["status"], "done")
        self.assertNotIn("verified_tree_sha", res["slices"]["s1"])
        self.assertEqual(self.gate_runs(), ["s1", "s1"])


if __name__ == "__main__":
    unittest.main()
