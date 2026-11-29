#!/usr/bin/env python3
"""Rewrite Codex shell commands through rtk, using the PreToolUse updatedInput contract.

Usage: codex_rewrite.py codex < hook-payload.json
"""

from __future__ import annotations

import json
import shutil
import subprocess  # nosec B404 -- the hook runs the local rtk rewrite engine
import sys
from typing import Any

REWRITE_TIMEOUT_SECONDS = 3


REWRITE_EXIT_CODES = (0, 1, 2, 3)


def rewrite(command: str, rtk: str) -> str | None:
    try:
        completed = subprocess.run(  # nosec B603 -- fixed argv; the command is passed as one argument
            [rtk, "rewrite", command],
            capture_output=True,
            text=True,
            timeout=REWRITE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"rtk rewrite could not run: {error}") from error
    if completed.returncode not in REWRITE_EXIT_CODES:
        raise ValueError(f"rtk rewrite exited with code {completed.returncode}: {completed.stderr.strip()}")
    if completed.returncode in (1, 3):
        return None
    if completed.returncode == 2:
        message = completed.stdout.strip()
        if message:
            raise ValueError(f"rtk denied the command: {message}")
        return None
    return completed.stdout.strip()


def codex_hook(payload: dict[str, Any], rtk: str | None) -> dict[str, Any] | None:
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict) or not isinstance(tool_input.get("command"), str):
        raise ValueError("Codex PreToolUse input has no string tool_input.command")
    if rtk is None:
        print("Factory codex rewrite: rtk is not on PATH; commands run unrewritten", file=sys.stderr)
        return None
    rewritten = rewrite(tool_input["command"], rtk)
    if not rewritten or rewritten == tool_input["command"]:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {**tool_input, "command": rewritten},
        }
    }


def main(argv: list[str], stdin: Any = sys.stdin, stdout: Any = sys.stdout) -> int:
    if argv != ["codex"]:
        print("usage: codex_rewrite.py codex", file=sys.stderr)
        return 2
    try:
        payload = json.load(stdin)
    except (json.JSONDecodeError, UnicodeDecodeError):
        print("Factory codex rewrite: invalid JSON input", file=sys.stderr)
        return 2
    if not isinstance(payload, dict):
        print("Factory codex rewrite: hook input must be a JSON object", file=sys.stderr)
        return 2
    try:
        output = codex_hook(payload, shutil.which("rtk"))
    except ValueError as error:
        print(f"Factory codex rewrite: {error}", file=sys.stderr)
        return 2
    if output is not None:
        stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
