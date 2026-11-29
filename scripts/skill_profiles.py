#!/usr/bin/env python3
"""Profile-scoped skill visibility for Claude Code, Codex and OpenCode.

scripts/skill-profiles.toml maps model-invocable skills to the Profiles that
serve them. A skill absent from it is global. For each checkout whose AGENTS.md
names Profiles, these project files hide the other skills from its sessions:

- Claude Code: .claude/settings.local.json, skillOverrides "user-invocable-only"
  (code.claude.com/docs/en/skills, "Override skill visibility from settings").
- Codex: .codex/config.toml, [[skills.config]] path + enabled = false
  (openai/codex codex-rs/config/src/skills_config.rs; project layers load in
  trusted projects).
- OpenCode: .opencode/opencode.json, permission.skill "deny"
  (anomalyco/opencode docs, skills and config; a denied skill leaves the catalog).

The files are excluded through <common git dir>/info/exclude, so no tracked file
changes. A post-checkout hook renders a new worktree when git creates it.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_NAME = Path("scripts") / "skill-profiles.toml"
CLAUDE_PATH = Path(".claude/settings.local.json")
CODEX_PATH = Path(".codex/config.toml")
OPENCODE_PATH = Path(".opencode/opencode.json")
RENDERED = (CLAUDE_PATH, CODEX_PATH, OPENCODE_PATH)
CLAUDE_VALUE = "user-invocable-only"
OPENCODE_VALUE = "deny"
LEDGER_PATH = Path("factory") / "skill-profiles.json"
HOOK_MARKER = "# factory:skill-profiles post-checkout"
NULL_SHA_RE = re.compile(r"^0+$")
EXCLUDE_BEGIN = "# >>> factory skill-profiles >>>"
EXCLUDE_END = "# <<< factory skill-profiles <<<"
CODEX_BEGIN = "# >>> factory skill-profiles (generated; do not edit) >>>"
CODEX_END = "# <<< factory skill-profiles (generated) <<<"
PROFILES_LINE = re.compile(r"^Profiles:[ \t]*(.*?)[ \t]*$", re.MULTILINE)
HOOK = f"""#!/bin/sh
{HOOK_MARKER}
# Renders Profile-scoped skill visibility for a worktree git just created.
# Never blocks a checkout: a failure is a warning and the hook exits 0.
case "$1" in
*[!0]*) ;;
*)
	if [ "$3" = 1 ]; then
		if ! python3 "$HOME/.agents/scripts/skill_profiles.py" render-worktree "$(pwd -P)"; then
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
    """Parse the YAML frontmatter skills use: plain, quoted and folded (>, >-) scalars."""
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
            value = value[1:-1]
        parts[key] = [] if value in (">", ">-", ">+") else [value]
    return {name: " ".join(part for part in values if part) for name, values in parts.items()}


def model_invocable_skills(skills_root: Path) -> dict[str, str]:
    """Name -> description for every skill a harness lists to the model."""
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


def checkout_profiles(checkout: Path, known_profiles: frozenset[str]) -> frozenset[str] | None:
    """The Profiles named by the checkout's AGENTS.md, or None when it is not a Factory project."""
    agents = checkout / "AGENTS.md"
    if not agents.is_file():
        return None
    match = PROFILES_LINE.search(agents.read_text(encoding="utf-8"))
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
    """Bytes of the `name: description` line for each listed skill, UTF-8, newline included."""
    return sum(len(f"{name}: {description}\n".encode()) for name, description in skills.items() if name not in hidden)


