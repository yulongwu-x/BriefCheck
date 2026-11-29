"""Tests for the Claude Code Stop hook (`briefcheck hook`)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from briefcheck.cli import main
from briefcheck.hook import build_claude_settings_snippet, run_claude_stop_hook

_SAMPLE_DIFF = """\
diff --git a/auth.py b/auth.py
--- a/auth.py
+++ b/auth.py
@@ -1,4 +1,2 @@
 def guard(user):
-    if not user.is_admin:
-        raise PermissionError()
     return True
"""


class HookTests(unittest.TestCase):
    def _run_cli(self, argv: list[str], stdin_text: str = "") -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(stdin_text)),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_stop_hook_blocks_with_exit_2_on_hallucinated_citations(self) -> None:
        payload = json.dumps(
            {
                "session_id": "sess-1",
                "cwd": "/repo",
                "hook_event_name": "Stop",
                "stop_hook_active": False,
                "last_assistant_message": (
                    "Found two issues:\n"
                    "- Deleted check cited as new: `auth.py:3`\n"
                    "- Out-of-hunk line: `auth.py:99`\n"
                    "- Unchanged helper reference: `other.py:12`\n"
                ),
            }
        )
        with patch("briefcheck.hook._resolve_hook_diff", return_value=(_SAMPLE_DIFF, "abcdef1234567")):
            code, out, err = self._run_cli(["hook", "claude-stop"], stdin_text=payload)

        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("deleted_line_cited_as_new", err)
        self.assertIn("line_out_of_hunk", err)
        # External unchanged files are allowed by default so normal coding chats aren't blocked.
        self.assertNotIn("unknown_file", err)
        self.assertNotIn("other.py:12", err)

    def test_stop_hook_passes_when_citations_are_valid(self) -> None:
        payload = json.dumps(
            {
                "cwd": "/repo",
                "hook_event_name": "Stop",
                "stop_hook_active": False,
                "last_assistant_message": (
                    "Removed admin check at `auth.py:2–3` (base); `auth.py:2` returns True."
                ),
            }
        )
        with patch("briefcheck.hook._resolve_hook_diff", return_value=(_SAMPLE_DIFF, "abcdef1234567")):
            code, out, err = self._run_cli(["hook", "claude-stop"], stdin_text=payload)

        self.assertEqual((code, out, err), (0, "", ""))

    def test_stop_hook_respects_loop_guard(self) -> None:
        payload = json.dumps(
            {
                "cwd": "/repo",
                "hook_event_name": "Stop",
                "stop_hook_active": True,
                "last_assistant_message": "Bogus line `auth.py:999`.",
            }
        )
        with patch("briefcheck.hook._resolve_hook_diff") as mock_diff:
            code, out, err = self._run_cli(["hook", "claude-stop"], stdin_text=payload)

        self.assertEqual((code, out, err), (0, "", ""))
        mock_diff.assert_not_called()

    def test_stop_hook_skips_messages_without_citations_and_malformed_stdin(self) -> None:
        with patch("briefcheck.hook._resolve_hook_diff") as mock_diff:
            code_plain, _, err_plain = self._run_cli(
                ["hook", "claude-stop"],
                stdin_text=json.dumps({"last_assistant_message": "All tests pass!"}),
            )
            code_bad, _, err_bad = self._run_cli(["hook", "claude-stop"], stdin_text="{not json")
            code_empty, _, err_empty = self._run_cli(["hook", "claude-stop"], stdin_text="")

        self.assertEqual((code_plain, err_plain), (0, ""))
        self.assertEqual((code_bad, err_bad), (0, ""))
        self.assertEqual((code_empty, err_empty), (0, ""))
        mock_diff.assert_not_called()

    def test_stop_hook_reads_transcript_fallback_when_last_message_absent(self) -> None:
        with TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "session.jsonl"
            transcript.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "user", "message": {"role": "user", "content": "Review diff"}}),
                        json.dumps(
                            {
                                "type": "assistant",
                                "message": {
                                    "role": "assistant",
                                    "content": [{"type": "text", "text": "Bug at `auth.py:99`."}],
                                },
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            payload = json.dumps(
                {
                    "cwd": tmp,
                    "hook_event_name": "Stop",
                    "stop_hook_active": False,
                    "transcript_path": str(transcript),
                }
            )
            with patch("briefcheck.hook._resolve_hook_diff", return_value=(_SAMPLE_DIFF, None)):
                err = io.StringIO()
                code = run_claude_stop_hook(in_stream=io.StringIO(payload), err_stream=err)

        self.assertEqual(code, 2)
        self.assertIn("line_out_of_hunk", err.getvalue())

    def test_stop_hook_strict_external_files_flag_blocks_unknown_file(self) -> None:
        payload = json.dumps(
            {
                "cwd": "/repo",
                "stop_hook_active": False,
                "last_assistant_message": "Check `ghost.py:42`.",
            }
        )
        with patch("briefcheck.hook._resolve_hook_diff", return_value=(_SAMPLE_DIFF, None)):
            code, _, err = self._run_cli(
                ["hook", "claude-stop", "--strict-external-files"],
                stdin_text=payload,
            )

        self.assertEqual(code, 2)
        self.assertIn("unknown_file", err)
        self.assertIn("ghost.py:42", err)

    def test_print_config_outputs_valid_claude_settings_json(self) -> None:
        code, out, err = self._run_cli(
            ["hook", "print-config", "--git-base", "origin/main", "--strict-external-files"]
        )
        self.assertEqual((code, err), (0, ""))
        parsed = json.loads(out)
        cmd = parsed["hooks"]["Stop"][0]["hooks"][0]["command"]
        self.assertEqual(
            cmd,
            "briefcheck hook claude-stop --git-base origin/main --strict-external-files",
        )
        self.assertEqual(
            build_claude_settings_snippet()["hooks"]["Stop"][0]["hooks"][0]["command"],
            "briefcheck hook claude-stop",
        )


if __name__ == "__main__":
    unittest.main()
