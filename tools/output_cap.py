#!/usr/bin/env python3
"""Cap oversized harness tool output and guard Codex and OpenCode output.

The durable limits are in docs/output-cap.md.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
import sys
import time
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
RETENTION_DAYS = 7
CODEX_CAP_CHARS = 9_000
CODEX_HEAD_CHARS = 3_000
CODEX_TAIL_CHARS = 2_000
CODEX_ERROR_CEILING_CHARS = 3_000
OUTPUT_ROOT = Path.home() / ".cache" / "factory" / "tool-output"
CLAUDE_ROOT = Path.home() / ".claude"
ERROR_PATTERN = re.compile(r"error|exception|traceback|fatal|panic|failed|FAIL", re.IGNORECASE)
MODES = ("claude", "codex", "opencode")


def safe_name(value: object) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", str(value))[:80] or "unknown"


def prune_old_sessions(root: Path, now: float) -> None:
    if not root.is_dir():
        return
    cutoff = now - RETENTION_DAYS * 86400
    with os.scandir(root) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            try:
                if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    shutil.rmtree(entry.path)
            except FileNotFoundError:
                continue


def save_full_output(root: Path, session: str, label: str, text: str) -> Path:
    prune_old_sessions(root, time.time())
    directory = root / safe_name(session)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, stat.S_IRWXU)
    path = directory / f"{safe_name(label)}-{secrets.token_hex(8)}.txt"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def keep_error_lines(errors: list[str], ceiling: int) -> tuple[list[str], int]:
    if sum(len(line) + 1 for line in errors) <= ceiling:
        return errors, 0
    half = ceiling // 2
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


def condense(text: str, path: Path, head: int = HEAD_CHARS, tail: int = TAIL_CHARS, ceiling: int = ERROR_CEILING_CHARS) -> str:
    middle = text[head : len(text) - tail]
    errors = [line for line in middle.splitlines() if ERROR_PATTERN.search(line)]
    kept, elided = keep_error_lines(errors, ceiling)
    parts = [
        f"[output capped: {len(text)} chars; full output: {path}]",
        text[:head],
        f"[... {len(middle)} chars elided; full output: {path}]",
    ]
    if kept:
        parts.append("[error lines from the elided middle]")
        parts.extend(kept)
    if elided:
        parts.append(f"[{elided} more error lines elided; full output: {path}]")
    parts.append(text[len(text) - tail :])
    return "\n".join(parts)


def guard_message(findings: list[str]) -> str:
    return "Factory output guard: " + ", ".join(findings)


def cap_text(text: str, root: Path, session: str, label: str) -> str | None:
    if len(text) <= CAP_CHARS:
        return None
    findings, _ = rule_ids(text)
    if findings:
        return guard_message(findings)
    return condense(text, save_full_output(root, session, label, text))


def required_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"hook input has no {key}")
    return value


def persisted_stdout(response: dict[str, Any], claude_root: Path) -> tuple[str, Path] | None:
    value = response.get("persistedOutputPath")
    if not isinstance(value, str) or not value:
        return None
    path = Path(value).resolve()
    if claude_root.resolve() not in path.parents or not path.is_file():
        raise ValueError("Bash persisted output is not under Claude Code's data directory")
    return path.read_text(encoding="utf-8", errors="replace"), path


def claude_response(payload: dict[str, Any], root: Path, claude_root: Path = CLAUDE_ROOT) -> dict[str, Any] | None:
    response = payload.get("tool_response")
    session = required_string(payload, "session_id")
    label = required_string(payload, "tool_use_id")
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
                findings, _ = rule_ids(full)
                updated["stdout"] = guard_message(findings) if findings else condense(full, path)
                updated.pop("persistedOutputPath", None)
                updated.pop("persistedOutputSize", None)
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
    session = required_string(payload, "sessionID")
    call = required_string(payload, "callID")
    findings, warning = rule_ids(text)
    result: dict[str, Any] = {}
    if findings:
        result["output"] = "Factory output guard: " + ", ".join(findings)
    else:
        capped = cap_text(text, root, session, call)
        result["output"] = text if capped is None else capped
    if warning:
        result["warning"] = f"Factory output guard warning: {warning}"
    return result


def codex_hook(payload: dict[str, Any], root: Path) -> dict[str, Any] | None:
    response = payload.get("tool_response")
    if response is None:
        raise ValueError("Codex hook input has no tool_response")
    text = response if isinstance(response, str) else json.dumps(response, ensure_ascii=False)
    findings, warning = rule_ids(text)
    if findings:
        return {"decision": "block", "reason": "Factory output guard: " + ", ".join(findings)}
    session = required_string(payload, "session_id")
    label = required_string(payload, "tool_use_id")
    capped = None
    if len(text) > CODEX_CAP_CHARS:
        path = save_full_output(root, session, label, text)
        capped = condense(text, path, CODEX_HEAD_CHARS, CODEX_TAIL_CHARS, CODEX_ERROR_CEILING_CHARS)
    if capped is not None:
        reason = capped if warning is None else f"Factory output guard warning: {warning}\n{capped}"
        return {"decision": "block", "reason": reason}
    if warning:
        return {"systemMessage": f"Factory output guard warning: {warning}"}
    return None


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
            output = codex_hook(payload, root)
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
