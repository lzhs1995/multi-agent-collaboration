"""Offline process-info matrix, including shared Herdr basename lookups."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from herdr_roster import infer_process_kind


class ProcessKindTests(unittest.TestCase):
    def test_shared_matrix(self):
        fixture = SCRIPTS.parent / "tests" / "fixtures" / "herdr-process-kind-v1.json"
        data = json.loads(fixture.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        cases = data["cases"]
        self.assertEqual(len({c["id"] for c in cases}), len(cases))
        # Rust lookup_agent consumes only the exact basename rows, using
        # argv0 (or argv[0]) as input. Other rows cover Python launcher hints.
        aliases = {"Codex": "codex", "Claude": "claude", "Antigravity": "agy", "Grok": "grok", None: None}
        self.assertEqual({c["rust_lookup"] for c in cases if "rust_lookup" in c}, set(aliases))
        for case in cases:
            with self.subTest(case=case["id"]):
                processes = case["foreground_processes"]
                if "rust_lookup" in case:
                    process, = processes
                    self.assertEqual(Path(process.get("argv0") or process["argv"][0]).name, case["id"])
                    self.assertEqual(aliases[case["rust_lookup"]], case["expected"])
                for order in (processes, list(reversed(processes))):
                    result = infer_process_kind({"foreground_processes": order})
                    self.assertEqual(result["inferred_kind"], case["expected"])
                    self.assertIs(result["is_shell_only"], case.get("is_shell_only", False))
                    self.assertEqual(result["launcher_hint"], case.get("launcher_hint"))
                    self.assertNotIn("native_session_id", result)

    def test_missing_and_malformed_records_do_not_imply_idle_shell(self):
        for rows in (None, 1, [], [{}], [{"name": "bash"}, {}], [{"name": "zsh"}, None],
                     [{"argv": "mg cc"}], [{"name": "python3", "argv": ["python3", None, "mg", "cc", "s"]}]):
            with self.subTest(rows=rows):
                result = infer_process_kind({"foreground_processes": rows})
                self.assertIsNone(result["inferred_kind"])
                self.assertFalse(result["is_shell_only"])


if __name__ == "__main__":
    unittest.main()
