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
        with mock.patch.object(codex_rewrite.shutil, "which", return_value=str(self.rtk)):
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
