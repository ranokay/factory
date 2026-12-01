#!/usr/bin/env python3
"""Profile-scoped skill visibility for Claude Code and OpenCode.

scripts/skill-profiles.toml maps model-invocable skills to the Profiles that
serve them. A skill absent from it is global. For each checkout whose AGENTS.md
names Profiles, these project files hide the other skills from its sessions:

- Claude Code: .claude/settings.local.json, skillOverrides "user-invocable-only"
  (code.claude.com/docs/en/skills, "Override skill visibility from settings").
- OpenCode: .opencode/opencode.json, permission.skill "deny"
  (anomalyco/opencode docs, skills and config; a denied skill leaves the catalog).

Codex is not rendered: codex-cli 0.172.0 ignores [[skills.config]] in a project
layer (only user and session layers count), so a project file cannot hide skills.
See docs/adr/0022-profile-scoped-skill-visibility.md.

The files are excluded through <common git dir>/info/exclude, so no tracked file
changes. A post-checkout hook renders a new worktree when git creates it.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess  # nosec B404 -- git runs from an argument list, never a shell
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_NAME = Path("scripts") / "skill-profiles.toml"
CLAUDE_PATH = Path(".claude/settings.local.json")
OPENCODE_PATH = Path(".opencode/opencode.json")
RENDERED = (CLAUDE_PATH, OPENCODE_PATH)
CLAUDE_VALUE = "user-invocable-only"
OPENCODE_VALUE = "deny"
LEDGER_PATH = Path("factory") / "skill-profiles.json"
HOOK_MARKER = "# factory:skill-profiles post-checkout"
EXCLUDE_BEGIN = "# >>> factory skill-profiles >>>"
EXCLUDE_END = "# <<< factory skill-profiles <<<"
PROFILES_LINE = re.compile(r"^Profiles:[ \t]*(.*?)[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class HookTools:
    """Absolute paths the hook bakes in, so a render never depends on PATH."""

    interpreter: str
    git: str


def hook_text(tools: HookTools) -> str:
    python = shlex.quote(tools.interpreter)
    git_bin = shlex.quote(tools.git)
    return f"""#!/bin/sh
{HOOK_MARKER}
# Renders Profile-scoped skill visibility for a worktree git just created.
# Never blocks a checkout: a failure is a warning and the hook exits 0.
case "$1" in
*[!0]*) ;;
*)
    if [ "$3" = 1 ]; then
        if ! {python} "$HOME/.agents/scripts/skill_profiles.py" render-worktree --git {git_bin} "$(pwd -P)"; then
            echo "factory: skill visibility was not rendered for $(pwd -P)" >&2
        fi
    fi
    ;;
