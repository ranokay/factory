#!/usr/bin/env python3

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

import codex_rewrite  # noqa: E402 -- the tests import the module beside them, not as a package


def payload(command: str) -> dict:
    return {"session_id": "s", "tool_use_id": "t", "tool_name": "Bash", "tool_input": {"command": command}}


class CodexRewriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.rtk = Path(self.temporary.name) / "rtk"
        self.rtk.write_text("#!/bin/sh\nif [ \"$1\" = rewrite ] && [ \"$2\" = 'git status' ]; then printf 'rtk git status'; fi\n", encoding="utf-8")
        self.rtk.chmod(self.rtk.stat().st_mode | stat.S_IXUSR)

    def test_rewritten_command_is_returned_as_updated_input_keeping_other_fields(self) -> None:
        result = codex_rewrite.codex_hook({"tool_input": {"command": "git status", "timeout": 5}}, str(self.rtk))
        self.assertEqual(
            result,
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "updatedInput": {"command": "rtk git status", "timeout": 5},
                }
            },
        )

    def test_unexpected_rtk_exit_code_is_reported_not_silently_skipped(self) -> None:
        failing = Path(self.temporary.name) / "rtk-fail"
        failing.write_text("#!/bin/sh\necho 'bad rule' >&2\nexit 4\n", encoding="utf-8")
        failing.chmod(failing.stat().st_mode | stat.S_IXUSR)
        with self.assertRaises(ValueError):
            codex_rewrite.codex_hook(payload("git status"), str(failing))

    def test_rtk_exit_one_means_no_rewrite_even_with_stdout(self) -> None:
        none_rule = Path(self.temporary.name) / "rtk-none"
        none_rule.write_text("#!/bin/sh\nprintf 'rtk should-not-be-used'\nexit 1\n", encoding="utf-8")
        none_rule.chmod(none_rule.stat().st_mode | stat.S_IXUSR)
        self.assertIsNone(codex_rewrite.codex_hook(payload("echo hi"), str(none_rule)))

    def test_rtk_running_past_the_timeout_fails_loudly(self) -> None:
        slow = Path(self.temporary.name) / "rtk-slow"
        slow.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
        slow.chmod(slow.stat().st_mode | stat.S_IXUSR)
        with mock.patch.object(codex_rewrite, "REWRITE_TIMEOUT_SECONDS", 0.2):
            with self.assertRaises(ValueError):
                codex_rewrite.codex_hook(payload("git status"), str(slow))

    def test_unreachable_rtk_binary_fails_loudly(self) -> None:
        with self.assertRaises(ValueError):
            codex_rewrite.codex_hook(payload("git status"), str(Path(self.temporary.name) / "missing-rtk"))

    def test_rtk_deny_with_a_message_is_reported_and_a_bare_deny_defers(self) -> None:
        denying = Path(self.temporary.name) / "rtk-deny"
        denying.write_text("#!/bin/sh\necho 'rm -rf is denied'\nexit 2\n", encoding="utf-8")
        denying.chmod(denying.stat().st_mode | stat.S_IXUSR)
        with self.assertRaises(ValueError):
            codex_rewrite.codex_hook(payload("rm -rf x"), str(denying))
        bare = Path(self.temporary.name) / "rtk-bare-deny"
        bare.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
        bare.chmod(bare.stat().st_mode | stat.S_IXUSR)
        self.assertIsNone(codex_rewrite.codex_hook(payload("rm -rf x"), str(bare)))

    def test_rewrite_under_an_ask_rule_is_left_for_host_approval(self) -> None:
        asking = Path(self.temporary.name) / "rtk-ask"
        asking.write_text("#!/bin/sh\nprintf 'rtk git status'\nexit 3\n", encoding="utf-8")
        asking.chmod(asking.stat().st_mode | stat.S_IXUSR)
        self.assertIsNone(codex_rewrite.codex_hook(payload("git status"), str(asking)))

    def test_command_without_a_rewrite_passes_through_silently(self) -> None:
        self.assertIsNone(codex_rewrite.codex_hook(payload("echo hi"), str(self.rtk)))

    def test_missing_rtk_passes_through_with_a_warning_on_stderr(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertIsNone(codex_rewrite.codex_hook(payload("git status"), None))
        self.assertIn("rtk is not on PATH", stderr.getvalue())

    def test_payload_without_a_command_fails_loudly(self) -> None:
        with self.assertRaises(ValueError):
            codex_rewrite.codex_hook({"tool_input": {}}, str(self.rtk))

    def test_cli_writes_the_update_as_json(self) -> None:
        env = dict(os.environ, PATH=f"{self.rtk.parent}{os.pathsep}{os.environ['PATH']}")
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            code = codex_rewrite.main(["codex"], stdin=io.StringIO(json.dumps(payload("git status"))), stdout=stdout)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["hookSpecificOutput"]["updatedInput"]["command"], "rtk git status")


if __name__ == "__main__":
    unittest.main()
