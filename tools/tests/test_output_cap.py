#!/usr/bin/env python3

from __future__ import annotations

import contextlib
import io
import json
import os
import runpy
import secrets
import string
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import output_cap  # noqa: E402 -- the tests import the module beside them, not as a package

CAP = output_cap.CAP_CHARS


def clean_lines(count: int, width: int = 60) -> str:
    return "\n".join(f"ok line {index:06d} " + "x" * width for index in range(count))


def large_text(error: str | None = None) -> str:
    text = clean_lines(2_000)
    if error is not None:
        text += "\n" + error + "\n" + clean_lines(2_000)
    return text


def github_token() -> str:
    alphabet = string.ascii_letters + string.digits
    return "ghp_" + "".join(secrets.choice(alphabet) for _ in range(36))


def codex_payload(response: str) -> dict:
    return {"session_id": "codex-session", "tool_use_id": "codex-call", "tool_name": "Bash", "tool_response": response}


class OutputCapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "tool-output"

    def read_payload(self, text: str, tool: str = "Read") -> dict:
        return {
            "session_id": "session-1",
            "tool_use_id": "toolu_1",
            "tool_name": tool,
            "tool_response": {"type": "text", "file": {"filePath": "/x", "content": text, "numLines": 1, "startLine": 1, "totalLines": 1, "truncatedByTokenCap": False}},
        }

    def test_threshold_is_thirty_thousand_chars(self) -> None:
        self.assertEqual(output_cap.CAP_CHARS, 30_000)

    def test_oversized_read_is_replaced_and_keeps_head_tail_and_full_file(self) -> None:
        text = large_text()
        self.assertGreater(len(text), CAP)
        hook = output_cap.claude_hook(self.read_payload(text), self.root)
        assert hook is not None
        updated = hook["hookSpecificOutput"]["updatedToolOutput"]
        content = updated["file"]["content"]
        self.assertEqual(hook["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertLess(len(content), len(text))
        self.assertIn("ok line 000000", content)
        self.assertIn("ok line 001999", content)
        saved = [path for path in self.root.rglob("*.txt")]
        self.assertEqual(len(saved), 1)
        self.assertIn(str(saved[0]), content)
        self.assertEqual(saved[0].read_text(encoding="utf-8"), text)

    def test_normal_sized_read_is_untouched(self) -> None:
        self.assertIsNone(output_cap.claude_hook(self.read_payload("short file\n"), self.root))
        self.assertFalse(self.root.exists())

    def test_error_line_from_elided_middle_is_kept(self) -> None:
        error = "ERROR: database migration 7 failed at row 12"
        hook = output_cap.claude_hook(self.read_payload(large_text(error)), self.root)
        assert hook is not None
        self.assertIn(error, hook["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"])

    def test_oversized_mcp_result_is_replaced_and_error_line_kept(self) -> None:
        error = "Traceback (most recent call last): boom"
        text = large_text(error)
        payload = {
            "session_id": "session-1",
            "tool_use_id": "toolu_2",
            "tool_name": "mcp__big__big_text",
            "tool_response": [{"type": "text", "text": text}],
        }
        hook = output_cap.claude_hook(payload, self.root)
        assert hook is not None
        blocks = hook["hookSpecificOutput"]["updatedToolOutput"]
        self.assertEqual(blocks[0]["type"], "text")
        self.assertIn(error, blocks[0]["text"])
        self.assertLess(len(blocks[0]["text"]), len(text))

    def test_bash_stdout_past_the_cap_is_replaced_and_error_kept(self) -> None:
        error = "FAILED tests/test_x.py::test_case - AssertionError"
        payload = {
            "session_id": "session-1",
            "tool_use_id": "toolu_3",
            "tool_name": "Bash",
            "tool_response": {"stdout": large_text(error), "stderr": "", "interrupted": False, "isImage": False},
        }
        hook = output_cap.claude_hook(payload, self.root)
        assert hook is not None
        updated = hook["hookSpecificOutput"]["updatedToolOutput"]
        self.assertIn(error, updated["stdout"])
        self.assertEqual(updated["stderr"], "")
        self.assertFalse(updated["interrupted"])

    def test_bash_persisted_output_is_condensed_from_claude_file_without_a_copy(self) -> None:
        claude_root = Path(self.temporary.name) / "claude"
        persisted = claude_root / "projects" / "p" / "tool-results" / "b1.txt"
        persisted.parent.mkdir(parents=True)
        error = "FAILED tests/test_y.py::test_z - AssertionError"
        persisted.write_text(large_text(error), encoding="utf-8")
        payload = {
            "session_id": "session-1",
            "tool_use_id": "toolu_4",
            "tool_name": "Bash",
            "tool_response": {
                "stdout": "preview only",
                "stderr": "",
                "interrupted": False,
                "isImage": False,
                "persistedOutputPath": str(persisted),
                "persistedOutputSize": persisted.stat().st_size,
            },
        }
        hook = output_cap.claude_hook(payload, self.root, claude_root)
        assert hook is not None
        stdout = hook["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
        self.assertIn(error, stdout)
        self.assertIn(str(persisted), stdout)
        self.assertNotIn("persistedOutputPath", hook["hookSpecificOutput"]["updatedToolOutput"])
        self.assertFalse(self.root.exists())

    def test_oversized_bash_stderr_is_capped_and_error_line_kept(self) -> None:
        error = "fatal: stderr failure in the middle"
        payload = {
            "session_id": "session-1",
            "tool_use_id": "toolu_5",
            "tool_name": "Bash",
            "tool_response": {"stdout": "", "stderr": large_text(error), "interrupted": False, "isImage": False},
        }
        hook = output_cap.claude_hook(payload, self.root)
        assert hook is not None
        updated = hook["hookSpecificOutput"]["updatedToolOutput"]
        self.assertIn(error, updated["stderr"])
        self.assertLess(len(updated["stderr"]), len(large_text(error)))
        self.assertIn("full output:", updated["stderr"])
        self.assertEqual(updated["stdout"], "")

    def test_bash_persisted_output_outside_claude_data_directory_fails_loudly(self) -> None:
        claude_root = Path(self.temporary.name) / "claude"
        claude_root.mkdir()
        outside = Path(self.temporary.name) / "elsewhere.txt"
        outside.write_text(large_text(), encoding="utf-8")
        payload = {
            "session_id": "s",
            "tool_use_id": "t",
            "tool_name": "Bash",
            "tool_response": {"stdout": "preview", "stderr": "", "persistedOutputPath": str(outside)},
        }
        with self.assertRaises(ValueError):
            output_cap.claude_hook(payload, self.root, claude_root)

    def test_unknown_shape_passes_through_without_replacement(self) -> None:
        payload = {"session_id": "s", "tool_use_id": "t", "tool_name": "Grep", "tool_response": {"matches": [clean_lines(2_000)]}}
        self.assertIsNone(output_cap.claude_hook(payload, self.root))

    def test_mcp_result_with_non_text_block_passes_through(self) -> None:
        payload = {"session_id": "s", "tool_use_id": "t", "tool_name": "mcp__x__y", "tool_response": [{"type": "image", "data": clean_lines(2_000)}]}
        self.assertIsNone(output_cap.claude_hook(payload, self.root))

    def test_error_lines_past_the_ceiling_keep_first_and_last_with_explicit_marker(self) -> None:
        errors = [f"error {index:07d} " + "e" * 200 for index in range(2_000)]
        text = clean_lines(1_000) + "\n" + "\n".join(errors) + "\n" + clean_lines(1_000)
        hook = output_cap.claude_hook(self.read_payload(text), self.root)
        assert hook is not None
        content = hook["hookSpecificOutput"]["updatedToolOutput"]["file"]["content"]
        saved = next(self.root.rglob("*.txt"))
        marker = [line for line in content.splitlines() if "more error lines elided" in line]
        self.assertEqual(len(marker), 1)
        elided = int(marker[0].split(" more ")[0].lstrip("["))
        kept = [line for line in content.splitlines() if line.startswith("error ")]
        self.assertEqual(len(kept) + elided, len(errors))
        self.assertIn(errors[0], kept)
        self.assertIn(errors[-1], kept)
        self.assertIn(str(saved), marker[0])

    def test_sessions_older_than_retention_are_pruned_and_symlinks_are_not_followed(self) -> None:
        old_session = self.root / "old-session"
        old_session.mkdir(parents=True)
        (old_session / "stale.txt").write_text("stale", encoding="utf-8")
        fresh_session = self.root / "fresh-session"
        fresh_session.mkdir()
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep", encoding="utf-8")
        (self.root / "link").symlink_to(outside, target_is_directory=True)
        eight_days_ago = time.time() - (output_cap.RETENTION_DAYS + 1) * 86400
        os.utime(old_session, (eight_days_ago, eight_days_ago))
        os.utime(self.root / "link", (eight_days_ago, eight_days_ago), follow_symlinks=False)
        output_cap.claude_hook(self.read_payload(large_text()), self.root)
        self.assertFalse(old_session.exists())
        self.assertTrue(fresh_session.is_dir())
        self.assertTrue((outside / "keep.txt").is_file())
        self.assertTrue((self.root / "link").is_symlink())

    def test_prune_tolerates_a_session_removed_by_a_concurrent_save(self) -> None:
        stale = self.root / "stale-session"
        stale.mkdir(parents=True)
        eight_days_ago = time.time() - (output_cap.RETENTION_DAYS + 1) * 86400
        os.utime(stale, (eight_days_ago, eight_days_ago))
        with mock.patch.object(output_cap.shutil, "rmtree", side_effect=FileNotFoundError) as remover:
            hook = output_cap.claude_hook(self.read_payload(large_text()), self.root)
        remover.assert_called_once_with(str(stale))
        self.assertIsNotNone(hook)
        self.assertEqual(len(list(self.root.rglob("*.txt"))), 1)

    def test_saved_file_is_owner_only_and_outside_repository(self) -> None:
        hook = output_cap.claude_hook(self.read_payload(large_text()), self.root)
        assert hook is not None
        saved = next(self.root.rglob("*.txt"))
        self.assertEqual(stat.S_IMODE(os.stat(saved).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(saved.parent).st_mode), 0o700)
        self.assertNotIn(TOOLS.parent, saved.parents)

    def test_opencode_replaces_output_and_names_the_saved_file(self) -> None:
        result = output_cap.opencode_hook({"sessionID": "s", "callID": "c1", "output": large_text()}, self.root)
        self.assertIn("output capped", result["output"])
        self.assertIn(str(next(self.root.rglob("*.txt"))), result["output"])

    def test_opencode_small_output_is_returned_unchanged(self) -> None:
        self.assertEqual(output_cap.opencode_hook({"sessionID": "s", "callID": "c", "output": "ok\n"}, self.root), {"output": "ok\n"})

    def test_opencode_secret_replaces_output_and_writes_no_file(self) -> None:
        token = github_token()
        result = output_cap.opencode_hook({"sessionID": "s", "callID": "c", "output": f"leak {token}\n" + large_text()}, self.root)
        self.assertNotIn(token, result["output"])
        self.assertTrue(result["output"].startswith("Factory output guard:"))
        self.assertFalse(self.root.exists())

    def test_claude_large_secret_is_redacted_and_never_saved(self) -> None:
        token = github_token()
        result = output_cap.claude_hook(self.read_payload(large_text() + f"\n{token}\n"), self.root)
        assert result is not None
        self.assertNotIn(token, json.dumps(result))
        self.assertIn("Factory output guard", json.dumps(result))
        self.assertFalse(self.root.exists())

    def test_codex_secret_blocks_with_rule_id_and_no_file(self) -> None:
        token = github_token()
        result = output_cap.codex_hook(codex_payload(f"printed {token}"), self.root)
        assert result is not None
        self.assertEqual(result["decision"], "block")
        self.assertNotIn(token, result["reason"])
        self.assertFalse(self.root.exists())

    def test_codex_fallback_warning_surfaces_as_system_message(self) -> None:
        with mock.patch.object(output_cap, "rule_ids", return_value=([], "gitleaks not found")):
            result = output_cap.codex_hook(codex_payload("clean output"), self.root)
        self.assertEqual(result, {"systemMessage": "Factory output guard warning: gitleaks not found"})

    def test_codex_large_output_is_condensed_into_the_block_reason_and_saved(self) -> None:
        error = "FAILED tests/test_codex.py::test_carrier - AssertionError"
        result = output_cap.codex_hook(codex_payload(large_text(error)), self.root)
        assert result is not None
        self.assertEqual(result["decision"], "block")
        self.assertIn(error, result["reason"])
        self.assertIn("output capped", result["reason"])
        saved = next(self.root.rglob("*.txt"))
        self.assertIn(str(saved), result["reason"])
        self.assertEqual(saved.read_text(encoding="utf-8"), large_text(error))

    def test_codex_condensed_reason_fits_codex_display_and_keeps_middle_errors(self) -> None:
        error = "ERROR: codex middle failure must survive"
        text = "\n".join(f"row {i:05d} " + "c" * 80 for i in range(200)) + "\n" + error + "\n" + "\n".join(f"row {i:05d} " + "c" * 80 for i in range(200, 400))
        result = output_cap.codex_hook(codex_payload(text), self.root)
        assert result is not None
        self.assertLessEqual(len(result["reason"]), 10_000)
        self.assertIn(error, result["reason"])

    def test_codex_clean_small_output_is_untouched(self) -> None:
        self.assertIsNone(output_cap.codex_hook(codex_payload("ok\n"), self.root))
        self.assertFalse(self.root.exists())

    def test_opencode_without_a_call_id_fails_loudly_and_writes_nothing(self) -> None:
        with self.assertRaises(ValueError):
            output_cap.opencode_hook({"sessionID": "s", "output": large_text()}, self.root)
        self.assertFalse(self.root.exists())

    def test_claude_payload_without_a_session_fails_loudly(self) -> None:
        payload = self.read_payload(large_text())
        del payload["session_id"]
        with self.assertRaises(ValueError):
            output_cap.claude_hook(payload, self.root)

    def test_codex_missing_tool_response_fails_loudly(self) -> None:
        with self.assertRaises(ValueError):
            output_cap.codex_hook({"tool_name": "Bash", "session_id": "s", "tool_use_id": "t"}, self.root)

    def test_cli_reads_payload_and_writes_claude_replacement(self) -> None:
        home = Path(self.temporary.name) / "home"
        payload = json.dumps(self.read_payload(large_text()))
        stdout = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"HOME": str(home)}),
            mock.patch.object(sys, "argv", ["output_cap.py", "claude"]),
            mock.patch.object(sys, "stdin", io.StringIO(payload)),
            contextlib.redirect_stdout(stdout),
        ):
            with self.assertRaises(SystemExit) as exited:
                runpy.run_path(str(TOOLS / "output_cap.py"), run_name="__main__")
        self.assertEqual(exited.exception.code, 0)
        output = json.loads(stdout.getvalue())
        self.assertIn("updatedToolOutput", output["hookSpecificOutput"])
        saved = list((home / ".cache" / "factory" / "tool-output").rglob("*.txt"))
        self.assertEqual(len(saved), 1)

    def test_unknown_mode_is_rejected(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(output_cap.main(["gemini"], stdin=io.StringIO("{}")), 2)


if __name__ == "__main__":
    unittest.main()
