#!/usr/bin/env python3
"""Render the Factory MCP registry into each harness's native config.

Registry entries never hold secret values: a secret header names the
environment variable that carries the value and the ``op://`` reference the
LaunchAgent reads it from. Each harness config gets that harness's own
env-var syntax, so a rendered config is safe to commit or share.

A server without ``profiles`` is global and renders into each harness's user
config. A server with ``profiles`` names Profiles under ``profiles/`` and
renders only into the Project MCP configs of repositories whose nearest
``AGENTS.md`` names one of them. Project MCP configs are local files: their
machine-specific paths are kept out of Git through the repository's local
exclude file. Trust stays a user decision: a project that a harness has not
trusted yet gets a note naming the step, and the renderer never writes trust.

Usage: mcp-sync [--check] [--env [--check]] [--home PATH] [--registry PATH]
                [--project PATH [--check]]
  --check          report drift without writing
  --env            read each secret from 1Password and set it in launchd
  --env --check    report which secret env vars launchd is missing
  --project PATH   render the Project MCP configs for the repository at or
                    above PATH, from the Profiles on its Profiles: line
"""

from __future__ import annotations

import argparse
import copy
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

ROOT: Path = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY: Path = ROOT / "mcp.json"
PROFILES_DIR: Path = ROOT / "profiles"
TARGETS: tuple[str, ...] = ("claude-code", "opencode", "codex")
JSON_KEYS: dict[str, str] = {"claude-code": "mcpServers", "opencode": "mcp"}
PROJECT_FILES: dict[str, str] = {"claude-code": ".mcp.json", "opencode": "opencode.json", "codex": ".codex/config.toml"}
CLAUDE_SETTINGS: str = ".claude/settings.local.json"
HEADER = re.compile(r"^\[([^\]]+)\]\s*$")
PROFILE_NAME = re.compile(r"^[a-z][a-z0-9-]*$")
OP_TIMEOUT: int = 60


class SyncError(Exception):
    pass


@dataclass(frozen=True)
class Registry:
    servers: Mapping
    retired: Sequence
    migrated: Mapping = field(default_factory=dict)

    def global_servers(self) -> dict:
        return {name: spec for name, spec in self.servers.items() if "profiles" not in spec}

    def scoped_servers(self) -> dict:
        return {name: spec for name, spec in self.servers.items() if "profiles" in spec}

    def matching(self, profiles: Sequence[str]) -> dict:
        return {
            name: spec
            for name, spec in self.scoped_servers().items()
            if set(spec["profiles"]) & set(profiles)
        }


def toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def expand_home(value: str, home: Path) -> str:
    if value == "~":
        return str(home)
    if value.startswith("~/"):
        return str(home / value[2:])
    return value


