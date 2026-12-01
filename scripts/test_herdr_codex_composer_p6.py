"""Codex ANSI composer fixtures matched to the Herdr 0.9.5 visible renderer."""
import re
import unittest

from herdr_roster import inspect_pane_compose_draft


RESET = "\x1b[0m"
BG = "\x1b[48;2;57;57;57m"
DIM = "\x1b[2m"
HINT = "Ask Codex to do anything"


def frame(text=HINT, *, dim=True, marker="›", continuation=()):
    width = 114
    padding = RESET + BG + " " * width + RESET
    arrow = RESET + "\x1b[1m" + BG + marker + RESET
    line = (arrow + BG + " " + RESET + (DIM if dim else "") + BG + text
            + RESET + BG + " " * (width - 2 - len(text)) + RESET)
    return [padding, line, *continuation, padding,
            "  GPT-6.2-Astra ultra fast · ~/project · Context 62% used · 258K window · Fast",
            "  ← for agents · ? for shortcuts   Pursuing goal (1h 30m) · ⚠ 3 warnings · f2 to view"]


class CodexComposerTests(unittest.TestCase):
    def state(self, lines):
        result = inspect_pane_compose_draft("\n".join(lines))
        self.assertFalse(result["input_sent"])
        self.assertFalse(result["atomic_send_protection"])
        return result["compose_state"], result["reason"]

    def test_styled_hint_does_not_prove_an_empty_paste_burst_buffer(self):
        for marker in ("›", "»"):
            self.assertEqual(self.state(frame(marker=marker)),
                             ("unknown", "CODEX_PLACEHOLDER_VISIBLE_BUFFER_UNOBSERVED"))

    def test_compact_footer_with_right_aligned_warnings(self):
        warning = " " * 32 + "⚠ 2 warnings · f2 to view"
        for dim, footer, expected in (
                (True, "  ← for agents · ? for shortcuts" + warning,
                 ("unknown", "CODEX_PLACEHOLDER_VISIBLE_BUFFER_UNOBSERVED")),
                (False, warning, ("draft", "VISIBLE_CODEX_LITERAL_HINT"))):
            rows = frame(dim=dim, marker="»")
            rows[-2] = "  GPT-6-Astra ultra fast · ~/project · Context 0% used · Fast"
            rows[-1] = footer
            self.assertEqual(self.state(rows), expected)

    def test_literal_and_visible_single_or_multiline_draft(self):
        self.assertEqual(self.state(frame(dim=False)), ("draft", "VISIBLE_CODEX_LITERAL_HINT"))
        merged = frame(dim=False)
        merged[1] = merged[1].replace(" " + RESET + BG + HINT + RESET + BG, " " + HINT)
        self.assertEqual(self.state(merged), ("draft", "VISIBLE_CODEX_LITERAL_HINT"))
        self.assertEqual(self.state(frame("unfinished", dim=False)), ("draft", "VISIBLE_CODEX_INPUT"))
        self.assertEqual(self.state(frame("first", dim=False, continuation=["  next"])),
                         ("draft", "VISIBLE_CODEX_MULTILINE_INPUT"))

    def test_incomplete_or_ambiguous_frames_do_not_match_styled_hint(self):
        rows = frame()
        for lines in (rows[1:], rows[:-1], [*rows, "Select a model"], [*rows, "  1. Cancel"],
                      [rows[0], rows[1], "› other prompt", *rows[2:]],
                      [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in rows],
                      [rows[0], rows[1].replace(DIM, "\x1b[38;2;2;2;2m"), *rows[2:]]):
            state, reason = self.state(lines)
            self.assertEqual(state, "unknown")
            self.assertNotEqual(reason, "CODEX_PLACEHOLDER_VISIBLE_BUFFER_UNOBSERVED")


if __name__ == "__main__":
    unittest.main()
