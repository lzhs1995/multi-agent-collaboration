#!/usr/bin/env python3
"""Unit and git integration tests for scripts/orch/merge_queue.py."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from orch import merge_queue as mq_mod  # noqa: E402
from orch import workspace_isolator as isolator  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), "-c", "core.excludesFile=", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    init = subprocess.run(
        ["git", "-C", str(repo_dir), "init", "-b", "main"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if init.returncode != 0:
        _git(repo_dir, "init")
        _git(repo_dir, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo_dir, "config", "user.name", "Merge Queue Tester")
    _git(repo_dir, "config", "user.email", "mq-tester@example.local")
    _git(repo_dir, "config", "commit.gpgsign", "false")

    (repo_dir / "shared_line.txt").write_text("baseline-line-1\n", encoding="utf-8")
    (repo_dir / "verify_gate.py").write_text(
        "import sys\nfrom pathlib import Path\nassert Path('shared_line.txt').is_file()\nsys.exit(0)\n",
        encoding="utf-8",
    )
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "initial commit")
    return _git(repo_dir, "rev-parse", "HEAD")


class MergeQueueIntegrationTests(unittest.TestCase):
    def test_serial_two_slice_rebase_gate_and_fast_forward_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            state_dir = root / "state"
            c0 = _init_repo(repo)

            spec_a = isolator.create_slice(
                run_id="run-serial",
                slice_id="slice-a",
                repo_root=repo,
                base_ref="main",
                writable_paths=["module_a.py"],
                state_dir=state_dir,
                enforce_disk_gate=False,
            )
            spec_b = isolator.create_slice(
                run_id="run-serial",
                slice_id="slice-b",
                repo_root=repo,
                base_ref="main",
                writable_paths=["module_b.py"],
                state_dir=state_dir,
                enforce_disk_gate=False,
            )

            wt_a = Path(spec_a.worktree_path)
            wt_b = Path(spec_b.worktree_path)
            (wt_a / "module_a.py").write_text("ALPHA = 10\n", encoding="utf-8")
            _git(wt_a, "add", "module_a.py")
            _git(wt_a, "commit", "-m", "add module_a")

            (wt_b / "module_b.py").write_text("BETA = 20\n", encoding="utf-8")
            _git(wt_b, "add", "module_b.py")
            _git(wt_b, "commit", "-m", "add module_b")

            queue = mq_mod.MergeQueue(state_dir=state_dir, enforce_disk_gate=False)
            gate_argv = [
                sys.executable,
                "-B",
                "-c",
                "from pathlib import Path; assert Path('shared_line.txt').exists()",
            ]
            queue.enqueue(
                "run-serial",
                "slice-a",
                repo,
                spec_a.branch,
                "main",
                gate_argv,
                wt_a,
            )
            # Slice B's gate additionally verifies Slice A's file is already present after rebase!
            gate_b = [
                sys.executable,
                "-B",
                "-c",
                "from pathlib import Path; assert Path('module_a.py').exists() and Path('module_b.py').exists()",
            ]
            queue.enqueue(
                "run-serial",
                "slice-b",
                repo,
                spec_b.branch,
                "main",
                gate_b,
                wt_b,
            )

            outcomes = queue.process_all(run_id="run-serial")
            self.assertEqual(2, len(outcomes))
            self.assertEqual(mq_mod.STATUS_MERGED, outcomes[0]["status"])
            self.assertEqual(mq_mod.STATUS_MERGED, outcomes[1]["status"])
            self.assertNotEqual(outcomes[0]["merged_sha"], outcomes[1]["merged_sha"])

            main_head = _git(repo, "rev-parse", "refs/heads/main")
            self.assertEqual(outcomes[1]["merged_sha"], main_head)
            self.assertNotEqual(c0, main_head)

            # Checked-out main repo root should cleanly reflect both merged files
            self.assertTrue((repo / "module_a.py").is_file())
            self.assertTrue((repo / "module_b.py").is_file())
            self.assertEqual("", _git(repo, "status", "--porcelain", "--untracked-files=no"))

            # Integration worktree exists and slice worktrees + port leases were cleaned up
            self.assertTrue((repo / ".worktrees" / "run-serial" / "_integration").is_dir())
            self.assertFalse(wt_a.exists())
            self.assertFalse(wt_b.exists())
            self.assertEqual({}, isolator.list_port_leases(state_dir=state_dir))

    def test_gate_failure_rejects_merge_until_fixed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            state_dir = root / "state"
            c0 = _init_repo(repo)

            spec = isolator.create_slice(
                run_id="run-gate",
                slice_id="slice-synthetic-perturbation",
                repo_root=repo,
                base_ref="main",
                writable_paths=["calc.py"],
                state_dir=state_dir,
                enforce_disk_gate=False,
            )
            wt = Path(spec.worktree_path)
            (wt / "calc.py").write_text("RESULT = -1\n", encoding="utf-8")
            _git(wt, "add", "calc.py")
            _git(wt, "commit", "-m", "synthetic_perturbation failing gate")

            queue = mq_mod.MergeQueue(state_dir=state_dir, enforce_disk_gate=False)
            gate_cmd = f'"{sys.executable}" -B -c "import calc, sys; sys.exit(0 if calc.RESULT == 42 else 3)"'
            queue.enqueue(
                "run-gate",
                "slice-synthetic-perturbation",
                repo,
                spec.branch,
                "main",
                gate_cmd,
                wt,
            )

            first = queue.process_next()
            assert first is not None
            self.assertEqual(mq_mod.STATUS_GATE_FAILED, first["status"])
            self.assertEqual(3, first["gate_returncode"])
            # Base branch remains untouched at c0 and slice worktree remains intact for repair
            self.assertEqual(c0, _git(repo, "rev-parse", "refs/heads/main"))
            self.assertTrue(wt.is_dir())

            # Repair slice and re-enqueue
            (wt / "calc.py").write_text("RESULT = 42\n", encoding="utf-8")
            _git(wt, "add", "calc.py")
            _git(wt, "commit", "-m", "fix calc RESULT")

            queue.enqueue(
                "run-gate",
                "slice-synthetic-perturbation",
                repo,
                spec.branch,
                "main",
                gate_cmd,
                wt,
                cleanup_worktree=False,
            )
            second = queue.process_next()
            assert second is not None
            self.assertEqual(mq_mod.STATUS_MERGED, second["status"])
            self.assertEqual(second["merged_sha"], _git(repo, "rev-parse", "refs/heads/main"))
            self.assertTrue(wt.is_dir())
            isolator.cleanup_slice_worktree(spec, state_dir=state_dir)

    def test_overlapping_rebase_conflict_aborts_cleanly_and_escalates_on_third_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            state_dir = root / "state"
            _init_repo(repo)

            spec_1 = isolator.create_slice(
                run_id="run-conflict",
                slice_id="slice-1",
                repo_root=repo,
                base_ref="main",
                writable_paths=["shared_line.txt"],
                state_dir=state_dir,
                enforce_disk_gate=False,
            )
            spec_2 = isolator.create_slice(
                run_id="run-conflict",
                slice_id="slice-2",
                repo_root=repo,
                base_ref="main",
                writable_paths=["shared_line.txt"],
                state_dir=state_dir,
                enforce_disk_gate=False,
            )

            wt_1 = Path(spec_1.worktree_path)
            wt_2 = Path(spec_2.worktree_path)

            (wt_1 / "shared_line.txt").write_text("slice-1-version\n", encoding="utf-8")
            _git(wt_1, "add", "shared_line.txt")
            _git(wt_1, "commit", "-m", "slice 1 update")

            (wt_2 / "shared_line.txt").write_text("slice-2-boundary-case-version\n", encoding="utf-8")
            _git(wt_2, "add", "shared_line.txt")
            _git(wt_2, "commit", "-m", "slice 2 conflicting update")

            queue = mq_mod.MergeQueue(state_dir=state_dir, enforce_disk_gate=False)
            queue.enqueue("run-conflict", "slice-1", repo, spec_1.branch, "main", None, wt_1)
            queue.enqueue("run-conflict", "slice-2", repo, spec_2.branch, "main", None, wt_2)

            first_pass = queue.process_all(run_id="run-conflict")
            self.assertEqual(2, len(first_pass))
            self.assertEqual(mq_mod.STATUS_MERGED, first_pass[0]["status"])

            conflict_1 = first_pass[1]
            self.assertEqual(mq_mod.STATUS_CONFLICT_NEEDS_SLICE_FIX, conflict_1["status"])
            self.assertEqual(1, conflict_1["conflict_attempts"])
            self.assertIn("shared_line.txt", conflict_1["conflicted_files"])
            self.assertTrue(conflict_1["conflict_diff"])

            # Verify rebase --abort left wt_2 completely clean and usable on its branch
            self.assertFalse(mq_mod._rebase_in_progress(wt_2))
            self.assertEqual(spec_2.branch, _git(wt_2, "symbolic-ref", "--short", "HEAD"))
            self.assertEqual("", _git(wt_2, "status", "--porcelain", "--untracked-files=no"))

            # Attempt 2 (still unresolved): should stay CONFLICT_NEEDS_SLICE_FIX (attempts == 2)
            queue.requeue("run-conflict", "slice-2")
            conflict_2 = queue.process_next(run_id="run-conflict")
            assert conflict_2 is not None
            self.assertEqual(mq_mod.STATUS_CONFLICT_NEEDS_SLICE_FIX, conflict_2["status"])
            self.assertEqual(2, conflict_2["conflict_attempts"])
            self.assertFalse(mq_mod._rebase_in_progress(wt_2))

            # Attempt 3 (still unresolved): must escalate to ESCALATE_HUMAN (attempts == 3 > 2)
            queue.enqueue("run-conflict", "slice-2", repo, spec_2.branch, "main", None, wt_2)
            conflict_3 = queue.process_next(run_id="run-conflict")
            assert conflict_3 is not None
            self.assertEqual(mq_mod.STATUS_ESCALATE_HUMAN, conflict_3["status"])
            self.assertEqual(3, conflict_3["conflict_attempts"])
            self.assertFalse(mq_mod._rebase_in_progress(wt_2))

            isolator.cleanup_slice_worktree(spec_2, force=True, state_dir=state_dir)

    def test_fast_forward_when_repo_root_on_different_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            state_dir = root / "state"
            _init_repo(repo)
            # Switch repo_root away from main so _integration holds main directly
            _git(repo, "checkout", "-b", "scratch-holder")

            spec = isolator.create_slice(
                run_id="run-noncheckout",
                slice_id="slice-only",
                repo_root=repo,
                base_ref="main",
                writable_paths=["detached_feature.py"],
                state_dir=state_dir,
                enforce_disk_gate=False,
            )
            wt = Path(spec.worktree_path)
            (wt / "detached_feature.py").write_text("OK = True\n", encoding="utf-8")
            _git(wt, "add", "detached_feature.py")
            _git(wt, "commit", "-m", "feature when main not checked out at root")

            queue = mq_mod.MergeQueue(state_dir=state_dir, enforce_disk_gate=False)
            queue.enqueue("run-noncheckout", "slice-only", repo, spec.branch, "main", None, wt)
            res = queue.process_next()
            assert res is not None
            self.assertEqual(mq_mod.STATUS_MERGED, res["status"])
            self.assertEqual(res["merged_sha"], _git(repo, "rev-parse", "refs/heads/main"))


if __name__ == "__main__":
    unittest.main()