def backup_path(path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = path.with_name(f"{path.name}.backup-{stamp}")
    suffix = 2
    while os.path.lexists(candidate):
        candidate = path.with_name(f"{path.name}.backup-{stamp}-{suffix}")
        suffix += 1
    return candidate


def validate_profile(name: str, profiles_dir: Path, where: str) -> None:
    if not PROFILE_NAME.fullmatch(name) or not (profiles_dir / name).is_dir():
        raise SyncError(f"{where}: unknown Profile {name}; expected a directory under {profiles_dir}")


def validate_server(path: Path, name: str, spec: Mapping, profiles_dir: Path, scoped: bool) -> None:
    if not isinstance(spec, Mapping):
        raise SyncError(f"{path}: server {name} must be an object")
    transport = spec.get("transport")
    if transport not in ("stdio", "http"):
        raise SyncError(f"{path}: server {name} has unsupported transport {transport!r}")
    if transport == "stdio" and not isinstance(spec.get("command"), str):
        raise SyncError(f"{path}: server {name} is missing command")
    if transport == "http" and not isinstance(spec.get("url"), str):
        raise SyncError(f"{path}: server {name} is missing url")
    targets = spec.get("targets")
    if not isinstance(targets, list) or not targets:
        raise SyncError(f"{path}: server {name} is missing targets")
    unknown = sorted(set(targets) - set(TARGETS))
    if unknown:
        raise SyncError(f"{path}: server {name} has unknown targets: {', '.join(unknown)}")
    if "profiles" in spec:
        if not scoped:
            raise SyncError(f"{path}: migrated server {name} must not declare profiles")
        profiles = spec["profiles"]
        if not isinstance(profiles, list) or not profiles or any(not isinstance(p, str) for p in profiles):
            raise SyncError(f"{path}: server {name} profiles must be a non-empty list of Profile names")
        if len(set(profiles)) != len(profiles):
            raise SyncError(f"{path}: server {name} lists a Profile twice")
        for profile in profiles:
            validate_profile(profile, profiles_dir, f"{path}: server {name}")
    headers = spec.get("headers", {})
    if not isinstance(headers, dict):
        raise SyncError(f"{path}: server {name} headers must be an object")
    for header, value in headers.items():
        if not isinstance(value, dict):
            raise SyncError(
                f"{path}: server {name} header {header} must be an object with env and reference"
            )
        if value.get("scheme") not in (None, "Bearer"):
            raise SyncError(f"{path}: server {name} header {header} has unsupported scheme")
        if not isinstance(value.get("env"), str) or not value["env"]:
            raise SyncError(f"{path}: server {name} header {header} is missing env")
        if value["env"] == "OP_SERVICE_ACCOUNT_TOKEN":
            raise SyncError(f"{path}: service account token cannot be a registry variable")
        if not str(value.get("reference", "")).startswith("op://factory/"):
            raise SyncError(f"{path}: server {name} header {header} needs an op://factory/ reference")


def load_registry(path: Path, profiles_dir: Path = PROFILES_DIR) -> Registry:
    try:
        text = path.read_text()
    except OSError as error:
        raise SyncError(f"{path}: {error}") from None
    data = parse_json_object(path, text)
    servers = data.get("servers")
    if not isinstance(servers, dict) or not servers:
        raise SyncError(f"{path}: servers must be a non-empty object")
    retired = data.get("retired", [])
    if not isinstance(retired, list) or any(not isinstance(name, str) for name in retired):
        raise SyncError(f"{path}: retired must be a list of server names")
    overlap = sorted(set(servers) & set(retired))
    if overlap:
        raise SyncError(f"{path}: retired servers are also managed: {', '.join(overlap)}")
    for name, spec in servers.items():
        validate_server(path, name, spec, profiles_dir, scoped=True)
    migrated = data.get("migrated", {})
    if not isinstance(migrated, dict):
        raise SyncError(f"{path}: migrated must map server names to their previous global spec")
    for name, spec in migrated.items():
        if name in retired:
            raise SyncError(f"{path}: {name} is both retired and migrated")
        if name not in servers or "profiles" not in servers[name]:
            raise SyncError(f"{path}: migrated server {name} must be a Profile-scoped server")
        validate_server(path, name, spec, profiles_dir, scoped=False)
    return Registry(servers=servers, retired=retired, migrated=migrated)


def secret_references(servers: dict) -> dict[str, str]:
    references: dict[str, str] = {}
    for name, spec in servers.items():
        for header, value in (spec.get("headers") or {}).items():
            env = value["env"]
            if env in references and references[env] != value["reference"]:
                raise SyncError(f"{name} header {header}: {env} has two 1Password references")
            references[env] = value["reference"]
    return references


def header_reference(value: dict, target: str) -> str:
    prefix = f"{value['scheme']} " if value.get("scheme") else ""
    if target == "claude-code":
        return f"{prefix}${{{value['env']}}}"
    return f"{prefix}{{env:{value['env']}}}"


def headers_for(spec: dict, target: str) -> dict[str, str]:
    return {
        name: header_reference(value, target) for name, value in (spec.get("headers") or {}).items()
    }


def claude_entry(spec: dict, home: Path) -> dict:
    if spec["transport"] == "stdio":
        return {
            "type": "stdio",
            "command": expand_home(spec["command"], home),
            "args": [expand_home(arg, home) for arg in spec.get("args", [])],
            "env": spec.get("env", {}),
        }
    entry = {"type": "http", "url": spec["url"]}
    headers = headers_for(spec, "claude-code")
    if headers:
        entry["headers"] = headers
    return entry


def opencode_entry(spec: dict, home: Path) -> dict:
    if spec["transport"] == "stdio":
        entry = {
            "type": "local",
            "command": [expand_home(spec["command"], home)]
            + [expand_home(arg, home) for arg in spec.get("args", [])],
            "enabled": True,
        }
        if spec.get("env"):
            entry["environment"] = spec["env"]
        return entry
    entry = {"type": "remote", "url": spec["url"], "enabled": True}
    headers = headers_for(spec, "opencode")
    if headers:
        entry["headers"] = headers
    return entry


def json_entry(spec: dict, target: str, home: Path) -> dict:
    return claude_entry(spec, home) if target == "claude-code" else opencode_entry(spec, home)


def codex_blocks(servers: dict, home: Path) -> str:
    lines: list[str] = []
    for name, spec in servers.items():
        if "codex" not in spec["targets"]:
            continue
        lines.append(f"[mcp_servers.{name}]")
        if spec["transport"] == "stdio":
            lines.append(f"command = {toml_str(expand_home(spec['command'], home))}")
            args = ", ".join(toml_str(expand_home(arg, home)) for arg in spec.get("args", []))
            lines.append(f"args = [{args}]")
            env = spec.get("env") or {}
            if env:
                lines.append("")
                lines.append(f"[mcp_servers.{name}.env]")
                lines.extend(f"{key} = {toml_str(value)}" for key, value in env.items())
        else:
            lines.append(f"url = {toml_str(spec['url'])}")
            from_env = {}
            for header, value in (spec.get("headers") or {}).items():
                if value.get("scheme") == "Bearer" and header.lower() == "authorization":
                    lines.append(f"bearer_token_env_var = {toml_str(value['env'])}")
                else:
                    from_env[header] = value["env"]
            if from_env:
                lines.append("")
                lines.append(f"[mcp_servers.{name}.env_http_headers]")
                lines.extend(f"{key} = {toml_str(value)}" for key, value in from_env.items())
        lines.append("")
    return "\n".join(lines)


def strip_codex(text: str, names: set[str]) -> str:
    kept: list[str] = []
    skipping = False
    for line in text.splitlines():
        match = HEADER.match(line.strip())
        if match:
            parts = match.group(1).split(".")
            skipping = len(parts) > 1 and parts[0] == "mcp_servers" and parts[1] in names
        if not skipping:
            kept.append(line)
    return "\n".join(kept).rstrip() + "\n" if kept else ""


def parse_toml(text: str, path: Path) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise SyncError(f"{path}: not valid TOML") from None


def migrated_codex_names(config: dict, registry: Registry, home: Path) -> set[str]:
    servers = config.get("mcp_servers", {})
    names = set()
    for name, spec in registry.migrated.items():
        if "codex" not in spec["targets"] or not isinstance(servers, dict) or name not in servers:
            continue
        rendered = tomllib.loads(codex_blocks({name: spec}, home))["mcp_servers"][name]
        if servers[name] == rendered:
            names.add(name)
    return names


def desired_codex(text: str, registry: Registry, home: Path) -> str:
    try:
        config = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        raise SyncError("Codex config is not valid TOML") from None
    policy = config.get("shell_environment_policy", {})
    if not isinstance(policy, dict):
        raise SyncError("Codex shell_environment_policy must be a table")
    include = policy.get("include_only", [])
    exclude = policy.get("exclude", [])
    filters = policy.get("filters")
    if filters is not None:
        if not isinstance(filters, dict) or "include_only" in policy or "exclude" in policy:
            raise SyncError("Codex shell environment filters cannot mix with legacy lists")
        if len({pattern.lower() for pattern in filters}) != len(filters) or any(action not in ("include", "exclude") for action in filters.values()):
            raise SyncError("Codex shell environment filters are invalid")
        include = [pattern for pattern, action in filters.items() if action == "include"]
        exclude = [pattern for pattern, action in filters.items() if action == "exclude"]
    if not all(isinstance(patterns, list) and all(isinstance(p, str) for p in patterns) for patterns in (include, exclude)):
        raise SyncError("Codex shell environment filters must be lists of strings")
    overrides = policy.get("set", {})
    if not isinstance(overrides, dict):
        raise SyncError("Codex shell environment set must be a table")
    for env in secret_references(registry.servers):
        matches = lambda patterns: any(
            re.fullmatch(re.escape(pattern).replace(r"\*", ".*").replace(r"\?", "."), env, re.IGNORECASE)
            for pattern in patterns
        )
        if policy.get("inherit", "all") != "all" or matches(exclude) or (include and not matches(include)) or env in overrides:
            raise SyncError(f"Codex shell environment policy blocks or overrides {env}; update shell_environment_policy")
    global_servers = registry.global_servers()
    names = (
        {name for name, spec in global_servers.items() if "codex" in spec["targets"]}
        | set(registry.retired)
        | migrated_codex_names(config, registry, home)
    )
    body = strip_codex(text, names)
    lines = body.splitlines()
    policy_line = next((i for i, line in enumerate(lines) if line.strip() == "[shell_environment_policy]"), None)
    if policy_line is None:
        separator = "\n\n" if body.strip() else ""
        body = body.rstrip() + separator + "[shell_environment_policy]\nignore_default_excludes = true\n"
    else:
        end = next((i for i in range(policy_line + 1, len(lines)) if HEADER.match(lines[i].strip())), len(lines))
        lines[policy_line + 1:end] = [line for line in lines[policy_line + 1:end] if not re.match(r"\s*ignore_default_excludes\s*=", line)]
        lines.insert(policy_line + 1, "ignore_default_excludes = true")
        body = "\n".join(lines) + "\n"
    blocks = codex_blocks(global_servers, home)
    return (body.rstrip() + "\n\n" if body.strip() else "") + blocks


def project_codex(text: str, wanted: Mapping, scoped_names: Set[str], home: Path, path: Path) -> str:
    parse_toml(text, path)
    body = strip_codex(text, scoped_names)
    blocks = codex_blocks(wanted, home)
    if not blocks:
        return body
    return (body.rstrip() + "\n\n" if body.strip() else "") + blocks


def config_paths(home: Path) -> dict[str, Path]:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config").expanduser()
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex").expanduser()
    return {
        "claude-code": home / ".claude.json",
        "opencode": config / "opencode" / "opencode.json",
        "codex": codex / "config.toml",
    }


def config_target(path: Path) -> Path:
    if not path.is_symlink():
        return path
    if not path.exists():
        raise SyncError(f"{path}: config symlink does not resolve to a file")
    return path.resolve(strict=True)


def read_or_default(path: Path, default: str) -> str:
    if path.exists():
        try:
            return path.read_text()
        except OSError as error:
            raise SyncError(f"{path}: {error}") from None
    return default


def write(path: Path, text: str, check: bool, changed: list[str]) -> None:
    resolved = config_target(path)
    if resolved.exists():
        try:
            current = resolved.read_text()
        except OSError as error:
            raise SyncError(f"{path}: {error}") from None
        if current == text:
            return
    changed.append(str(path))
    if check:
        return
    resolved.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600
    if resolved.exists():
        mode = resolved.stat().st_mode & 0o777
        shutil.copy2(path, backup_path(path))
    temporary = resolved.with_name(resolved.name + ".mcp-sync.tmp")
    temporary.write_text(text)
    os.chmod(temporary, mode)
    os.replace(temporary, resolved)


def parse_json_object(path: Path, text: str) -> dict:
    try:
        document = json.loads(text)
    except ValueError as error:
        raise SyncError(f"{path}: {error}") from None
    if not isinstance(document, dict):
        raise SyncError(f"{path}: expected a JSON object")
    return document


def read_json_object(path: Path) -> dict:
    return parse_json_object(path, read_or_default(path, "{}"))


def render_json(path: Path, key: str, mutate, check: bool, changed: list[str]) -> None:
    document = read_json_object(path)
    if key in document and not isinstance(document[key], dict):
        raise SyncError(f"{path}: {key} must be an object")
    desired = mutate(copy.deepcopy(document))
    if key in desired and not desired[key] and key not in document:
        del desired[key]
    if desired == document:
        return
    write(path, json.dumps(desired, indent=2, ensure_ascii=False) + "\n", check, changed)


def global_json(document: dict, *, key: str, target: str, registry: Registry, home: Path) -> dict:
    managed = document.setdefault(key, {})
    for name in registry.retired:
        managed.pop(name, None)
    for name, spec in registry.migrated.items():
        if target in spec["targets"] and managed.get(name) == json_entry(spec, target, home):
            managed.pop(name)
    for name, spec in registry.global_servers().items():
        if target in spec["targets"]:
            managed[name] = json_entry(spec, target, home)
    return document


def project_json(document: dict, *, key: str, target: str, wanted: Mapping, scoped_names: Set[str], home: Path) -> dict:
    managed = document.setdefault(key, {})
    for name in scoped_names:
        if name not in wanted:
            managed.pop(name, None)
    for name, spec in wanted.items():
        managed[name] = json_entry(spec, target, home)
    return document


def render_claude_settings(path: Path, wanted: Sequence[str], scoped_names: Set[str], check: bool, changed: list[str]) -> None:
    document = read_json_object(path)
    enabled = document.get("enabledMcpjsonServers", [])
    if not isinstance(enabled, list) or any(not isinstance(name, str) for name in enabled):
        raise SyncError(f"{path}: enabledMcpjsonServers must be a list of server names")
    kept = [name for name in enabled if name not in scoped_names]
    desired = copy.deepcopy(document)
    merged = kept + [name for name in wanted if name not in kept]
    if merged:
        desired["enabledMcpjsonServers"] = merged
    else:
        desired.pop("enabledMcpjsonServers", None)
    if desired == document:
        return
    write(path, json.dumps(desired, indent=2, ensure_ascii=False) + "\n", check, changed)


def claude_trusted(home: Path, project: Path) -> bool:
    path = config_paths(home)["claude-code"]
    projects = read_json_object(path).get("projects", {})
    if not isinstance(projects, dict):
        raise SyncError(f"{path}: projects must be an object")
    entry = projects.get(str(project), {})
    if not isinstance(entry, dict):
        raise SyncError(f"{path}: projects entry for {project} must be an object")
    return entry.get("hasTrustDialogAccepted") is True


def codex_trusted(home: Path, project: Path) -> bool:
    path = config_paths(home)["codex"]
    config = parse_toml(read_or_default(path, ""), path)
    projects = config.get("projects", {})
    entry = projects.get(str(project), {}) if isinstance(projects, dict) else {}
    return isinstance(entry, dict) and entry.get("trust_level") == "trusted"


def git_ignores(root: Path, git: str, rel: str) -> bool:
    result = subprocess.run(
        [git, "-C", str(root), "check-ignore", "-q", "--", rel],
        capture_output=True, text=True, check=False,
    )
    if result.returncode not in (0, 1):
        raise SyncError(f"{root}: git check-ignore failed for {rel}")
    return result.returncode == 0


def git_exclude(root: Path, rels: Sequence[str], check: bool, changed: list[str], notes: list[str]) -> None:
    if not rels:
        return
    git = shutil.which("git") or "/usr/bin/git"
    located = subprocess.run(
        [git, "-C", str(root), "rev-parse", "--git-path", "info/exclude"],
        capture_output=True, text=True, check=False,
    )
    if located.returncode != 0:
        notes.append(f"note: {root} is not a Git repository, so its Project MCP configs are not excluded")
        return
    exclude = Path(located.stdout.strip())
    if not exclude.is_absolute():
        exclude = root / exclude
    needed = []
    for rel in rels:
        if not git_ignores(root, git, rel):
            needed.append(f"/{rel}")
        backup_sample = f"{rel}.backup-sample"
        if not git_ignores(root, git, backup_sample):
            needed.append(f"/{rel}.backup-*")
    current = read_or_default(exclude, "")
    lines = current.splitlines()
    missing = [line for line in needed if line not in lines]
    if not missing:
        return
    separator = "" if not current or current.endswith("\n") else "\n"
    write(exclude, current + separator + "".join(f"{line}\n" for line in missing), check, changed)


def find_agents(start: Path) -> Path:
    for directory in (start, *start.parents):
        candidate = directory / "AGENTS.md"
        if candidate.is_file():
            return candidate
    raise SyncError(f"{start}: no AGENTS.md in this directory or a parent")


def project_profiles(agents: Path) -> list[str]:
    try:
        text = agents.read_text()
    except OSError as error:
        raise SyncError(f"{agents}: {error}") from None
    lines: list[str] = []
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced and line.startswith("Profiles:"):
            lines.append(line[len("Profiles:"):].strip())
    if len(lines) != 1:
        raise SyncError(f"{agents}: needs exactly one Profiles: line, found {len(lines)}")
    names = list(dict.fromkeys(name for name in re.split(r"[\s,]+", lines[0]) if name))
    if not names:
        raise SyncError(f"{agents}: the Profiles: line names no Profile")
    for name in names:
        validate_profile(name, PROFILES_DIR, str(agents))
    return names


def render_global(home: Path, registry: Registry, check: bool) -> int:
    changed: list[str] = []
    for target, path in config_paths(home).items():
        if target == "codex":
            write(path, desired_codex(read_or_default(path, ""), registry, home), check, changed)
            continue
        mutate = partial(global_json, key=JSON_KEYS[target], target=target, registry=registry, home=home)
        render_json(path, JSON_KEYS[target], mutate, check, changed)
    return report(changed, check, [])


def render_project(home: Path, registry: Registry, start: Path, check: bool) -> int:
    agents = find_agents(start)
    root = agents.parent
    profiles = project_profiles(agents)
    changed: list[str] = []
    notes: list[str] = []
    wanted = {target: {} for target in TARGETS}
    for name, spec in registry.matching(profiles).items():
        for target in spec["targets"]:
            wanted[target][name] = spec
    scoped_names = {target: set() for target in TARGETS}
    for name, spec in registry.scoped_servers().items():
        for target in spec["targets"]:
            scoped_names[target].add(name)
    project_trusted = claude_trusted(home, root.resolve()) if wanted["claude-code"] else True
    for target in ("claude-code", "opencode"):
        mutate = partial(project_json, key=JSON_KEYS[target], target=target, wanted=wanted[target], scoped_names=scoped_names[target], home=home)
        render_json(root / PROJECT_FILES[target], JSON_KEYS[target], mutate, check, changed)
    codex_path = root / PROJECT_FILES["codex"]
    codex_text = project_codex(read_or_default(codex_path, ""), wanted["codex"], scoped_names["codex"], home, codex_path)
    if codex_path.exists() or codex_text:
        write(codex_path, codex_text, check, changed)
    render_claude_settings(root / CLAUDE_SETTINGS, list(wanted["claude-code"]), scoped_names["claude-code"], check, changed)
    rels = []
    if wanted["claude-code"]:
        rels += [PROJECT_FILES["claude-code"], CLAUDE_SETTINGS]
        if not project_trusted:
            notes.append(
                f"note: Claude Code starts the Project MCP servers in {root} only after that repository is trusted; "
                "open it in Claude Code and accept the trust prompt"
            )
    if wanted["opencode"]:
        rels.append(PROJECT_FILES["opencode"])
    if wanted["codex"]:
        rels.append(PROJECT_FILES["codex"])
        if not codex_trusted(home, root.resolve()):
            notes.append(
                f"note: Codex loads {root} only after it is trusted; add [projects.\"{root.resolve()}\"] "
                f"with trust_level = \"trusted\" to {config_paths(home)['codex']}"
            )
    git_exclude(root, rels, check, changed, notes)
    return report(changed, check, notes)


def report(changed: list[str], check: bool, notes: list[str]) -> int:
    for note in notes:
        print(note)
    if check:
        if changed:
            print("drift:")
            for path in changed:
                print(f"  {path}")
            return 1
        print("in sync")
        return 0
    for path in changed:
        print(f"wrote {path}")
    if not changed:
        print("in sync")
    return 0


def account_name() -> str:
    return getpass.getuser()


def op_candidates() -> list[str]:
    found = shutil.which("op")
    candidates = [os.path.abspath(found)] if found else []
    candidates.extend(
        [
            str(Path.home() / ".nix-profile" / "bin" / "op"),
            f"/etc/profiles/per-user/{account_name()}/bin/op",
            "/run/current-system/sw/bin/op",
            "/opt/homebrew/bin/op",
            "/usr/local/bin/op",
            "/home/linuxbrew/.linuxbrew/bin/op",
        ]
    )
    return candidates


def op_binary() -> str:
    for candidate in op_candidates():
        if candidate and Path(candidate).is_absolute() and Path(candidate).is_file():
            return candidate
    raise SyncError("the 1Password CLI (op) is not installed")


def launchctl_binary() -> str:
    for candidate in (shutil.which("launchctl"), "/bin/launchctl"):
        if candidate and Path(candidate).is_file():
            return candidate
    raise SyncError("launchctl is not available; launchd env vars need macOS")


def read_references(references: dict[str, str]) -> dict[str, str]:
    security = shutil.which("security") or "/usr/bin/security"
    result = subprocess.run([security, "find-generic-password", "-a", "Factory", "-s", "dev.factory.op-service-account", "-w"], capture_output=True, text=True, check=False)
    if result.returncode or not result.stdout.strip():
        raise SyncError("missing or inaccessible Keychain token for dev.factory.op-service-account")
    op_env = {**os.environ, "OP_SERVICE_ACCOUNT_TOKEN": result.stdout.rstrip("\n")}
    values = {}
    errors = []
    for env, reference in references.items():
        try:
            result = subprocess.run(
                [op_binary(), "read", "--no-newline", reference],
                env=op_env,
                capture_output=True,
                text=True,
                timeout=OP_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            errors.append(f"cannot read {env} ({reference}): timed out")
            continue
        if result.returncode != 0:
            errors.append(f"cannot read {env} ({reference}) from 1Password")
            continue
        if not result.stdout:
            errors.append(f"{env} ({reference}) is empty in 1Password")
            continue
        values[env] = result.stdout
    if errors:
        raise SyncError("\n".join(errors))
    return values


def set_env(references: dict[str, str]) -> None:
    values = read_references(references)
    launchctl = launchctl_binary()
    clean_env = dict(os.environ)
    clean_env.pop("OP_SERVICE_ACCOUNT_TOKEN", None)
    for env, value in values.items():
        applied = subprocess.run(
            [launchctl, "setenv", env, value], env=clean_env, capture_output=True, text=True, check=False
        )
        if applied.returncode != 0:
            raise SyncError(f"launchctl setenv {env} failed")
        print(f"mcp-sync: set {env}")


def check_env(references: dict[str, str]) -> None:
    launchctl = launchctl_binary()
    missing = []
    for env in references:
        result = subprocess.run([launchctl, "getenv", env], capture_output=True, text=True, check=False)
        if result.returncode != 0 or not result.stdout.strip():
            missing.append(env)
    if missing:
        raise SyncError(f"launchd is missing {', '.join(missing)}; run mise run bootstrap")
    print("mcp-sync: launchd has every secret")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="report drift without writing")
    parser.add_argument("--env", action="store_true", help="set the secret env vars in launchd")
    parser.add_argument("--check-references", action="store_true", help="check service account access to registry secrets")
    parser.add_argument("--project", type=Path, help="render the Project MCP configs for the repository at or above PATH")
    parser.add_argument("--home", type=Path, default=Path.home(), help="home directory to render into")
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY, help="registry to read")
    args = parser.parse_args(argv)
    if args.project is not None and (args.env or args.check_references):
        parser.error("--project cannot be combined with --env or --check-references")
    home = args.home.expanduser().resolve()
    try:
        registry = load_registry(args.registry)
        if args.check_references:
            read_references(secret_references(registry.servers))
            print("mcp-sync: registry references are readable")
            return 0
        if args.env:
            references = secret_references(registry.servers)
            if not references:
                print("mcp-sync: the registry has no secret references; nothing to set")
                return 0
            if args.check:
                check_env(references)
            else:
                set_env(references)
            return 0
        if args.project is not None:
            return render_project(home, registry, args.project.expanduser().resolve(), args.check)
        return render_global(home, registry, args.check)
    except SyncError as error:
        print(f"mcp-sync: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
