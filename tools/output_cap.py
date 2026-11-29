#!/usr/bin/env python3
"""Cap oversized tool output for the agent harnesses, and scan Codex and OpenCode output for secrets.

Usage: output_cap.py {claude|codex|opencode} < hook-payload.json

Claude Code (PostToolUse) replaces an oversized Read, Bash or MCP result with `updatedToolOutput`.
OpenCode (tool.execute.after) replaces `output.output`. Codex (PostToolUse) can only block with a reason,
so its mode scans for secrets and never condenses output.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any

try:
    from tools.secret_guard import rule_ids
except ModuleNotFoundError:
    from secret_guard import rule_ids

CAP_CHARS = 30_000
HEAD_CHARS = 15_000
TAIL_CHARS = 10_000
ERROR_CEILING_CHARS = 4 * CAP_CHARS
OUTPUT_ROOT = Path.home() / ".cache" / "factory" / "tool-output"
CLAUDE_ROOT = Path.home() / ".claude"
ERROR_PATTERN = re.compile(r"error|exception|traceback|fatal|panic|failed|FAIL", re.IGNORECASE)
MODES = ("claude", "codex", "opencode")


def safe_name(value: object) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", str(value))[:80] or "unknown"


def save_full_output(root: Path, session: str, label: str, text: str) -> Path:
    directory = root / safe_name(session)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = directory / f"{safe_name(label)}-{secrets.token_hex(8)}.txt"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def keep_error_lines(errors: list[str]) -> tuple[list[str], int]:
    if sum(len(line) + 1 for line in errors) <= ERROR_CEILING_CHARS:
        return errors, 0
    half = ERROR_CEILING_CHARS // 2
    front: list[str] = []
    used = 0
    for line in errors:
        if used + len(line) + 1 > half:
            break
        front.append(line)
        used += len(line) + 1
    back: list[str] = []
    used = 0
    for line in reversed(errors[len(front) :]):
        if used + len(line) + 1 > half:
            break
        back.append(line)
        used += len(line) + 1
    back.reverse()
    return front + back, len(errors) - len(front) - len(back)


def condense(text: str, path: Path) -> str:
    middle = text[HEAD_CHARS : len(text) - TAIL_CHARS]
    errors = [line for line in middle.splitlines() if ERROR_PATTERN.search(line)]
    kept, elided = keep_error_lines(errors)
    parts = [
        f"[output capped: {len(text)} chars; full output: {path}]",
        text[:HEAD_CHARS],
        f"[... {len(middle)} chars elided; full output: {path}]",
    ]
    if kept:
        parts.append("[error lines from the elided middle]")
        parts.extend(kept)
    if elided:
        parts.append(f"[{elided} more error lines elided; full output: {path}]")
    parts.append(text[len(text) - TAIL_CHARS :])
    return "\n".join(parts)


def cap_text(text: str, root: Path, session: str, label: str) -> str | None:
    if len(text) <= CAP_CHARS:
        return None
    return condense(text, save_full_output(root, session, label, text))


def persisted_stdout(response: dict[str, Any], claude_root: Path) -> tuple[str, Path] | None:
    # Claude Code writes an oversized Bash stdout to a file and returns only a preview; the file holds the full output.
    value = response.get("persistedOutputPath")
    if not isinstance(value, str) or not value:
        return None
    path = Path(value).resolve()
    if claude_root.resolve() not in path.parents or not path.is_file():
        raise ValueError("Bash persisted output is not under Claude Code's data directory")
    return path.read_text(encoding="utf-8", errors="replace"), path


def claude_response(payload: dict[str, Any], root: Path, claude_root: Path = CLAUDE_ROOT) -> dict[str, Any] | None:
    response = payload.get("tool_response")
    session = str(payload.get("session_id", ""))
    label = str(payload.get("tool_use_id", "tool"))
    if isinstance(response, dict) and isinstance(response.get("file"), dict):
        content = response["file"].get("content")
        if response.get("type") != "text" or not isinstance(content, str):
            return None
        capped = cap_text(content, root, session, f"{label}-read")
        if capped is None:
            return None
        return {**response, "file": {**response["file"], "content": capped}}
    if isinstance(response, dict) and isinstance(response.get("stdout"), str):
        changed = False
        updated = dict(response)
        persisted = persisted_stdout(response, claude_root)
        if persisted is not None:
            full, path = persisted
            if len(full) > CAP_CHARS:
                updated["stdout"] = condense(full, path)
                changed = True
        elif (capped := cap_text(response["stdout"], root, session, f"{label}-stdout")) is not None:
            updated["stdout"] = capped
            changed = True
        value = response.get("stderr")
        if isinstance(value, str) and (capped := cap_text(value, root, session, f"{label}-stderr")) is not None:
            updated["stderr"] = capped
            changed = True
        return updated if changed else None
    if str(payload.get("tool_name", "")).startswith("mcp__") and isinstance(response, list):
        if not all(isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str) for block in response):
            return None
        changed = False
        updated_blocks = []
        for index, block in enumerate(response):
            capped = cap_text(block["text"], root, session, f"{label}-mcp-{index}")
            if capped is None:
                updated_blocks.append(block)
            else:
                updated_blocks.append({**block, "text": capped})
                changed = True
        return updated_blocks if changed else None
    return None


def claude_hook(payload: dict[str, Any], root: Path, claude_root: Path = CLAUDE_ROOT) -> dict[str, Any] | None:
    updated = claude_response(payload, root, claude_root)
    if updated is None:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": updated}}


def opencode_hook(payload: dict[str, Any], root: Path) -> dict[str, Any]:
    text = payload.get("output")
    if not isinstance(text, str):
        raise ValueError("OpenCode hook input has no string output")
    findings, warning = rule_ids(text)
    result: dict[str, Any] = {}
    if findings:
        result["output"] = "Factory output guard: " + ", ".join(findings)
    else:
        capped = cap_text(text, root, str(payload.get("sessionID", "")), str(payload.get("callID", "tool")))
        result["output"] = text if capped is None else capped
    if warning:
        result["warning"] = f"Factory output guard warning: {warning}"
    return result


def codex_hook(payload: dict[str, Any]) -> dict[str, Any] | None:
    response = payload.get("tool_response")
    if response is None:
        raise ValueError("Codex hook input has no tool_response")
    text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
    findings, _warning = rule_ids(text)
    if not findings:
        return None
    return {"decision": "block", "reason": "Factory output guard: " + ", ".join(findings)}


def main(argv: list[str], stdin: Any = sys.stdin, stdout: Any = sys.stdout, root: Path = OUTPUT_ROOT) -> int:
    if len(argv) != 1 or argv[0] not in MODES:
        print(f"usage: output_cap.py {{{'|'.join(MODES)}}}", file=sys.stderr)
        return 2
    try:
        payload = json.load(stdin)
    except (json.JSONDecodeError, UnicodeDecodeError):
        print("Factory output guard: invalid JSON input", file=sys.stderr)
        return 2
    if not isinstance(payload, dict):
        print("Factory output guard: hook input must be a JSON object", file=sys.stderr)
        return 2
    mode = argv[0]
    try:
        if mode == "claude":
            output = claude_hook(payload, root)
        elif mode == "codex":
            output = codex_hook(payload)
        else:
            output = opencode_hook(payload, root)
    except ValueError as error:
        print(f"Factory output guard: {error}", file=sys.stderr)
        return 2
    if output is not None:
        stdout.write(json.dumps(output, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
