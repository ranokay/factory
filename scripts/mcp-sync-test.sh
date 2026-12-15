#!/bin/sh
set -eu

script_dir=$(CDPATH='' cd "$(dirname "$0")" && pwd)
root=$(CDPATH='' cd "$script_dir/.." && pwd)
base_path=$PATH
case_name=${MCP_SYNC_CASE:-all}

test_root=$(mktemp -d)
trap 'rm -rf "$test_root"' EXIT

fail() {
	printf 'mcp-sync-test: %s\n' "$*" >&2
	exit 1
}

expect_contains() {
	haystack=$1
	needle=$2
	case $haystack in
	*"$needle"*) ;;
	*) fail "expected '$needle' in: $haystack" ;;
	esac
}

expect_not_contains() {
	haystack=$1
	needle=$2
	case $haystack in
	*"$needle"*) fail "did not expect '$needle' in: $haystack" ;;
	esac
}

run_command() {
	if output=$("$@" 2>&1); then
		code=0
	else
		code=$?
	fi
}

claude_expected() {
	printf 'Bearer $%s' '{CONTEXT7_API_KEY}'
}

run_python() {
	run_command uv run --offline --no-project --no-config --python "$(mise which python)" python "$@"
}

json_value() {
	file=$1
	path=$2
	run_python -c 'import functools,json,sys; print(functools.reduce(lambda d,p: d[int(p)] if p.isdigit() else d[p], sys.argv[2].split("."), json.load(open(sys.argv[1]))))' "$file" "$path"
	[ "$code" -eq 0 ] || fail "cannot read $path from $file: $output"
	printf '%s\n' "$output"
}

write_config() {
	case $1 in
	claude) printf '%s\n' "$2" >"$home/.claude.json" ;;
	opencode) printf '%s\n' "$2" >"$home/.config/opencode/opencode.json" ;;
	codex) printf '%s\n' "$2" >"$home/.codex/config.toml" ;;
	*) fail "unknown config $1" ;;
	esac
}

setup_case() {
	case_dir=$test_root/$1
	home=$case_dir/home
	bin=$case_dir/bin
	log=$case_dir/stub.log
	mkdir -p "$home/.config/opencode" "$home/.codex" "$bin"
	home=$(CDPATH='' cd "$home" && pwd -P)
	export XDG_CONFIG_HOME="$home/.config"
	export CODEX_HOME="$home/.codex"
	: >"$log"
	export STUB_LOG="$log"
	PATH="$bin:$base_path"
}

file_mode() {
	run_python -c 'import os,sys; print(oct(os.stat(sys.argv[1]).st_mode & 0o777)[2:])' "$1"
	[ "$code" -eq 0 ] || fail "cannot read the mode of $1: $output"
	printf '%s\n' "$output"
}

run_sync() {
	run_command uv run --offline --no-project --no-config --python "$(mise which python)" python "$root/scripts/mcp-sync.py" --home "$home" "$@"
}

make_stubs() {
	mkdir -p "$bin"
	cat >"$bin/security" <<'STUB'
#!/bin/sh
[ "${KEYCHAIN_MISSING:-0}" = 0 ] || exit 1
printf 'fixture-service-token'
STUB
	cat >"$bin/op" <<'STUB'
#!/bin/sh
set -eu
printf 'op %s\n' "$*" >>"$STUB_LOG"
[ "${OP_SERVICE_ACCOUNT_TOKEN:-}" = fixture-service-token ] || exit 1
case "${OP_EMPTY_SECOND:-}:$*" in 1:*Second*) exit 0 ;; esac
if [ -n "${OP_FAIL:-}" ]; then
	printf 'op: account is locked\n' >&2
	exit 1
fi
printf 'dummy-value'
STUB
	cat >"$bin/launchctl" <<'STUB'
#!/bin/sh
set -eu
printf 'launchctl %s\n' "$*" >>"$STUB_LOG"
if [ "$1" = "getenv" ]; then
	if [ -n "${LAUNCHCTL_VALUE:-}" ]; then
		printf '%s\n' "$LAUNCHCTL_VALUE"
		exit 0
	fi
	exit 1
fi
exit 0
STUB
	chmod +x "$bin/op" "$bin/launchctl" "$bin/security"
}

backup_count() {
	find "$home" -name '*.backup-*' -type f | wc -l | tr -d ' '
}

assert_py() {
	message=$1
	script=$2
	shift 2
	run_python -c "$script" "$@"
	[ "$code" -eq 0 ] || fail "$message: $output"
}

run_project() {
	run_command uv run --offline --no-project --no-config --python "$(mise which python)" python "$root/scripts/mcp-sync.py" --home "$home" --project "$project" "$@"
}

setup_project() {
	project=$case_dir/repo
	mkdir -p "$project"
	git -C "$project" init -q
	printf '# repo\n\nProfiles: %s\n' "$1" >"$project/AGENTS.md"
	git -C "$project" add AGENTS.md
	git -C "$project" -c user.name=fixture -c user.email=fixture@invalid commit -q -m fixture
	project=$(CDPATH='' cd "$project" && pwd -P)
}

project_backups() {
	find "$project" -name '*.backup-*' -type f | wc -l | tr -d ' '
}

write_registry() {
	registry=$case_dir/registry.json
	printf '%s\n' "$1" >"$registry"
}