def git(checkout: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(checkout), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def git_dirs(checkout: Path) -> tuple[Path, Path]:
    git_dir = git(checkout, "rev-parse", "--path-format=absolute", "--git-dir")
    common = git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(git_dir), Path(common)


def is_tracked(checkout: Path, relative: Path) -> bool:
    result = subprocess.run(
        ["git", "-C", str(checkout), "ls-files", "--error-unmatch", "--", str(relative)],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def read_text(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


def replace_block(text: str, begin: str, end: str, block: list[str]) -> str:
    lines = text.splitlines()
    if begin in lines and end in lines:
        start, stop = lines.index(begin), lines.index(end)
        if stop < start:
            raise SkillProfileError(f"block end precedes begin: {end}")
        lines[start : stop + 1] = block
    elif block:
        if lines and lines[-1].strip():
            lines.append("")
        lines.extend(block)
    else:
        return text
    if not any(line.strip() for line in lines):
        return ""
    return "\n".join(lines) + "\n"


def merge_owned(
    doc: dict, keys_path: tuple[str, ...], desired: dict[str, str], owned_before: set[str]
) -> tuple[dict, set[str], list[str]]:
    """Set desired keys under keys_path, removing only keys we wrote before.

    A key the user set to a different value (and we did not write) is a conflict:
    it is left alone and reported.
    """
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


def codex_block(hidden: list[str], home: Path) -> list[str]:
    block = [CODEX_BEGIN]
    for name in hidden:
        path = home / ".agents" / "skills" / name / "SKILL.md"
        block.extend(["[[skills.config]]", f"path = {json.dumps(str(path))}", "enabled = false", ""])
    return block + [CODEX_END]


def read_ledger(path: Path) -> dict[str, list[str]]:
    if not path.is_file():
        return {"claude": [], "opencode": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {"claude": list(data.get("claude", [])), "opencode": list(data.get("opencode", []))}


def plan_checkout(checkout: Path, home: Path, root: Path) -> tuple[list[Change], list[str]]:
    skills = model_invocable_skills(root / "skills")
    known = profile_names(root / "profiles")
    manifest = load_manifest(root / MANIFEST_NAME, skills, known)
    profiles = checkout_profiles(checkout, known)
    if profiles is None:
        return [], []
    git_dir, common = git_dirs(checkout)
    ledger_path = git_dir / LEDGER_PATH
    ledger = read_ledger(ledger_path)
    hidden = hidden_skills(manifest, profiles)
    changes: list[Change] = []
    errors: list[str] = []

    def project_file(relative: Path) -> str | None:
        target = checkout / relative
        if is_tracked(checkout, relative):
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
    if claude_next != claude_current and not is_tracked(checkout, CLAUDE_PATH):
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
    if opencode_next != opencode_current and not is_tracked(checkout, OPENCODE_PATH):
        changes.append(Change(checkout / OPENCODE_PATH, opencode_next))

    codex_current = project_file(CODEX_PATH)
    codex_next = replace_block(codex_current or "", CODEX_BEGIN, CODEX_END, codex_block(hidden, home) if hidden else [])
    if codex_next:
        try:
            tomllib.loads(codex_next)
        except tomllib.TOMLDecodeError as error:
            raise SkillProfileError(f"{CODEX_PATH} would not parse: {error}") from error
    if (codex_next or None) != codex_current and not is_tracked(checkout, CODEX_PATH):
        changes.append(Change(checkout / CODEX_PATH, codex_next or None))

    exclude = common / "info" / "exclude"
    exclude_current = read_text(exclude) or ""
    exclude_block = [EXCLUDE_BEGIN, *(f"/{path.as_posix()}" for path in RENDERED), EXCLUDE_END]
    exclude_next = replace_block(exclude_current, EXCLUDE_BEGIN, EXCLUDE_END, exclude_block)
    if exclude_next != exclude_current:
        changes.append(Change(exclude, exclude_next))

    changes.append(hook_change(checkout, common))

    ledger_next = None
    if claude_owned or opencode_owned:
        ledger_next = json.dumps({"claude": sorted(claude_owned), "opencode": sorted(opencode_owned)}, indent=2) + "\n"
    ledger_current = read_text(ledger_path)
    if ledger_next != ledger_current:
        changes.append(Change(ledger_path, ledger_next))
    return changes, errors


def hook_change(checkout: Path, common: Path) -> Change:
    configured = subprocess.run(
        ["git", "-C", str(checkout), "config", "--path", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
    )
    if configured.returncode == 0 and configured.stdout.strip():
        hooks = Path(configured.stdout.strip())
        hooks = hooks if hooks.is_absolute() else checkout / hooks
    else:
        hooks = common / "hooks"
    path = hooks / "post-checkout"
    current = read_text(path)
    if current is not None and HOOK_MARKER not in current:
        raise SkillProfileError(f"{path} is a foreign post-checkout hook; not overwriting it")
    return Change(path, HOOK, True)


def plan_all(checkouts: list[Path], home: Path, root: Path = ROOT) -> tuple[dict[Path, Change], list[str]]:
    changes: dict[Path, Change] = {}
    errors: list[str] = []
    for checkout in checkouts:
        try:
            planned, checkout_errors = plan_checkout(checkout, home, root)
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


def apply(changes: dict[Path, Change]) -> None:
    for change in changes.values():
        if not _differs(change):
            continue
        if change.text is None:
            change.path.unlink(missing_ok=True)
            continue
        change.path.parent.mkdir(parents=True, exist_ok=True)
        change.path.write_text(change.text, encoding="utf-8")
        if change.executable:
            change.path.chmod(0o755)


def render_worktree(path: Path, home: Path) -> int:
    changes, errors = plan_all([path.resolve()], home)
    if errors:
        for error in errors:
            print(f"skill-profiles: {error}", file=sys.stderr)
        return 1
    apply(changes)
    return 0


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
    worktree.add_argument("--home", type=Path, default=Path.home())
    measured = commands.add_parser("measure", help="listing size before and after Profile filtering")
    measured.add_argument("profiles", nargs="+")
    args = parser.parse_args(argv)
    if args.command == "render-worktree":
        return render_worktree(args.path, args.home.expanduser())
    for line in measure(ROOT, args.profiles):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
