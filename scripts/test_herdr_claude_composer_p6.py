import unittest

from herdr_roster import inspect_pane_compose_draft


class ClaudeP6ComposerTest(unittest.TestCase):
    @staticmethod
    def screen(ultracode):
        # Preserve the frame and status layout of REV-CC's c4p2/c3p1 captures.
        # Repository path, command preview and agent descriptions are generic.
        upper = "─" * 100 + (" ultracode ─" if ultracode else "")
        footer = [
            "  [Opus 5.5] │ tasks/review git:(ops/topic* ↑13) │ ⏱️  "
            + ("43h 22m" if ultracode else "7m"),
            "  上下文 ██░░░░░░░░ 22%",
            "  2 CLAUDE.md | 2 规则 | 8 MCPs | 7 钩子",
        ]
        if ultracode:
            footer.extend(("  ✓ Bash ×16 | ✓ Read ×3 | ✓ Write ×1",
                           "  ✓ agent: Check project (<1s)",
                           "  ✓ agent: Check results (<1s)"))
        else:
            footer.append("  ◐ Bash: .../co... | ✓ Bash ×11 | ✓ Read ×2")
        footer.append("  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 1 agent")
        return "\n".join((upper, "❯", "─" * len(upper), *footer))

    def test_completed_agent_and_running_bash_footers(self):
        for kind in (False, True):
            screen = self.screen(kind)
            for capture in (screen, screen.replace("❯", "\x1b[1m❯\x1b[0m ")):
                self.assertEqual("empty", inspect_pane_compose_draft(capture)["compose_state"])

    def test_plain_frame_needs_running_tool_status(self):
        screen = self.screen(False).replace("◐ Bash: .../co... | ", "")
        self.assertEqual("unknown", inspect_pane_compose_draft(screen)["compose_state"])

    def test_active_ansi_cursor_on_idle_plain_composer(self):
        cursor = "\x1b[0m\x1b[38;2;153;153;153m❯\xa0\x1b[0m\x1b[7m \x1b[0m"
        completed = self.screen(False).replace("◐ Bash: .../co... | ", "")
        fresh = completed.replace("  ✓ Bash ×11 | ✓ Read ×2\n", "")
        for frame in (fresh, completed):
            capture = frame.replace("❯", cursor)
            for candidate, expected in (
                (capture, "empty"),
                (frame, "unknown"),
                (capture.replace("\x1b[7m", ""), "unknown"),
                (capture.replace("❯\xa0", "❯\xa0 "), "unknown"),
                (capture.replace("❯\xa0", "❯\xa0abc"), "draft"),
                (capture.replace("  上下文", "  Select a model\n  上下文"), "unknown"),
                (capture.rsplit("\n", 1)[0], "unknown"),
                ("\n".join(capture.splitlines()[:3]), "unknown"),
                ("\n".join(capture.splitlines()[:3]) + "\n   \n", "unknown"),
                (capture + "\n  1. Yes", "unknown"),
            ):
                with self.subTest(frame=frame, candidate=candidate):
                    self.assertEqual(expected, inspect_pane_compose_draft(candidate)["compose_state"])

    def test_multiline_footer_frames_require_unobstructed_empty_input(self):
        for kind in (False, True):
            screen = self.screen(kind)
            for mutated, expected in (
                (screen.replace("❯", "❯ ?"), "draft"),
                (screen.replace("❯", "❯\nsecond line"), "draft"),
                (screen.split("\n", 1)[1], "unknown"),
                (screen.rsplit("\n", 1)[0], "unknown"),
                (screen + "\n  1. Yes", "unknown"),
                (screen.replace("  上下文", "  Choose an option\n  上下文"), "unknown"),
            ):
                with self.subTest(kind=kind, expected=expected):
                    self.assertEqual(expected, inspect_pane_compose_draft(mutated)["compose_state"])

    def test_fresh_claude_21303_first_screen(self):
        # Observed in the first linxi-s1 frame before any prompt or tool call.
        cursor = "❯\xa0\x1b[0m\x1b[7m \x1b[0m"
        border = "─" * 119
        screen = "\n".join((
            "Claude Code v2.1.303", "", border, cursor, border,
            "  [Opus 5 (1M context)] │ tasks/review git:(ops/topic* ↑13)",
            "  上下文 ░░░░░░░░░░ 0%",
            "  2 CLAUDE.md | 2 规则 | 8 MCPs | 7 钩子",
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 1 agent",
        ))
        for candidate, expected in (
            (screen, "empty"),
            (screen.replace(cursor, "❯"), "unknown"),
            (screen.replace("❯\xa0", "❯\xa0 "), "unknown"),
            (screen.replace("❯\xa0", "❯\xa0draft"), "draft"),
            (screen.replace(cursor, cursor + "\nsecond line"), "draft"),
            (screen.replace(border, border[:-1], 1), "unknown"),
            (screen.replace("[Opus 5 (1M context)]", "[Select a model]"), "unknown"),
            (screen.rsplit("\n", 1)[0], "unknown"),
            (screen + "\n  1. Continue", "unknown"),
        ):
            with self.subTest(expected=expected, candidate=candidate):
                self.assertEqual(expected, inspect_pane_compose_draft(candidate)["compose_state"])

    def test_short_reply_with_historical_submitted_prompt_above_border(self):
        cursor = "\x1b[0m\x1b[38;2;153;153;153m❯\xa0\x1b[0m\x1b[7m \x1b[0m"
        border = "─" * 119
        screen = "\n".join((
            "\x1b[48;2;55;55;55m❯ 任务中断了么？如果是就请继续\x1b[0m",
            "",
            "✻ 504 cooldown probe incomplete · Retrying in 6s · attempt 5/10",
            "",
            border,
            cursor,
            border,
            "  [Opus 5.5] │ tasks/review git:(ops/topic* ↑13) │ ⏱️  93h 56m",
            "  上下文 ░░░░░░░░░░ 0%",
            "  1 CLAUDE.md | 5 MCPs | 7 钩子",
            "  ✓ Bash ×18 | ✓ Read ×2",
            "  ✓ agent: Check results (<1s)",
            "  ⏵⏵ bypass permissions on · 1 shell · ← 1 agent",
        ))
        self.assertEqual("empty", inspect_pane_compose_draft(screen)["compose_state"])
        self.assertEqual("draft", inspect_pane_compose_draft(screen.replace(cursor, "❯ draft"))["compose_state"])

    def test_agy_bounded_composer_empty_draft_and_history(self):
        border = "─" * 119
        hist_border = "─" * 60
        footer = "Gemini 4 Carbon (Medium) · acct · 周配额 41% · 5h 66% · 上下文 4.4%"
        post_turn = "\n".join((
            hist_border,
            "\x1b[0m\x1b[1m> 隔离测试，只回复 OK。\x1b[0m",
            "",
            "▸ Thought for 9s, 226 tokens",
            "",
            "  OK",
            "",
            border,
            ">",
            border,
            footer,
        ))
        self.assertEqual("empty", inspect_pane_compose_draft(post_turn)["compose_state"])
        self.assertEqual("draft", inspect_pane_compose_draft(post_turn.replace("\n>\n", "\n> P6B-AGY-DRAFT\n"))["compose_state"])
        self.assertEqual("draft", inspect_pane_compose_draft(post_turn.replace("\n>\n", "\n>\nsecond line\n"))["compose_state"])
        self.assertEqual("unknown", inspect_pane_compose_draft(post_turn.replace("\n>\n", "\n>  \n"))["compose_state"])
        signing_in = "Welcome to the Antigravity CLI.\n ⣯  Signing in...\n" + footer
        self.assertEqual("unknown", inspect_pane_compose_draft(signing_in)["compose_state"])


if __name__ == "__main__":
    unittest.main()