exclude_file() {
	exclude=$(git -C "$project" rev-parse --git-path info/exclude)
	case $exclude in
	/*) ;;
	*) exclude=$project/$exclude ;;
	esac
}

case_fresh() {
	setup_case fresh
	make_stubs
	write_config claude '{}'
	write_config opencode '{}'
	write_config codex ''
	run_sync
	[ "$code" -eq 0 ] || fail "render failed: $output"
	[ "$(json_value "$home/.claude.json" mcpServers.context7.headers.Authorization)" = "$(claude_expected)" ] || fail "the Claude header is not its env reference"
	[ "$(json_value "$home/.config/opencode/opencode.json" 'mcp.context7.headers.Authorization')" = 'Bearer {env:CONTEXT7_API_KEY}' ] || fail "the OpenCode header is not its env reference"
	grep -q '^\[mcp_servers.context7\]$' "$home/.codex/config.toml" || fail "Codex has no context7 table"
	grep -q '^bearer_token_env_var = "CONTEXT7_API_KEY"$' "$home/.codex/config.toml" || fail "Codex has no bearer token env var"
	grep -q '^ignore_default_excludes = true$' "$home/.codex/config.toml" || fail "Codex excludes registry secrets from shells"
	if grep -q OP_SERVICE_ACCOUNT_TOKEN "$home/.codex/config.toml"; then fail "service token leaked into config"; fi
	assert_py "a global render wrote a Profile-scoped server" '
import json,sys,tomllib
home=sys.argv[1]
assert "cua-driver" not in json.load(open(home+"/.claude.json"))["mcpServers"]
assert "cua-driver" not in json.load(open(home+"/.config/opencode/opencode.json"))["mcp"]
assert "cua-driver" not in tomllib.load(open(home+"/.codex/config.toml","rb"))["mcp_servers"]
' "$home"
	backups=$(backup_count)
	run_sync
	[ "$code" -eq 0 ] || fail "second render failed: $output"
	[ "$(backup_count)" = "$backups" ] || fail "an unchanged second render wrote a backup"
	run_sync --check
	[ "$code" -eq 0 ] || fail "the check reported drift after a render: $output"
	expect_contains "$output" "in sync"
	printf 'ok: a fresh render uses each harness env syntax and stays in sync\n'
}

case_drift() {
	setup_case drift
	make_stubs
	write_config claude '{}'
	run_sync
	[ "$code" -eq 0 ] || fail "render failed: $output"
	run_python -c 'import json,sys; p=sys.argv[1]; d=json.load(open(p)); d["mcpServers"]["context7"]["headers"]["Authorization"]="Bearer literal-value"; open(p, "w").write(json.dumps(d, indent=2) + "\n")' "$home/.claude.json"
	[ "$code" -eq 0 ] || fail "cannot drift the Claude config: $output"
	run_sync --check
	[ "$code" -ne 0 ] || fail "the check passed with a drifted Claude config"
	expect_contains "$output" "$home/.claude.json"
	run_sync
	[ "$code" -eq 0 ] || fail "render did not repair the drift: $output"
	run_sync --check
	[ "$code" -eq 0 ] || fail "the check still reports drift: $output"
	[ "$(json_value "$home/.claude.json" mcpServers.context7.headers.Authorization)" = "$(claude_expected)" ] || fail "the drift was not repaired"
	printf 'ok: the check names drift and the render repairs it\n'
}

case_retired() {
	setup_case retired
	make_stubs
	write_config claude '{"mcpServers":{"caveman":{"type":"stdio","command":"x","args":[],"env":{}},"cua":{"type":"stdio","command":"cua","args":["mcp"],"env":{}},"rea":{"type":"stdio","command":"rea","args":[],"env":{}},"keep":{"type":"stdio","command":"keep","args":[],"env":{}}}}'
	write_config opencode '{"mcp":{"caveman":{"type":"local","command":["x"],"enabled":true},"cua":{"type":"local","command":["cua","mcp"],"enabled":true},"rea":{"type":"local","command":["rea"],"enabled":true},"keep":{"type":"local","command":["keep"],"enabled":true}}}'
	write_config codex '[mcp_servers.caveman]
command = "x"

[mcp_servers.cua]
command = "cua"
args = ["mcp"]

[mcp_servers.rea]
command = "rea"

[mcp_servers.keep]
command = "keep"
'
	run_sync
	[ "$code" -eq 0 ] || fail "render failed: $output"
	assert_py "a retired server survived or an unmanaged one was dropped" '
import json,sys,tomllib
home=sys.argv[1]
for servers in (json.load(open(home+"/.claude.json"))["mcpServers"], json.load(open(home+"/.config/opencode/opencode.json"))["mcp"], tomllib.load(open(home+"/.codex/config.toml","rb"))["mcp_servers"]):
	assert not {"caveman","cua","rea"} & set(servers), servers
	assert "keep" in servers, servers
' "$home"
	run_sync --check
	[ "$code" -eq 0 ] || fail "the check reported drift after removing a retired server: $output"
	printf 'ok: retired servers are removed and an unmanaged one survives\n'
}

case_absent() {
	setup_case absent
	make_stubs
	rm -rf "$home/.config/opencode" "$home/.codex"
	[ ! -e "$home/.claude.json" ] || fail "the fixture home already has a Claude config"
	[ ! -e "$home/.config/opencode/opencode.json" ] || fail "the fixture home already has an OpenCode config"
	[ ! -e "$home/.codex/config.toml" ] || fail "the fixture home already has a Codex config"
	run_sync --check
	[ "$code" -ne 0 ] || fail "the check passed without configs: $output"
	expect_contains "$output" "$home/.claude.json"
	expect_contains "$output" "$home/.config/opencode/opencode.json"
	expect_contains "$output" "$home/.codex/config.toml"
	run_sync
	[ "$code" -eq 0 ] || fail "render failed without configs: $output"
	[ -f "$home/.claude.json" ] || fail "the render did not create the Claude config"
	[ -f "$home/.config/opencode/opencode.json" ] || fail "the render did not create the OpenCode config"
	[ -f "$home/.codex/config.toml" ] || fail "the render did not create the Codex config"
	[ "$(file_mode "$home/.claude.json")" = 600 ] || fail "the created Claude config is not 600"
	[ "$(file_mode "$home/.config/opencode/opencode.json")" = 600 ] || fail "the created OpenCode config is not 600"
	[ "$(file_mode "$home/.codex/config.toml")" = 600 ] || fail "the created Codex config is not 600"
	[ "$(json_value "$home/.claude.json" mcpServers.context7.headers.Authorization)" = "$(claude_expected)" ] || fail "the created Claude header is not its env reference"
	[ "$(json_value "$home/.config/opencode/opencode.json" 'mcp.context7.headers.Authorization')" = 'Bearer {env:CONTEXT7_API_KEY}' ] || fail "the created OpenCode header is not its env reference"
	grep -q '^\[mcp_servers.context7\]$' "$home/.codex/config.toml" || fail "the created Codex config has no context7 table"
	grep -q '^bearer_token_env_var = "CONTEXT7_API_KEY"$' "$home/.codex/config.toml" || fail "the created Codex config has no bearer token env var"
	run_python -c 'import json,sys; d=json.load(open(sys.argv[1])); assert list(d)==["mcpServers"] and sorted(d["mcpServers"])==["context7"], d' "$home/.claude.json"
	[ "$code" -eq 0 ] || fail "the created Claude config is not minimal: $output"
	run_python -c 'import json,sys; d=json.load(open(sys.argv[1])); assert list(d)==["mcp"] and sorted(d["mcp"])==["context7"], d' "$home/.config/opencode/opencode.json"
	[ "$code" -eq 0 ] || fail "the created OpenCode config is not minimal: $output"
	run_python -c 'import sys,tomllib; c=tomllib.load(open(sys.argv[1],"rb")); assert sorted(c["mcp_servers"])==["context7"] and c["shell_environment_policy"]["ignore_default_excludes"] is True, c' "$home/.codex/config.toml"
	[ "$code" -eq 0 ] || fail "the created Codex config does not parse or is not minimal: $output"
	run_python -c 'import sys; assert open(sys.argv[1]).read().startswith("[shell_environment_policy]\n")' "$home/.codex/config.toml"
	[ "$code" -eq 0 ] || fail "the created Codex config starts with a blank line: $output"
	[ "$(backup_count)" = 0 ] || fail "the render backed up a config it created"
	run_sync --check
	[ "$code" -eq 0 ] || fail "the check reported drift after creating the configs: $output"
	expect_contains "$output" "in sync"
	printf 'ok: an absent harness config is created with the registry servers\n'
}

case_dangling() {
	setup_case dangling
	make_stubs
	ln -s "$case_dir/missing-claude.json" "$home/.claude.json"
	run_sync
	[ "$code" -ne 0 ] || fail "the render replaced a dangling symlink"
	expect_contains "$output" "$home/.claude.json"
	expect_contains "$output" "does not resolve to a file"
	[ -L "$home/.claude.json" ] || fail "the render replaced the dangling symlink with a file"
	[ ! -e "$home/.config/opencode/opencode.json" ] || fail "the failed render wrote the OpenCode config"
	[ ! -e "$home/.codex/config.toml" ] || fail "the failed render wrote the Codex config"
	run_sync --check
	[ "$code" -ne 0 ] || fail "the check passed with a dangling config symlink"
	printf 'ok: a dangling config symlink fails loudly and is left in place\n'
}

case_symlink() {
	setup_case symlink
	make_stubs
	mkdir -p "$case_dir/dotfiles"
	printf '{"numStartups":7}\n' >"$case_dir/dotfiles/claude.json"
	chmod 640 "$case_dir/dotfiles/claude.json"
	ln -s "$case_dir/dotfiles/claude.json" "$home/.claude.json"
	run_sync
	[ "$code" -eq 0 ] || fail "render failed through a config symlink: $output"
	[ -L "$home/.claude.json" ] || fail "the render replaced the config symlink"
	[ "$(json_value "$home/.claude.json" numStartups)" = 7 ] || fail "the render dropped the symlink target's key"
	[ "$(json_value "$home/.claude.json" mcpServers.context7.headers.Authorization)" = "$(claude_expected)" ] || fail "the render did not update the symlink target"
	[ "$(file_mode "$home/.claude.json")" = 640 ] || fail "the render changed the symlink target's mode"
	backup=$(find "$home" -maxdepth 1 -name '.claude.json.backup-*' | head -n 1)
	[ -n "$backup" ] || fail "the render did not back up the symlink target"
	run_python -c 'import json,sys; assert json.load(open(sys.argv[1]))["numStartups"] == 7' "$backup"
	[ "$code" -eq 0 ] || fail "the symlink backup has no target content: $output"
	run_sync --check
	[ "$code" -eq 0 ] || fail "the check reported drift after rendering through a symlink: $output"
	printf 'ok: a config symlink is followed and kept\n'
}

case_preserve() {
	setup_case preserve
	make_stubs
	write_config claude '{"numStartups":7,"mcpServers":{"keep":{"type":"stdio","command":"keep","args":[],"env":{}}}}'
	write_config opencode '{"theme":"dark","mcp":{"keep":{"type":"local","command":["keep"],"enabled":true}}}'
	run_sync
	[ "$code" -eq 0 ] || fail "render failed: $output"
	[ "$(json_value "$home/.claude.json" numStartups)" = 7 ] || fail "the render dropped an unmanaged Claude key"
	[ "$(json_value "$home/.config/opencode/opencode.json" theme)" = dark ] || fail "the render dropped an unmanaged OpenCode key"
	[ "$(json_value "$home/.claude.json" mcpServers.keep.command)" = keep ] || fail "the render dropped an unmanaged Claude server"
	[ "$(json_value "$home/.config/opencode/opencode.json" 'mcp.keep.command.0')" = keep ] || fail "the render dropped an unmanaged OpenCode server"
	run_python -c 'import json,sys; p=sys.argv[1]; d=json.load(open(p)); d["numStartups"]=99; open(p,"w").write(json.dumps(d,indent=2)+"\n")' "$home/.claude.json"
	[ "$code" -eq 0 ] || fail "cannot churn an unrelated key: $output"
	run_sync --check
	[ "$code" -eq 0 ] || fail "unrelated churn was reported as drift: $output"
	run_sync
	[ "$code" -eq 0 ] || fail "render failed after unrelated churn: $output"
	[ "$(json_value "$home/.claude.json" numStartups)" = 99 ] || fail "the render overwrote an unrelated key"
	printf 'ok: keys and servers outside the registry survive\n'
}

case_backup() {
	setup_case backup
	make_stubs
	write_config claude '{"numStartups":7,"mcpServers":{}}'
	chmod 600 "$home/.claude.json"
	run_sync
	[ "$code" -eq 0 ] || fail "render failed: $output"
	backup=$(find "$home" -maxdepth 1 -name '.claude.json.backup-*' -type f | head -n 1)
	[ -n "$backup" ] || fail "the render did not back up the Claude config"
	run_python -c 'import json,sys; assert json.load(open(sys.argv[1]))["numStartups"] == 7' "$backup"
	[ "$(file_mode "$home/.claude.json")" = 600 ] || fail "the render changed the Claude config mode"
	before=$(backup_count)
	run_sync
	[ "$(backup_count)" = "$before" ] || fail "an unchanged render wrote another backup"
	printf 'ok: a rewritten config is backed up and keeps its mode\n'
}

case_env() {
	setup_case env
	make_stubs
	write_config claude '{}'
	run_sync --env
	[ "$code" -eq 0 ] || fail "setting the env failed: $output"
	expect_not_contains "$output" "dummy-value"
	grep -q 'launchctl setenv CONTEXT7_API_KEY dummy-value' "$log" || fail "launchctl did not receive the secret"
	grep -q 'op read --no-newline op://factory/Context7 API/credential' "$log" || fail "op was not asked for the registry reference"
	if grep -q 'fixture-service-token\|OP_SERVICE_ACCOUNT_TOKEN' "$log"; then fail "service token leaked"; fi
	printf 'ok: the env mode reads the reference and sets only the name in output\n'
}

case_nix_op() {
	setup_case nix-op
	make_stubs
	rm "$bin/op"
	write_config claude '{}'
	mkdir -p "$home/.nix-profile/bin"
	cat >"$home/.nix-profile/bin/op" <<'STUB'
#!/bin/sh
set -eu
printf 'op %s\n' "$*" >>"$STUB_LOG"
[ "${OP_SERVICE_ACCOUNT_TOKEN:-}" = fixture-service-token ] || exit 1
printf 'dummy-value'
STUB
	chmod +x "$home/.nix-profile/bin/op"
	run_command env HOME="$home" PATH="$bin:/usr/bin:/bin" "$(mise which python)" "$root/scripts/mcp-sync.py" --home "$home" --env
	[ "$code" -eq 0 ] || fail "setting the env failed with a Nix-only op: $output"
	grep -q 'op read --no-newline op://factory/Context7 API/credential' "$log" || fail "the Nix op was not asked for the registry reference"
	grep -q 'launchctl setenv CONTEXT7_API_KEY dummy-value' "$log" || fail "the Nix op did not set the launchd variable"
	run_python - "$root/scripts/mcp-sync.py" <<'PY'
import importlib.util
import os
import sys
from pathlib import Path

os.environ["LOGNAME"] = "nix-fixture"
os.environ["USER"] = "nix-fixture"
os.environ["PATH"] = "/usr/bin:/bin"
spec = importlib.util.spec_from_file_location("mcp_sync", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
candidates = module.op_candidates()
nix = [
	"/etc/profiles/per-user/nix-fixture/bin/op",
	"/run/current-system/sw/bin/op",
	str(Path.home() / ".nix-profile/bin/op"),
]
for candidate in nix:
	assert candidate in candidates, candidates
	assert candidates.index(candidate) < candidates.index("/opt/homebrew/bin/op"), candidates
assert all(Path(candidate).is_absolute() for candidate in candidates), candidates
PY
	[ "$code" -eq 0 ] || fail "op candidates drop a Nix path or the environment user: $output"
	mkdir -p "$case_dir/tools"
	printf '#!/bin/sh\nexit 1\n' >"$case_dir/tools/op"
	chmod +x "$case_dir/tools/op"
	run_command env HOME="$home" PATH="tools:/usr/bin:/bin" "$(mise which python)" -c 'import importlib.util, os, sys; os.chdir(sys.argv[2]); spec = importlib.util.spec_from_file_location("mcp_sync", sys.argv[1]); module = importlib.util.module_from_spec(spec); sys.modules[spec.name] = module; spec.loader.exec_module(module); assert os.path.join(os.getcwd(), "tools/op") in module.op_candidates(), module.op_candidates()' "$root/scripts/mcp-sync.py" "$case_dir"
	[ "$code" -eq 0 ] || fail "a relative PATH entry was discarded: $output"
	printf 'ok: the env mode finds op in the Nix paths with a bare PATH\n'
}

case_env_fail() {
	setup_case env-fail
	make_stubs
	write_config claude '{}'
	export OP_FAIL=1
	run_sync --env
	[ "$code" -ne 0 ] || fail "the env mode passed while op failed"
	expect_contains "$output" "CONTEXT7_API_KEY"
	expect_not_contains "$output" "dummy-value"
	if grep -q 'setenv' "$log"; then fail "launchctl was called after op failed"; fi
	printf 'ok: an unreadable reference fails loudly and sets nothing\n'
}

case_reference_check() {
	setup_case reference-check
	make_stubs
	KEYCHAIN_MISSING=1 run_sync --check-references
	[ "$code" -ne 0 ] || fail "missing Keychain token passed"
	expect_contains "$output" "missing or inaccessible Keychain token"
	OP_FAIL=1 run_sync --check-references
	[ "$code" -ne 0 ] || fail "unreadable item passed"
	expect_contains "$output" "op://factory/Context7 API/credential"
	expect_not_contains "$output" "fixture-service-token"
	registry=$case_dir/two.json
	printf '%s\n' '{"servers":{"a":{"transport":"http","url":"https://example.invalid","targets":["codex"],"headers":{"one":{"env":"FIRST_KEY","reference":"op://factory/First/credential"},"two":{"env":"SECOND_KEY","reference":"op://factory/Second/credential"}}}}}' >"$registry"
	OP_FAIL=1 OP_EMPTY_SECOND=1 run_sync --check-references --registry "$registry"
	[ "$code" -ne 0 ] || fail "unreadable items passed"
	expect_contains "$output" "FIRST_KEY (op://factory/First/credential)"
	expect_contains "$output" "SECOND_KEY (op://factory/Second/credential)"
	expect_contains "$output" "is empty in 1Password"
	grep -q 'op read --no-newline op://factory/Second/credential' "$log" || fail "second reference was not attempted"
	printf 'ok: reference checks name missing tokens and unreadable items\n'
}

case_policy_conflict() {
	setup_case policy-conflict
	write_config codex '[shell_environment_policy]
include_only = ["PATH"]'
	run_sync --check
	[ "$code" -ne 0 ] || fail "a conflicting include_only passed"
	expect_contains "$output" "CONTEXT7_API_KEY"
	write_config codex '[shell_environment_policy]
include_only = ["CONTEXT[7]_API_KEY"]'
	run_sync --check
	[ "$code" -ne 0 ] || fail "a bracket expression was treated as a Codex wildcard"
	expect_contains "$output" "CONTEXT7_API_KEY"
	write_config codex '[shell_environment_policy]
exclude = ["*KEY*"]'
	run_sync
	[ "$code" -ne 0 ] || fail "a conflicting exclusion passed"
	expect_contains "$output" "CONTEXT7_API_KEY"
	write_config codex '[shell_environment_policy]
inherit = "none"'
	run_sync
	[ "$code" -ne 0 ] || fail "inherit none passed"
	expect_contains "$output" "CONTEXT7_API_KEY"
	write_config codex '[shell_environment_policy.filters]
"*KEY*" = "exclude"'
	run_sync
	[ "$code" -ne 0 ] || fail "a conflicting keyed exclusion passed"
	expect_contains "$output" "CONTEXT7_API_KEY"
	write_config codex '[shell_environment_policy.filters]
PATH = "include"'
	run_sync
	[ "$code" -ne 0 ] || fail "a conflicting keyed include passed"
	expect_contains "$output" "CONTEXT7_API_KEY"
	write_config codex '[shell_environment_policy]
include_only = ["context7_api_key"]'
	run_sync
	[ "$code" -eq 0 ] || fail "a case-insensitive Codex match was rejected: $output"
	printf 'ok: conflicting Codex policies name blocked registry variables\n'
}

case_env_check() {
	setup_case env-check
	make_stubs
	write_config claude '{}'
	export LAUNCHCTL_VALUE=value
	run_sync --env --check
	[ "$code" -eq 0 ] || fail "the env check failed with launchd set: $output"
	expect_contains "$output" "launchd has every secret"
	LAUNCHCTL_VALUE='' run_sync --env --check
	[ "$code" -ne 0 ] || fail "the env check passed with launchd unset"
	expect_contains "$output" "CONTEXT7_API_KEY"
	printf 'ok: the env check reports a missing launchd variable\n'
}

case_literal_header() {
	setup_case literal-header
	make_stubs
	write_config claude '{}'
	registry=$case_dir/registry.json
	printf '{"servers":{"bad":{"transport":"http","url":"https://example.invalid/mcp","headers":{"Authorization":"Bearer literal-value"},"targets":["claude-code"]}}}\n' >"$registry"
	run_sync --check --registry "$registry"
	[ "$code" -ne 0 ] || fail "a literal header was accepted"
	expect_contains "$output" "must be an object with env and reference"
	printf 'ok: a literal registry header is refused\n'
}

case_no_references() {
	setup_case no-references
	registry=$case_dir/registry.json
	printf '{"servers":{"local":{"transport":"stdio","command":"cua","targets":["claude-code"]}}}\n' >"$registry"
	run_sync --env --registry "$registry"
	[ "$code" -eq 0 ] || fail "the env mode failed without secret references: $output"
	expect_contains "$output" "nothing to set"
	printf 'ok: a registry without secret references is a no-op\n'
}

case_malformed() {
	setup_case malformed
	make_stubs
	write_config claude 'not json'
	run_sync --check
	[ "$code" -ne 0 ] || fail "the check passed on a malformed config"
	expect_contains "$output" "$home/.claude.json"
	expect_not_contains "$output" "Traceback"
	write_config claude 'null'
	run_sync --check
	[ "$code" -ne 0 ] || fail "the check passed on a null config"
	expect_contains "$output" "$home/.claude.json"
	expect_contains "$output" "expected a JSON object"
	expect_not_contains "$output" "Traceback"
	write_config claude '{"mcpServers": []}'
	run_sync --check
	[ "$code" -ne 0 ] || fail "the check passed on a list-valued mcpServers"
	expect_contains "$output" "$home/.claude.json"
	expect_contains "$output" "must be an object"
	expect_not_contains "$output" "Traceback"
	write_config claude '{"mcpServers": null}'
	run_sync --check
	[ "$code" -ne 0 ] || fail "the check passed on a null mcpServers"
	expect_contains "$output" "$home/.claude.json: mcpServers must be an object"
	expect_not_contains "$output" "Traceback"
	printf 'not json\n' >"$case_dir/registry.json"
	run_sync --check --registry "$case_dir/registry.json"
	[ "$code" -ne 0 ] || fail "the check passed on a malformed registry"
	expect_contains "$output" "$case_dir/registry.json"
	expect_not_contains "$output" "Traceback"
	printf 'ok: malformed configs and registries are named errors, not tracebacks\n'
}

case_migrate_match() {
	setup_case migrate-match
	make_stubs
	write_config claude "{\"mcpServers\":{\"cua-driver\":{\"type\":\"stdio\",\"command\":\"$home/.local/bin/cua-driver\",\"args\":[\"mcp\"],\"env\":{}}}}"
	write_config opencode "{\"mcp\":{\"cua-driver\":{\"type\":\"local\",\"command\":[\"$home/.local/bin/cua-driver\",\"mcp\"],\"enabled\":true}}}"
	write_config codex "[mcp_servers.cua-driver]
command = \"$home/.local/bin/cua-driver\"
args = [\"mcp\"]
"
	run_sync
	[ "$code" -eq 0 ] || fail "render failed: $output"
	assert_py "the Factory's previous global cua-driver entry survived the migration" '
import json,sys,tomllib
home=sys.argv[1]
assert "cua-driver" not in json.load(open(home+"/.claude.json"))["mcpServers"]
assert "cua-driver" not in json.load(open(home+"/.config/opencode/opencode.json"))["mcp"]
codex=tomllib.load(open(home+"/.codex/config.toml","rb"))["mcp_servers"]
assert "cua-driver" not in codex and sorted(codex)==["context7"], codex
' "$home"
	run_sync --check
	[ "$code" -eq 0 ] || fail "the check reported drift after the migration: $output"
	printf 'ok: the migrated global cua-driver entry is removed in each harness form\n'
}

case_migrate_foreign() {
	setup_case migrate-foreign
	make_stubs
	write_config claude '{"mcpServers":{"cua-driver":{"type":"stdio","command":"/opt/cua-driver/bin/cua-driver","args":["mcp"],"env":{}}}}'
	write_config opencode '{"mcp":{"cua-driver":{"type":"local","command":["/opt/cua-driver/bin/cua-driver","mcp"],"enabled":true}}}'
	write_config codex '[mcp_servers.cua-driver]
command = "/opt/cua-driver/bin/cua-driver"
args = ["mcp"]
'
	run_sync
	[ "$code" -eq 0 ] || fail "render failed: $output"
	assert_py "a foreign cua-driver entry was removed by the migration" '
import json,sys,tomllib
home=sys.argv[1]
assert json.load(open(home+"/.claude.json"))["mcpServers"]["cua-driver"]["command"]=="/opt/cua-driver/bin/cua-driver"
assert json.load(open(home+"/.config/opencode/opencode.json"))["mcp"]["cua-driver"]["command"][0]=="/opt/cua-driver/bin/cua-driver"
assert tomllib.load(open(home+"/.codex/config.toml","rb"))["mcp_servers"]["cua-driver"]["command"]=="/opt/cua-driver/bin/cua-driver"
' "$home"
	run_sync --check
	[ "$code" -eq 0 ] || fail "a foreign entry is reported as drift: $output"
	printf 'ok: a foreign cua-driver entry is not matched by the migration\n'
}

case_scope_invalid() {
	setup_case scope-invalid
	make_stubs
	write_registry '{"servers":{"a":{"transport":"http","url":"https://example.invalid/mcp","targets":["codex"],"profiles":["nope"]}}}'
	run_sync --check --registry "$registry"
	[ "$code" -ne 0 ] || fail "an unknown Profile passed"
	expect_contains "$output" "unknown Profile nope"
	write_registry '{"servers":{"a":{"transport":"http","url":"https://example.invalid/mcp","targets":["codex"],"profiles":[]}}}'
	run_sync --check --registry "$registry"
	[ "$code" -ne 0 ] || fail "an empty profiles list passed"
	expect_contains "$output" "profiles must be a non-empty list"
	write_registry '{"servers":{"a":{"transport":"http","url":"https://example.invalid/mcp","targets":["codex"],"profiles":["apple","apple"]}}}'
	run_sync --check --registry "$registry"
	[ "$code" -ne 0 ] || fail "a duplicate Profile passed"
	expect_contains "$output" "lists a Profile twice"
	write_registry '{"servers":{"a":{"transport":"http","url":"https://example.invalid/mcp","targets":["codex"],"profiles":["../profiles"]}}}'
	run_sync --check --registry "$registry"
	[ "$code" -ne 0 ] || fail "a path-like Profile passed"
	expect_contains "$output" "unknown Profile ../profiles"
	write_registry '{"servers":{"a":{"transport":"stdio","command":"x","targets":["codex"]}},"migrated":{"a":{"transport":"stdio","command":"x","targets":["codex"]}}}'
	run_sync --check --registry "$registry"
	[ "$code" -ne 0 ] || fail "a migration of a global server passed"
	expect_contains "$output" "must be a Profile-scoped server"
	write_registry '{"servers":{"b":{"transport":"stdio","command":"x","targets":["codex"],"profiles":["apple"]}},"retired":["a"],"migrated":{"a":{"transport":"stdio","command":"x","targets":["codex"]}}}'
	run_sync --check --registry "$registry"
	[ "$code" -ne 0 ] || fail "a server both retired and migrated passed"
	expect_contains "$output" "both retired and migrated"
	expect_not_contains "$output" "Traceback"
	printf 'ok: ambiguous or unknown scopes are named errors\n'
}

case_project_apple() {
	setup_case project-apple
	make_stubs
	write_config claude '{"numStartups":7}'
	cp "$home/.claude.json" "$case_dir/claude-before.json"
	setup_project apple
	run_project
	[ "$code" -eq 0 ] || fail "the project render failed: $output"
	expect_contains "$output" 'note: Codex loads'
	expect_contains "$output" 'note: Claude Code starts the Project MCP servers'
	cmp -s "$home/.claude.json" "$case_dir/claude-before.json" || fail "a project render changed the user Claude config"
	assert_py "the apple project configs do not hold only cua-driver" '
import json,sys,tomllib
root,home=sys.argv[1],sys.argv[2]
claude=json.load(open(root+"/.mcp.json"))["mcpServers"]
assert claude=={"cua-driver":{"type":"stdio","command":home+"/.local/bin/cua-driver","args":["mcp"],"env":{}}}, claude
opencode=json.load(open(root+"/opencode.json"))["mcp"]
assert opencode=={"cua-driver":{"type":"local","command":[home+"/.local/bin/cua-driver","mcp"],"enabled":True}}, opencode
codex=tomllib.load(open(root+"/.codex/config.toml","rb"))["mcp_servers"]
assert codex=={"cua-driver":{"command":home+"/.local/bin/cua-driver","args":["mcp"]}}, codex
settings=json.load(open(root+"/.claude/settings.local.json"))
assert settings=={"enabledMcpjsonServers":["cua-driver"]}, settings
user=json.load(open(home+"/.claude.json"))
assert "projects" not in user and "cua-driver" not in user.get("mcpServers",{}), user
' "$project" "$home"
	[ "$code" -eq 0 ] || fail "$output"
	exclude_file
	for rel in /.mcp.json /opencode.json /.codex/config.toml /.claude/settings.local.json; do
		grep -qxF "$rel" "$exclude" || fail "the local exclude file has no $rel: $exclude"
	done
	status=$(git -C "$project" status --porcelain --untracked-files=all)
	expect_not_contains "$status" ".mcp.json"
	expect_not_contains "$status" "opencode.json"
	expect_not_contains "$status" ".codex"
	expect_not_contains "$status" ".claude"
	[ ! -e "$project/.gitignore" ] || fail "the render created a tracked .gitignore"
	backups=$(project_backups)
	run_project
	[ "$code" -eq 0 ] || fail "second project render failed: $output"
	expect_contains "$output" "in sync"
	[ "$(project_backups)" = "$backups" ] || fail "an unchanged project render wrote a backup"
	cmp -s "$home/.claude.json" "$case_dir/claude-before.json" || fail "a second project render changed the user Claude config"
	run_project --check
	[ "$code" -eq 0 ] || fail "the project check reports drift after a render: $output"
	expect_contains "$output" 'note: Codex loads'
	printf '[projects."%s"]\ntrust_level = "trusted"\n' "$project" >"$home/.codex/config.toml"
	run_project --check
	[ "$code" -eq 0 ] || fail "a trusted Codex project reports drift: $output"
	expect_not_contains "$output" 'note: Codex loads'
	printf '{"numStartups":7,"projects":{"%s":{"hasTrustDialogAccepted":true}}}\n' "$project" >"$home/.claude.json"
	run_project --check
	[ "$code" -eq 0 ] || fail "a trusted Claude project reports drift: $output"
	expect_not_contains "$output" 'note: Claude Code starts'
	printf '{"projects":[]}\n' >"$home/.claude.json"
	run_project --check
	[ "$code" -ne 0 ] || fail "a malformed projects value passed the trust check"
	expect_contains "$output" "projects must be an object"
	expect_not_contains "$output" "Traceback"
	printf '{"projects":{"%s":"x"}}\n' "$project" >"$home/.claude.json"
	cp "$home/.claude.json" "$case_dir/malformed-claude.json"
	rm -f "$project/.mcp.json" "$project/opencode.json" "$project/.codex/config.toml" "$project/.claude/settings.local.json"
	run_project
	[ "$code" -ne 0 ] || fail "a malformed project entry passed the trust check"
	expect_contains "$output" "projects entry for $project must be an object"
	expect_not_contains "$output" "Traceback"
	for rel in .mcp.json opencode.json .codex/config.toml .claude/settings.local.json; do
		[ ! -e "$project/$rel" ] || fail "a failed render wrote $rel before the trust read"
	done
	cmp -s "$home/.claude.json" "$case_dir/malformed-claude.json" || fail "a failed render changed the user Claude config"
	printf 'ok: an apple project gets cua-driver in every native config, approved and excluded; trust is reported, never written\n'
}

case_project_universal() {
	setup_case project-universal
	make_stubs
	setup_project universal
	run_project --check
	[ "$code" -eq 0 ] || fail "a universal project is out of sync: $output"
	run_project
	[ "$code" -eq 0 ] || fail "the universal render failed: $output"
	for rel in .mcp.json opencode.json .codex/config.toml .claude/settings.local.json; do
		[ ! -e "$project/$rel" ] || fail "a universal project got $rel"
	done
	assert_py "a universal project was trusted or given a scoped server" '
import json,os,sys
root,home=sys.argv[1],sys.argv[2]
user=json.load(open(home+"/.claude.json")) if os.path.exists(home+"/.claude.json") else {}
assert root not in user.get("projects",{}), user
' "$project" "$home"
	[ "$code" -eq 0 ] || fail "$output"
	setup_project apple
	run_project
	[ "$code" -eq 0 ] || fail "the apple render failed: $output"
	printf '# repo\n\nProfiles: universal\n' >"$project/AGENTS.md"
	run_project
	[ "$code" -eq 0 ] || fail "the render after leaving apple failed: $output"
	assert_py "leaving the apple Profile kept its scoped server" '
import json,sys
root=sys.argv[1]
assert "cua-driver" not in json.load(open(root+"/.mcp.json"))["mcpServers"]
assert "enabledMcpjsonServers" not in json.load(open(root+"/.claude/settings.local.json"))
' "$project"
	printf 'ok: a universal project gets no scoped server and leaving apple removes it\n'
}

case_project_drift() {
	setup_case project-drift
	make_stubs
	setup_project apple
	run_project
	[ "$code" -eq 0 ] || fail "the render failed: $output"
	printf '{}\n' >"$project/.claude/settings.local.json"
	run_project --check
	[ "$code" -ne 0 ] || fail "the check passed with the approval state removed"
	expect_contains "$output" "$project/.claude/settings.local.json"
	run_project
	[ "$code" -eq 0 ] || fail "the render did not repair the approval state: $output"
	[ -n "$(find "$project" -name '*.backup-*' -type f | head -n 1)" ] || fail "the repair wrote no backup to test against"
	status=$(git -C "$project" status --porcelain --untracked-files=all)
	[ -z "$status" ] || fail "a repair left the git status dirty: $status"
	run_project --check
	[ "$code" -eq 0 ] || fail "the check still reports drift: $output"
	exclude_file
	grep -vxF /.mcp.json "$exclude" >"$exclude.tmp" && mv "$exclude.tmp" "$exclude"
	run_project --check
	[ "$code" -ne 0 ] || fail "the check passed with a missing exclude line"
	expect_contains "$output" "$exclude"
	run_project
	[ "$code" -eq 0 ] || fail "the render did not restore the exclude line: $output"
	grep -qxF /.mcp.json "$exclude" || fail "the exclude line was not restored"
	grep -vxF '/.mcp.json.backup-*' "$exclude" >"$exclude.tmp" && mv "$exclude.tmp" "$exclude"
	run_project --check
	[ "$code" -ne 0 ] || fail "the check passed with a missing backup exclude line"
	expect_contains "$output" "$exclude"
	run_project
	[ "$code" -eq 0 ] || fail "the render did not restore the backup exclude line: $output"
	printf 'ok: the project check reports a missing approval or exclude and the render repairs it\n'
}

case_project_exclude() {
	setup_case project-exclude
	make_stubs
	setup_project apple
	printf 'opencode.json\n' >"$project/.gitignore"
	printf 'opencode.json\n' >"$case_dir/expected-gitignore"
	run_project
	[ "$code" -eq 0 ] || fail "the render failed: $output"
	exclude_file
	if grep -qxF /opencode.json "$exclude"; then fail "an already ignored path was added to the exclude file"; fi
	grep -qxF /.mcp.json "$exclude" || fail "an unignored path was not excluded"
	grep -qxF '/opencode.json.backup-*' "$exclude" || fail "the backup of an already ignored config was not excluded"
	printf '{}\n' >"$project/opencode.json.backup-test"
	printf '{}\n' >"$project/.mcp.json.backup-test"
	git -C "$project" check-ignore -q opencode.json.backup-test || fail "Git does not ignore a real backup of an ignored config"
	git -C "$project" check-ignore -q .mcp.json.backup-test || fail "Git does not ignore a real backup of an excluded config"
	cmp -s "$project/.gitignore" "$case_dir/expected-gitignore" || fail "the render edited the tracked .gitignore"
	plain=$case_dir/plain
	mkdir -p "$plain"
	printf 'Profiles: apple\n' >"$plain/AGENTS.md"
	plain=$(CDPATH='' cd "$plain" && pwd -P)
	project=$plain
	run_project
	[ "$code" -eq 0 ] || fail "a non-Git project failed to render: $output"
	expect_contains "$output" "is not a Git repository"
	[ -f "$plain/.mcp.json" ] || fail "a non-Git project got no .mcp.json"
	printf 'ok: the Project MCP configs are excluded locally, never edited in a tracked .gitignore\n'
}

case_project_no_profiles() {
	setup_case project-no-profiles
	make_stubs
	setup_project apple
	project=$case_dir/bare
	mkdir -p "$project"
	run_project
	[ "$code" -ne 0 ] || fail "a project with no AGENTS.md rendered"
	expect_contains "$output" "no AGENTS.md"
	printf '# repo\n' >"$project/AGENTS.md"
	run_project
	[ "$code" -ne 0 ] || fail "a project with no Profiles line rendered"
	expect_contains "$output" "found 0"
	printf '%s\n' "\`\`\`md" "Profiles: apple" "\`\`\`" >"$project/AGENTS.md"
	run_project
	[ "$code" -ne 0 ] || fail "a fenced example counted as the Profiles line"
	expect_contains "$output" "found 0"
	printf 'Profiles: apple\nProfiles: universal\n' >"$project/AGENTS.md"
	run_project
	[ "$code" -ne 0 ] || fail "two Profiles lines rendered"
	expect_contains "$output" "found 2"
	printf 'Profiles: nope\n' >"$project/AGENTS.md"
	run_project
	[ "$code" -ne 0 ] || fail "an unknown Profile rendered"
	expect_contains "$output" "unknown Profile nope"
	expect_not_contains "$output" "Traceback"
	printf 'ok: a project without one clear Profiles line or a known Profile is a named error\n'
}

case_project_unmanaged() {
	setup_case project-unmanaged
	make_stubs
	setup_project apple
	mkdir -p "$project/.codex" "$project/.claude"
	printf '{"mcpServers":{"keep":{"type":"stdio","command":"keep","args":[],"env":{}}}}\n' >"$project/.mcp.json"
	printf '{"theme":"dark","mcp":{"keep":{"type":"local","command":["keep"],"enabled":true}}}\n' >"$project/opencode.json"
	printf '[mcp_servers.keep]\ncommand = "keep"\n' >"$project/.codex/config.toml"
	printf '{"permissions":{"allow":["Bash(ls)"]},"enabledMcpjsonServers":["keep"]}\n' >"$project/.claude/settings.local.json"
	run_project
	[ "$code" -eq 0 ] || fail "the render failed: $output"
	assert_py "a project render dropped an unmanaged entry or setting" '
import json,sys,tomllib
root=sys.argv[1]
assert json.load(open(root+"/.mcp.json"))["mcpServers"]["keep"]["command"]=="keep"
doc=json.load(open(root+"/opencode.json"))
assert doc["theme"]=="dark" and doc["mcp"]["keep"]["command"]==["keep"] and "cua-driver" in doc["mcp"]
assert tomllib.load(open(root+"/.codex/config.toml","rb"))["mcp_servers"]["keep"]["command"]=="keep"
settings=json.load(open(root+"/.claude/settings.local.json"))
assert settings["permissions"]=={"allow":["Bash(ls)"]}, settings
assert settings["enabledMcpjsonServers"]==["keep","cua-driver"], settings
' "$project"
	run_project --check
	[ "$code" -eq 0 ] || fail "unmanaged entries are reported as drift: $output"
	printf 'ok: unmanaged project entries and settings survive the render\n'
}

case_project_secret() {
	setup_case project-secret
	make_stubs
	setup_project apple
	write_registry '{"servers":{"apple-api":{"transport":"http","url":"https://example.invalid/mcp","headers":{"Authorization":{"scheme":"Bearer","env":"APPLE_API_TOKEN","reference":"op://factory/Apple API/credential"}},"targets":["claude-code","opencode","codex"],"profiles":["apple"]}}}'
	run_project --registry "$registry"
	[ "$code" -eq 0 ] || fail "the render failed: $output"
	assert_py "a project secret header is not its harness env syntax" '
import json,sys,tomllib
root=sys.argv[1]
assert json.load(open(root+"/.mcp.json"))["mcpServers"]["apple-api"]["headers"]["Authorization"]=="Bearer "+chr(36)+"{APPLE_API_TOKEN}"
assert json.load(open(root+"/opencode.json"))["mcp"]["apple-api"]["headers"]["Authorization"]=="Bearer {env:APPLE_API_TOKEN}"
assert tomllib.load(open(root+"/.codex/config.toml","rb"))["mcp_servers"]["apple-api"]["bearer_token_env_var"]=="APPLE_API_TOKEN"
' "$project"
	[ "$code" -eq 0 ] || fail "$output"
	if grep -rq 'op://\|dummy-value' "$project" --include='*.json' --include='*.toml'; then fail "a project config holds a registry reference or secret"; fi
	printf 'ok: a project secret header uses each harness env syntax and holds no value\n'
}

case_project_installed() {
	setup_case project-installed
	make_stubs
	setup_project apple
	ln -s "$root" "$case_dir/installed-factory"
	run_command uv run --offline --no-project --no-config --python "$(mise which python)" python "$case_dir/installed-factory/scripts/mcp-sync.py" --home "$home" --project "$project"
	[ "$code" -eq 0 ] || fail "the installed copy could not render the apple project: $output"
	assert_py "the installed copy did not resolve the apple Profile" '
import json,sys
assert "cua-driver" in json.load(open(sys.argv[1]+"/.mcp.json"))["mcpServers"]
' "$project"
	printf 'ok: the installed copy resolves Profiles from its own profiles directory\n'
}

write_consumer_mise() {
	printf '[task_config]\nincludes = ["%s/profiles/universal/tasks.toml"]\n' "$root" >"$1/mise.toml"
}

case_project_task() {
	setup_case project-task
	make_stubs
	setup_project apple
	write_consumer_mise "$project"
	run_command sh -c "cd \"$project\" && MISE_TRUSTED_CONFIG_PATHS=\"$project\" FACTORY_CHECKOUT=\"$root\" mise run mcp:project"
	[ "$code" -eq 0 ] || fail "mise run mcp:project failed: $output"
	assert_py "mise run mcp:project did not render the apple project configs" '
import json,sys
root=sys.argv[1]
command=json.load(open(root+"/.mcp.json"))["mcpServers"]["cua-driver"]["command"]
assert command.endswith("/.local/bin/cua-driver"), command
assert json.load(open(root+"/.claude/settings.local.json"))["enabledMcpjsonServers"]==["cua-driver"]
' "$project"
	[ "$code" -eq 0 ] || fail "$output"
	fake_bin=$case_dir/fake-python-bin
	mkdir -p "$fake_bin"
	printf '#!/bin/sh\nprintf ran >>"%s/bare-python3-ran"\nexit 99\n' "$case_dir" >"$fake_bin/python3"
	chmod +x "$fake_bin/python3"
	rm -f "$project/.mcp.json" "$project/opencode.json" "$project/.codex/config.toml" "$project/.claude/settings.local.json"
	run_command sh -c "cd \"$project\" && PATH=\"$fake_bin:\$PATH\" MISE_TRUSTED_CONFIG_PATHS=\"$project\" FACTORY_CHECKOUT=\"$root\" mise run mcp:project"
	[ "$code" -eq 0 ] || fail "the mcp:project task failed with a bare python3 first on PATH: $output"
	[ ! -e "$case_dir/bare-python3-ran" ] || fail "the mcp:project task probed a bare python3"
	[ -f "$project/.mcp.json" ] || fail "the task did not render with a bare python3 first on PATH"
	printf 'ok: mise run mcp:project resolves the Factory Python and renders the project configs\n'
}

case_project_task_no_toolchain() {
	setup_case project-task-no-toolchain
	make_stubs
	setup_project apple
	bad_factory=$case_dir/bad-factory
	mkdir -p "$bad_factory/scripts"
	cp "$root/scripts/mcp-sync.py" "$bad_factory/scripts/mcp-sync.py"
	printf '[tools]\npython = "9.9.9"\n' >"$bad_factory/mise.toml"
	write_consumer_mise "$project"
	run_command sh -c "cd \"$project\" && MISE_TRUSTED_CONFIG_PATHS=\"$project\" FACTORY_CHECKOUT=\"$bad_factory\" mise run mcp:project"
	[ "$code" -ne 0 ] || fail "mise run mcp:project rendered without the Factory's pinned Python"
	expect_contains "$output" "has no pinned Python"
	[ ! -e "$project/.mcp.json" ] || fail "the task wrote project configs without its toolchain"
	printf 'ok: a Factory checkout without its pinned Python fails with a named error\n'
}

case_missing_registry() {
	setup_case missing-registry
	make_stubs
	run_sync --check --registry "$case_dir/missing-registry.json"
	[ "$code" -ne 0 ] || fail "a missing registry passed"
	expect_contains "$output" "$case_dir/missing-registry.json"
	expect_contains "$output" "No such file"
	expect_not_contains "$output" "non-empty"
	printf 'ok: a missing registry fails with its file error, not an empty registry\n'
}

case_all() {
	case_fresh
	case_drift
	case_retired
	case_absent
	case_dangling
	case_symlink
	case_preserve
	case_backup
	case_env
	case_nix_op
	case_env_fail
	case_reference_check
	case_policy_conflict
	case_env_check
	case_literal_header
	case_no_references
	case_malformed
	case_migrate_match
	case_migrate_foreign
	case_scope_invalid
	case_project_apple
	case_project_universal
	case_project_drift
	case_project_exclude
	case_project_no_profiles
	case_project_unmanaged
	case_project_secret
	case_project_installed
	case_project_task
	case_project_task_no_toolchain
	case_missing_registry
}

case $case_name in
fresh) case_fresh ;;
drift) case_drift ;;
retired) case_retired ;;
absent) case_absent ;;
dangling) case_dangling ;;
symlink) case_symlink ;;
preserve) case_preserve ;;
backup) case_backup ;;
env) case_env ;;
nix-op) case_nix_op ;;
env-fail) case_env_fail ;;
env-check) case_env_check ;;
literal-header) case_literal_header ;;
no-references) case_no_references ;;
malformed) case_malformed ;;
migrate-match) case_migrate_match ;;
migrate-foreign) case_migrate_foreign ;;
scope-invalid) case_scope_invalid ;;
project-apple) case_project_apple ;;
project-universal) case_project_universal ;;
project-drift) case_project_drift ;;
project-exclude) case_project_exclude ;;
project-no-profiles) case_project_no_profiles ;;
project-unmanaged) case_project_unmanaged ;;
project-secret) case_project_secret ;;
project-installed) case_project_installed ;;
project-task) case_project_task ;;
project-task-no-toolchain) case_project_task_no_toolchain ;;
missing-registry) case_missing_registry ;;
all) case_all ;;
*)
	printf 'unknown case: %s\n' "$case_name" >&2
	exit 2
	;;
esac