esac
exit 0
"""


class SkillProfileError(Exception):
    pass


@dataclass(frozen=True)
class Change:
    path: Path
    text: str | None
    executable: bool = False


def parse_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillProfileError("missing frontmatter")
    try:
        end = next(index for index in range(1, len(lines)) if lines[index].strip() == "---")
    except StopIteration as error:
        raise SkillProfileError("unterminated frontmatter") from error
    parts: dict[str, list[str]] = {}
    key: str | None = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[:1] in (" ", "\t"):
            if key is None:
                raise SkillProfileError(f"continuation without a key: {line!r}")
            parts[key].append(line.strip())
            continue
        field, separator, value = line.partition(":")
        if not separator:
            raise SkillProfileError(f"unparsable frontmatter line: {line!r}")
        key = field.strip()
        value = value.strip()
        if value.startswith("|"):
            raise SkillProfileError(f"literal block scalars are not supported: {key}")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1].replace("''", "'") if value[0] == "'" else value[1:-1]
        parts[key] = [] if value in (">", ">-", ">+") else [value]
    return {name: " ".join(part for part in values if part) for name, values in parts.items()}


def model_invocable_skills(skills_root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for entry in sorted(skills_root.iterdir()):
        skill = entry / "SKILL.md"
        if not entry.is_dir() or not skill.is_file():
            continue
        fields = parse_frontmatter(skill.read_text(encoding="utf-8"))
        if fields.get("name", entry.name) != entry.name:
            raise SkillProfileError(f"{skill} names {fields.get('name')!r}; it must match its directory")
        if fields.get("disable-model-invocation") == "true":
            continue
        description = fields.get("description", "")
        if not description:
            raise SkillProfileError(f"{skill} has no description")
        found[entry.name] = description
    return found


def profile_names(profiles_root: Path) -> frozenset[str]:
    return frozenset(path.name for path in profiles_root.iterdir() if path.is_dir())


def load_manifest(path: Path, skills: dict[str, str], known_profiles: frozenset[str]) -> dict[str, frozenset[str]]:
    if not path.is_file():
        raise SkillProfileError(f"missing {path}")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    if set(data) - {"skills"}:
        raise SkillProfileError(f"{path.name} has unknown top-level keys: {sorted(set(data) - {'skills'})}")
    manifest: dict[str, frozenset[str]] = {}
    for name, entry in data.get("skills", {}).items():
        if name not in skills:
            raise SkillProfileError(f"{path.name} names {name!r}, which is not a model-invocable skill")
        if set(entry) != {"profiles"}:
            raise SkillProfileError(f"{path.name} entry {name!r} must set only profiles")
        profiles = entry["profiles"]
        if not isinstance(profiles, list) or not profiles or not all(isinstance(item, str) for item in profiles):
            raise SkillProfileError(f"{path.name} entry {name!r} needs a non-empty list of profile names")
        unknown = sorted(set(profiles) - known_profiles)
        if unknown:
            raise SkillProfileError(f"{path.name} entry {name!r} names unknown profiles: {unknown}")
        manifest[name] = frozenset(profiles)
    return manifest


FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}(?!.*`)|~{3,})")
FENCE_CLOSE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")


def outside_fences(agents: Path) -> str:
    """AGENTS.md text outside its code fences (CommonMark: up to 3 spaces, ``` or ~~~).

    A fence that never closes hides everything after it, and a truncated file looks the
    same, so any unterminated fence is an error: the checkout is skipped rather than
    treated as unprofiled, which would clear what it had rendered.
    """
    kept: list[str] = []
    region: list[str] = []
    fence: str | None = None
    for line in agents.read_text(encoding="utf-8").splitlines(keepends=True):
        if fence is None:
            opened = FENCE_OPEN.match(line)
            if opened:
                fence = opened.group(1)
            else:
                kept.append(line)
            continue
        closed = FENCE_CLOSE.match(line)
        if closed and closed.group(1)[0] == fence[0] and len(closed.group(1)) >= len(fence):
            fence = None
        else:
            region.append(line)
    if fence is not None:
        raise SkillProfileError(f"{agents} has an unclosed code fence")
    return "".join(kept)


def checkout_profiles(checkout: Path, known_profiles: frozenset[str]) -> frozenset[str] | None:
    agents = checkout / "AGENTS.md"
    if not agents.is_file():
        return None
    match = PROFILES_LINE.search(outside_fences(agents))
    if not match:
        return None
    names = frozenset(match.group(1).replace(",", " ").split())
    if not names:
        raise SkillProfileError(f"{agents} has an empty Profiles: line")
    unknown = sorted(names - known_profiles)
    if unknown:
        raise SkillProfileError(f"{agents} names unknown profiles: {unknown}")
    return names


def hidden_skills(manifest: dict[str, frozenset[str]], profiles: frozenset[str]) -> list[str]:
    return sorted(name for name, served in manifest.items() if not served & profiles)


def listing_bytes(skills: dict[str, str], hidden: frozenset[str] | set[str] = frozenset()) -> int:
    return sum(len(f"{name}: {description}\n".encode()) for name, description in skills.items() if name not in hidden)


def run_git(git_bin: str, checkout: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([git_bin, "-C", str(checkout), *args], capture_output=True, text=True)  # nosec B603  # noqa: S603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.dangerous-subprocess-use.dangerous-subprocess-use -- argv list, no shell; git is the absolute path bootstrap resolved


def git(git_bin: str, checkout: Path, *args: str) -> str:
    result = subprocess.run([git_bin, "-C", str(checkout), *args], check=True, capture_output=True, text=True)  # nosec B603  # noqa: S603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.dangerous-subprocess-use.dangerous-subprocess-use -- argv list, no shell; git is the absolute path bootstrap resolved
    return result.stdout.strip()


def git_dirs(git_bin: str, checkout: Path) -> tuple[Path, Path]:
    git_dir = git(git_bin, checkout, "rev-parse", "--path-format=absolute", "--git-dir")
    common = git(git_bin, checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(git_dir), Path(common)


def is_tracked(git_bin: str, checkout: Path, relative: Path) -> bool:
    return run_git(git_bin, checkout, "ls-files", "--error-unmatch", "--", str(relative)).returncode == 0


def read_text(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


def replace_block(text: str, begin: str, end: str, block: list[str]) -> str:
    """Replace the managed block in text, leaving every other byte as it was."""
    lines = text.splitlines(keepends=True)
    bare = [line.rstrip("\r\n") for line in lines]
    if (begin in bare) != (end in bare):
        missing = end if begin in bare else begin
        raise SkillProfileError(f"managed block marker is missing: {missing}")
    managed = [line + "\n" for line in block]
    if begin in bare and end in bare:
        start, stop = bare.index(begin), bare.index(end)
        if stop < start:
            raise SkillProfileError(f"block end precedes begin: {end}")
        lines[start : stop + 1] = managed
    elif block:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.extend(managed)
    else:
        return text
    if not any(line.strip() for line in lines):
        return ""
    return "".join(lines)


def merge_owned(
    doc: dict, keys_path: tuple[str, ...], desired: dict[str, str], owned_before: set[str]
) -> tuple[dict, set[str], list[str]]:
    parent = doc
    for key in keys_path[:-1]:
        parent = parent.setdefault(key, {})
        if not isinstance(parent, dict):
            raise SkillProfileError(f"{'.'.join(keys_path)} is not an object")
    section = parent.setdefault(keys_path[-1], {})
    if not isinstance(section, dict):
        raise SkillProfileError(f"{'.'.join(keys_path)} is not an object")
    for name in owned_before - set(desired):
        section.pop(name, None)
    owned: set[str] = set()
    conflicts: list[str] = []
    for name, value in desired.items():
        if name in section and name not in owned_before and section[name] != value:
            conflicts.append(f"{'.'.join(keys_path)}.{name} is set by you; not overwritten")
            continue
        section[name] = value
        owned.add(name)
    if not section:
        parent.pop(keys_path[-1])
    chain = [doc]
    for key in keys_path[:-1]:
        chain.append(chain[-1][key])
    for depth in range(len(keys_path) - 1, 0, -1):
        if chain[depth] == {}:
            chain[depth - 1].pop(keys_path[depth - 1])
    return doc, owned, conflicts


def json_text(doc: dict) -> str | None:
    return json.dumps(doc, indent=2) + "\n" if doc else None


def load_json(path: Path, text: str | None) -> dict:
    if text is None:
        return {}
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as error:
        raise SkillProfileError(f"{path} is not valid JSON: {error}") from error
    if not isinstance(doc, dict):
        raise SkillProfileError(f"{path} is not a JSON object")
    return doc


def read_ledger(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return {"claude": [], "opencode": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {"claude": list(data.get("claude", [])), "opencode": list(data.get("opencode", []))}


def plan_checkout(
    checkout: Path, root: Path, git_bin: str, tools: HookTools | None
) -> tuple[list[Change], list[str]]:
    skills = model_invocable_skills(root / "skills")
    known = profile_names(root / "profiles")
    manifest = load_manifest(root / MANIFEST_NAME, skills, known)
    profiles = checkout_profiles(checkout, known)
    has_profiles = profiles is not None
    git_dir, common = git_dirs(git_bin, checkout)
    ledger_path = git_dir / LEDGER_PATH
    ledger = read_ledger(ledger_path)
    exclude = common / "info" / "exclude"
    exclude_current = read_text(exclude) or ""
    if not has_profiles and not (ledger["claude"] or ledger["opencode"] or EXCLUDE_BEGIN in exclude_current):
        return [], []
    hidden = hidden_skills(manifest, profiles) if has_profiles else []
    changes: list[Change] = []
    errors: list[str] = []

    def project_file(relative: Path) -> str | None:
        target = checkout / relative
        if is_tracked(git_bin, checkout, relative):
            errors.append(f"{relative} is tracked by git; refusing to render it")
            return None
        return read_text(target)

    claude_current = project_file(CLAUDE_PATH)
    claude_doc, claude_owned, claude_conflicts = merge_owned(
        load_json(CLAUDE_PATH, claude_current),
        ("skillOverrides",),
        {name: CLAUDE_VALUE for name in hidden},
        set(ledger["claude"]),
    )
    errors.extend(claude_conflicts)
    claude_next = json_text(claude_doc)
    if claude_next != claude_current and not is_tracked(git_bin, checkout, CLAUDE_PATH):
        changes.append(Change(checkout / CLAUDE_PATH, claude_next))

    opencode_current = project_file(OPENCODE_PATH)
    opencode_doc, opencode_owned, opencode_conflicts = merge_owned(
        load_json(OPENCODE_PATH, opencode_current),
        ("permission", "skill"),
        {name: OPENCODE_VALUE for name in hidden},
        set(ledger["opencode"]),
    )
    errors.extend(opencode_conflicts)
    opencode_next = json_text(opencode_doc)
    if opencode_next != opencode_current and not is_tracked(git_bin, checkout, OPENCODE_PATH):
        changes.append(Change(checkout / OPENCODE_PATH, opencode_next))

    exclude_block = [EXCLUDE_BEGIN, *(f"/{path.as_posix()}" for path in RENDERED), EXCLUDE_END] if has_profiles else []
    exclude_next = replace_block(exclude_current, EXCLUDE_BEGIN, EXCLUDE_END, exclude_block)
    if exclude_next != exclude_current:
        changes.append(Change(exclude, exclude_next))

    if tools is not None and has_profiles:
        try:
            changes.append(hook_change(git_bin, checkout, common, tools))
        except SkillProfileError as error:
            errors.append(str(error))

    ledger_next = None
    if claude_owned or opencode_owned:
        ledger_next = json.dumps({"claude": sorted(claude_owned), "opencode": sorted(opencode_owned)}, indent=2) + "\n"
    ledger_current = read_text(ledger_path)
    if ledger_next != ledger_current:
        changes.append(Change(ledger_path, ledger_next))
    return changes, errors


def hook_change(git_bin: str, checkout: Path, common: Path, tools: HookTools) -> Change:
    configured = run_git(git_bin, checkout, "config", "--path", "--get", "core.hooksPath")
    if configured.returncode == 0 and configured.stdout.strip():
        hooks = Path(configured.stdout.strip())
        hooks = hooks if hooks.is_absolute() else checkout / hooks
    else:
        hooks = common / "hooks"
    path = hooks / "post-checkout"
    current = read_text(path)
    if current is not None and HOOK_MARKER not in current:
        raise SkillProfileError(f"{path} is a foreign post-checkout hook; not overwriting it")
    return Change(path, hook_text(tools), True)


def plan_all(
    checkouts: list[Path], git_bin: str, root: Path = ROOT, tools: HookTools | None = None
) -> tuple[dict[Path, Change], list[str]]:
    changes: dict[Path, Change] = {}
    errors: list[str] = []
    for checkout in checkouts:
        try:
            planned, checkout_errors = plan_checkout(checkout, root, git_bin, tools)
        except (SkillProfileError, subprocess.CalledProcessError, OSError, json.JSONDecodeError) as error:
            errors.append(f"{checkout}: {error}")
            continue
        errors.extend(f"{checkout}: {message}" for message in checkout_errors)
        for change in planned:
            changes.setdefault(change.path, change)
    return changes, errors


def pending(changes: dict[Path, Change]) -> list[Path]:
    return [path for path, change in changes.items() if _differs(change)]


def _differs(change: Change) -> bool:
    return read_text(change.path) != change.text


def apply(changes: dict[Path, Change]) -> list[str]:
    """Write every change that differs; a failed write is reported and the rest still apply."""
    failures: list[str] = []
    for change in changes.values():
        try:
            if not _differs(change):
                continue
            if change.text is None:
                change.path.unlink(missing_ok=True)
                continue
            change.path.parent.mkdir(parents=True, exist_ok=True)
            change.path.write_text(change.text, encoding="utf-8")
            if change.executable:
                change.path.chmod(0o755)
        except OSError as error:
            failures.append(f"{change.path}: {error.strerror or error}")
    return failures


def render_worktree(path: Path, git_bin: str) -> int:
    changes, errors = plan_all([path.resolve()], git_bin)
    if errors:
        for error in errors:
            print(f"skill-profiles: {error}", file=sys.stderr)
        return 1
    failures = apply(changes)
    for failure in failures:
        print(f"skill-profiles: {failure}", file=sys.stderr)
    return 1 if failures else 0


def measure(root: Path, profiles: list[str]) -> list[str]:
    skills = model_invocable_skills(root / "skills")
    known = profile_names(root / "profiles")
    manifest = load_manifest(root / MANIFEST_NAME, skills, known)
    total = listing_bytes(skills)
    lines = [f"all model-invocable skills: {len(skills)} listed, {total} bytes"]
    for profile in profiles:
        if profile not in known:
            raise SkillProfileError(f"unknown profile {profile!r}")
        hidden = set(hidden_skills(manifest, frozenset([profile])))
        visible = {name: description for name, description in skills.items() if name not in hidden}
        lines.append(
            f"profile {profile}: {len(visible)} listed, {listing_bytes(skills, hidden)} bytes "
            f"({len(hidden)} hidden: {', '.join(sorted(hidden)) or 'none'})"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    worktree = commands.add_parser("render-worktree", help="render one worktree after git creates it")
    worktree.add_argument("path", type=Path)
    worktree.add_argument("--git", required=True, help="absolute git the hook was written with")
    measured = commands.add_parser("measure", help="listing size before and after Profile filtering")
    measured.add_argument("profiles", nargs="+")
    args = parser.parse_args(argv)
    if args.command == "render-worktree":
        return render_worktree(args.path, args.git)
    for line in measure(ROOT, args.profiles):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
