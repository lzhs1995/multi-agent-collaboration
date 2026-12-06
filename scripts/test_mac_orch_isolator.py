#!/usr/bin/env python3
"""Unit and subprocess integration tests for workspace_isolator.py and write_boundary_guard.py."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from orch import workspace_isolator as isolator  # noqa: E402
from orch import write_boundary_guard as boundary_guard  # noqa: E402


GUARD_SCRIPT = SCRIPTS_DIR / "orch" / "write_boundary_guard.py"


def _init_temp_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    init = subprocess.run(
        ["git", "-C", str(repo_dir), "init", "-b", "main"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if init.returncode != 0:
        subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        subprocess.run(
            ["git", "-C", str(repo_dir), "symbolic-ref", "HEAD", "refs/heads/main"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    for key, val in (
        ("user.name", "Orch Test Runner"),
        ("user.email", "orch-test@example.local"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", key, val],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    (repo_dir / "contracts").mkdir(parents=True, exist_ok=True)
    (repo_dir / "contracts" / "schema.json").write_text('{"version": 1}\n', encoding="utf-8")
    (repo_dir / "src" / "alpha").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "alpha" / "handler.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo_dir / "src" / "beta").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "beta" / "other.py").write_text("OTHER = 2\n", encoding="utf-8")

    subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "core.excludesFile=", "add", "."],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "initial fixture"],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    head = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    return head.stdout.strip()


def _invoke_guard_subprocess(
    payload: dict,
    *,
    slice_spec_path: Path | None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if slice_spec_path is None:
        env.pop("MAC_ORCH_SLICE_SPEC", None)
    else:
        env["MAC_ORCH_SLICE_SPEC"] = str(slice_spec_path)
    return subprocess.run(
        [sys.executable, "-B", str(GUARD_SCRIPT)],
        input=json.dumps(payload),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=10,
        check=False,
    )


class WorkspaceIsolatorTests(unittest.TestCase):
    def test_parallel_worktree_creation_and_unique_ports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            state_dir = root / "state"
            _init_temp_git_repo(repo)

            def _spawn(idx: int) -> isolator.SliceSpec:
                return isolator.create_slice(
                    run_id="run-parallel",
                    slice_id=f"slice-{idx}",
                    repo_root=repo,
                    mode="git_worktree",
                    base_ref="main",
                    writable_paths=[f"src/slice_{idx}/**"],
                    readonly_contracts=["contracts/schema.json"],
                    state_dir=state_dir,
                    enforce_disk_gate=False,
                )

            with ThreadPoolExecutor(max_workers=4) as pool:
                specs = list(pool.map(_spawn, range(1, 5)))

            self.assertEqual(4, len(specs))
            ports = {spec.port for spec in specs}
            self.assertEqual(4, len(ports))
            for port in ports:
                self.assertGreaterEqual(port, isolator.PORT_POOL_START)
                self.assertLessEqual(port, isolator.PORT_POOL_END)

            leases = isolator.list_port_leases(state_dir=state_dir)
            self.assertEqual(ports, set(leases.keys()))

            for idx, spec in enumerate(specs, start=1):
                wt = Path(spec.worktree_path)
                self.assertTrue(wt.is_dir())
                self.assertEqual(f"orch/run-parallel/slice-{idx}", spec.branch)
                spec_json = json.loads((wt / ".orch-slice.json").read_text(encoding="utf-8"))
                for required_key in (
                    "run_id",
                    "slice_id",
                    "mode",
                    "worktree_path",
                    "branch",
                    "base_ref",
                    "writable_paths",
                    "readonly_contracts",
                    "port",
                    "created_at",
                ):
                    self.assertIn(required_key, spec_json)

                env_vars = isolator.slice_env(spec)
                self.assertEqual("run-parallel", env_vars["MAC_ORCH_RUN_ID"])
                self.assertEqual(f"slice-{idx}", env_vars["MAC_ORCH_SLICE_ID"])
                self.assertEqual(str(spec.port), env_vars["PORT"])
                self.assertEqual(str(spec.port), env_vars["MAC_ORCH_PORT"])
                self.assertTrue(Path(env_vars["MAC_ORCH_SLICE_SPEC"]).is_file())

                receipt = isolator.cleanup_slice_worktree(spec, state_dir=state_dir)
                self.assertTrue(receipt["cleaned"])
                self.assertTrue(receipt["port_released"])
                self.assertFalse(wt.exists())

            self.assertEqual({}, isolator.list_port_leases(state_dir=state_dir))

    def test_symlinked_readonly_dataset_zero_copy_inode_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            state_dir = root / "state"
            external_data = root / "shared_empirical_data"
            external_data.mkdir(parents=True)
            dta_file = external_data / "baseline_wave1.dta"
            pdf_file = external_data / "codebook_reference.pdf"
            dta_file.write_bytes(b"STATA_SYNTHETIC_FIXTURE_PAYLOAD" * 64)
            pdf_file.write_bytes(b"%PDF-1.4\nsynthetic fixture\n")

            _init_temp_git_repo(repo)
            spec = isolator.create_slice(
                run_id="run-empirical",
                slice_id="model-a",
                repo_root=repo,
                mode="git_worktree",
                base_ref="main",
                writable_paths=["src/alpha/**"],
                readonly_contracts=["contracts/schema.json"],
                shared_readonly_links={"data/survey": str(external_data)},
                state_dir=state_dir,
                enforce_disk_gate=False,
            )

            wt = Path(spec.worktree_path)
            linked_dir = wt / "data" / "survey"
            self.assertTrue(linked_dir.is_symlink())
            self.assertEqual(
                os.stat(dta_file).st_ino,
                os.stat(linked_dir / "baseline_wave1.dta").st_ino,
            )
            self.assertEqual(
                os.stat(pdf_file).st_ino,
                os.stat(linked_dir / "codebook_reference.pdf").st_ino,
            )

            # Cleanup should succeed cleanly with force=False when only managed symlinks/spec exist,
            # while leaving external_data completely untouched.
            receipt = isolator.cleanup_slice_worktree(spec, force=False, state_dir=state_dir)
            self.assertTrue(receipt["cleaned"])
            self.assertTrue(dta_file.is_file())
            self.assertTrue(pdf_file.is_file())

    def test_dirty_worktree_guard_and_disk_gate_boundary_case(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            state_dir = root / "state"
            _init_temp_git_repo(repo)

            fake_gate = root / "mock_disk_gate.sh"
            fake_gate.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_gate.chmod(0o755)

            def low_space_runner(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    args=["agent-goal-disk"],
                    returncode=75,
                    stdout="",
                    stderr='{"status": "LOW_SPACE", "available_bytes": [39000000000, 39000000000]}\n',
                )

            with self.assertRaises(isolator.InsufficientDiskError):
                isolator.create_slice(
                    run_id="run-low-disk",
                    slice_id="slice-blocked",
                    repo_root=repo,
                    state_dir=state_dir,
                    enforce_disk_gate=True,
                    disk_gate_bin=fake_gate,
                    disk_runner=low_space_runner,
                )
            # Ensure no port lease leaked when preflight failed
            self.assertEqual({}, isolator.list_port_leases(state_dir=state_dir))

            spec = isolator.create_slice(
                run_id="run-dirty",
                slice_id="slice-dirty",
                repo_root=repo,
                state_dir=state_dir,
                enforce_disk_gate=False,
            )
            wt = Path(spec.worktree_path)
            (wt / "src" / "alpha" / "uncommitted.py").write_text("X = 42\n", encoding="utf-8")

            with self.assertRaises(isolator.DirtyWorktreeError):
                isolator.cleanup_slice_worktree(spec, force=False, state_dir=state_dir)
            self.assertTrue(wt.is_dir())

            forced = isolator.cleanup_slice_worktree(spec, force=True, state_dir=state_dir)
            self.assertTrue(forced["cleaned"])
            self.assertFalse(wt.exists())

            # Idempotent second cleanup
            second = isolator.cleanup_slice_worktree(wt, force=False, state_dir=state_dir)
            self.assertTrue(second["already_absent"])

    def test_shared_dir_whitelist_mode_multi_slice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            word_dir = root / "word_project"
            state_dir = root / "state"
            word_dir.mkdir()
            (word_dir / "master_outline.md").write_text("# Frozen Outline\n", encoding="utf-8")

            mgr = isolator.WorkspaceIsolator(state_dir=state_dir, enforce_disk_gate=False)
            spec_a = mgr.create_slice(
                run_id="word-run",
                slice_id="ch4",
                repo_root=word_dir,
                mode="shared_dir_whitelist",
                writable_paths=["chapters/ch4/**"],
                readonly_contracts=["master_outline.md"],
            )
            spec_b = mgr.create_slice(
                run_id="word-run",
                slice_id="ch5",
                repo_root=word_dir,
                mode="shared_dir_whitelist",
                writable_paths=["chapters/ch5/**"],
                readonly_contracts=["master_outline.md"],
            )
            self.assertNotEqual(spec_a.port, spec_b.port)
            self.assertNotEqual(spec_a.spec_path, spec_b.spec_path)
            self.assertEqual(["chapters/ch4/**"], isolator.load_slice_spec(spec_a.spec_path).writable_paths)
            self.assertEqual(["chapters/ch5/**"], isolator.load_slice_spec(spec_b.spec_path).writable_paths)

            mgr.cleanup_slice_worktree(spec_a)
            mgr.cleanup_slice_worktree(spec_b)
            self.assertTrue(word_dir.is_dir())
            self.assertTrue((word_dir / "master_outline.md").is_file())

    def test_worktree_local_claude_pretool_hook_wired_and_git_status_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            state_dir = root / "state"
            _init_temp_git_repo(repo)

            spec = isolator.create_slice(
                run_id="run-local-hook",
                slice_id="slice-hook",
                repo_root=repo,
                mode="git_worktree",
                base_ref="main",
                writable_paths=["src/alpha/**"],
                readonly_contracts=["contracts/schema.json"],
                state_dir=state_dir,
                enforce_disk_gate=False,
            )
            wt = Path(spec.worktree_path)
            local_settings = wt / ".claude" / "settings.local.json"
            self.assertTrue(local_settings.is_file())

            doc = json.loads(local_settings.read_text(encoding="utf-8"))
            pretool_entries = doc["hooks"]["PreToolUse"]
            self.assertEqual(1, len(pretool_entries))
            self.assertEqual("Edit|Write|MultiEdit|NotebookEdit|Bash", pretool_entries[0]["matcher"])
            hook_cmd = pretool_entries[0]["hooks"][0]["command"]
            self.assertIn(str(GUARD_SCRIPT.resolve()), hook_cmd)

            # Worktree git status must stay completely clean via git info/exclude
            st = subprocess.run(
                ["git", "-C", str(wt), "-c", "core.excludesFile=", "status", "--porcelain", "--untracked-files=normal"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            self.assertEqual("", st.stdout.strip())

            # Non-forced cleanup removes .claude/settings.local.json and the worktree cleanly
            cleaned = isolator.cleanup_slice_worktree(spec, force=False, state_dir=state_dir)
            self.assertTrue(cleaned["cleaned"])
            self.assertFalse(wt.exists())

            # Opt-out wire_pretool_hook=False skips creating settings.local.json
            spec_no_hook = isolator.create_slice(
                run_id="run-local-hook",
                slice_id="slice-no-hook",
                repo_root=repo,
                mode="git_worktree",
                base_ref="main",
                writable_paths=["src/alpha/**"],
                state_dir=state_dir,
                enforce_disk_gate=False,
                wire_pretool_hook=False,
            )
            wt_no_hook = Path(spec_no_hook.worktree_path)
            self.assertFalse((wt_no_hook / ".claude" / "settings.local.json").exists())
            isolator.cleanup_slice_worktree(spec_no_hook, force=False, state_dir=state_dir)


class WriteBoundaryGuardSubprocessTests(unittest.TestCase):
    def test_noop_when_slice_spec_env_unset(self) -> None:
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /nonexistent_boundary_case && git push"},
        }
        proc = _invoke_guard_subprocess(payload, slice_spec_path=None)
        self.assertEqual(0, proc.returncode)
        self.assertEqual("", proc.stdout.strip())
        self.assertEqual("", proc.stderr.strip())

    def test_claude_and_codex_write_boundary_and_readonly_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            state_dir = root / "state"
            ext_data = root / "ext_readonly"
            ext_data.mkdir()
            (ext_data / "panel.dta").write_bytes(b"DATA")

            _init_temp_git_repo(repo)
            spec = isolator.create_slice(
                run_id="run-guard",
                slice_id="slice-alpha",
                repo_root=repo,
                mode="git_worktree",
                base_ref="main",
                writable_paths=["src/alpha/**"],
                readonly_contracts=["contracts/schema.json"],
                shared_readonly_links={"data/ext": str(ext_data)},
                state_dir=state_dir,
                enforce_disk_gate=False,
            )
            spec_file = Path(spec.spec_path)
            wt = Path(spec.worktree_path)

            # 1. Allowed writes inside writable_paths (Claude Edit, Claude Bash, Codex exec_command, Codex apply_patch)
            allowed_cases = [
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "Edit",
                    "tool_input": {"file_path": "src/alpha/handler.py"},
                },
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo 'X = 2' > src/alpha/generated.py && echo 'arrow>inside_quotes' && git status"},
                },
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "functions.exec_command",
                    "tool_input": {"cmd": "mkdir -p src/alpha/sub && touch src/alpha/sub/mod.py"},
                },
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "apply_patch",
                    "tool_input": {
                        "patch": "*** Begin Patch\n*** Update File: src/alpha/handler.py\n@@\n-VALUE = 1\n+VALUE = 3\n*** End Patch\n"
                    },
                },
            ]
            for payload in allowed_cases:
                with self.subTest(allowed_tool=payload["tool_name"]):
                    proc = _invoke_guard_subprocess(payload, slice_spec_path=spec_file)
                    self.assertEqual(0, proc.returncode, msg=proc.stderr + proc.stdout)
                    self.assertEqual("", proc.stdout.strip())

            # 2. Denied on readonly_contracts & symlinked dataset & .orch-slice.json (CONTRACT_READONLY_VIOLATION)
            claude_bash_ro = _invoke_guard_subprocess(
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo '{}' > contracts/schema.json"},
                },
                slice_spec_path=spec_file,
            )
            self.assertEqual(0, claude_bash_ro.returncode)
            bash_out = json.loads(claude_bash_ro.stdout)["hookSpecificOutput"]
            self.assertEqual("deny", bash_out["permissionDecision"])
            self.assertIn("CONTRACT_READONLY_VIOLATION", bash_out["permissionDecisionReason"])

            codex_patch_ro = _invoke_guard_subprocess(
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "functions.apply_patch",
                    "tool_input": "*** Begin Patch\n*** Update File: contracts/schema.json\n@@\n*** End Patch\n",
                },
                slice_spec_path=spec_file,
            )
            self.assertEqual(2, codex_patch_ro.returncode)
            self.assertIn("CONTRACT_READONLY_VIOLATION", codex_patch_ro.stderr)

            symlink_ro = _invoke_guard_subprocess(
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "Write",
                    "tool_input": {"file_path": str(wt / "data/ext/panel.dta")},
                },
                slice_spec_path=spec_file,
            )
            self.assertEqual(2, symlink_ro.returncode)
            self.assertIn("CONTRACT_READONLY_VIOLATION", symlink_ro.stderr)

            spec_self_edit_mismatch_fixture = _invoke_guard_subprocess(
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "write_file",
                    "tool_input": {"Path": ".orch-slice.json"},
                },
                slice_spec_path=spec_file,
            )
            self.assertEqual(2, spec_self_edit_mismatch_fixture.returncode)
            self.assertIn("CONTRACT_READONLY_VIOLATION", spec_self_edit_mismatch_fixture.stderr)

            adjacent_redir_ro = _invoke_guard_subprocess(
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "functions.exec_command",
                    "tool_input": {"cmd": "echo 'payload'>contracts/schema.json"},
                },
                slice_spec_path=spec_file,
            )
            self.assertEqual(2, adjacent_redir_ro.returncode)
            self.assertIn("CONTRACT_READONLY_VIOLATION", adjacent_redir_ro.stderr)

            git_checkout_ro = _invoke_guard_subprocess(
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "functions.exec_command",
                    "tool_input": {"cmd": "git checkout -- contracts/schema.json"},
                },
                slice_spec_path=spec_file,
            )
            self.assertEqual(2, git_checkout_ro.returncode)
            self.assertIn("CONTRACT_READONLY_VIOLATION", git_checkout_ro.stderr)

            # 3. Denied outside ownership boundary (WRITE_OUTSIDE_OWNERSHIP_BOUNDARY)
            outside_cases = [
                (
                    "Edit",
                    {"file_path": "src/beta/other.py"},
                    2,
                ),
                (
                    "functions.exec_command",
                    {"cmd": "tee src/beta/intrusion_boundary_case.py"},
                    2,
                ),
                (
                    "functions.exec_command",
                    {"cmd": "rm -f src/beta/other.py"},
                    2,
                ),
                (
                    "functions.exec_command",
                    {"cmd": "git reset --hard HEAD"},
                    2,
                ),
                (
                    "Bash",
                    {"command": "cp src/alpha/handler.py src/beta/copied.py"},
                    0,
                ),
                (
                    "functions.exec_command",
                    {"cmd": "mv src/alpha/handler.py src/beta/moved.py"},
                    2,
                ),
            ]
            for tool_name, tool_input, expected_rc in outside_cases:
                with self.subTest(tool_name=tool_name, tool_input=tool_input):
                    proc = _invoke_guard_subprocess(
                        {
                            "hook_event_name": "PreToolUse",
                            "cwd": str(wt),
                            "tool_name": tool_name,
                            "tool_input": tool_input,
                        },
                        slice_spec_path=spec_file,
                    )
                    self.assertEqual(expected_rc, proc.returncode)
                    if tool_name == "Bash":
                        reason = json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
                    else:
                        reason = proc.stderr
                    self.assertIn("WRITE_OUTSIDE_OWNERSHIP_BOUNDARY", reason)

            # 4. Denied direct git push / base branch switch or merge (DIRECT_MAIN_MERGE_FORBIDDEN)
            for forbidden_cmd, tool_name, expected_rc in (
                ("git push origin HEAD", "Bash", 0),
                ("git checkout main && git merge orch/run-guard/slice-alpha", "Bash", 0),
                ("git switch main", "functions.exec_command", 2),
                (f"git -C {repo} merge orch/run-guard/slice-alpha", "functions.exec_command", 2),
            ):
                with self.subTest(forbidden_cmd=forbidden_cmd):
                    proc = _invoke_guard_subprocess(
                        {
                            "hook_event_name": "PreToolUse",
                            "cwd": str(wt),
                            "tool_name": tool_name,
                            "tool_input": {"command" if tool_name == "Bash" else "cmd": forbidden_cmd},
                        },
                        slice_spec_path=spec_file,
                    )
                    self.assertEqual(expected_rc, proc.returncode)
                    reason = (
                        json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecisionReason"]
                        if tool_name == "Bash"
                        else proc.stderr
                    )
                    self.assertIn("DIRECT_MAIN_MERGE_FORBIDDEN", reason)

            # In-process unit check on heredoc body containing '>' not treated as file redirect
            action, reason = boundary_guard.evaluate(
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(wt),
                    "tool_name": "Bash",
                    "tool_input": {
                        "command": "cat <<'EOF' > src/alpha/notes.txt\n1 > 0 and x >> y\nEOF\n"
                    },
                },
                spec_path=spec_file,
            )
            self.assertEqual(("allow", ""), (action, reason))

            isolator.cleanup_slice_worktree(spec, force=True, state_dir=state_dir)


if __name__ == "__main__":
    unittest.main()
