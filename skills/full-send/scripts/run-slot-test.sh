#!/bin/sh
set -eu

script_dir=$(CDPATH='' cd "$(dirname "$0")" && pwd)
run_slot=$script_dir/run-slot

case_two() {
	"$run_slot" acquire a/one 1 >/dev/null
	"$run_slot" acquire a/one 2 >/dev/null
	check_count 2
	expect_slot a/one/1 1 -
	expect_slot a/one/2 2 -
	printf 'ok: two Runs in one repo succeed\n'
}

case_third() {
	"$run_slot" acquire a/one 1 >/dev/null
	"$run_slot" acquire a/two 2 >/dev/null
	refused "2 Runs already active on this machine" "$run_slot" acquire a/three 3
	check_count 2
	printf 'ok: a third Run is refused by the machine cap\n'
}

case_protected() {
	"$run_slot" acquire --protected a/one 1 >/dev/null
	"$run_slot" acquire a/one 2 >/dev/null
	check_count 2
	refused "a/one already has a protected Run" "$run_slot" acquire --protected a/one 3
	refused "a/one already has a protected Run" "$run_slot" acquire A/ONE 4 --protected
	check_count 2
	"$run_slot" release a/one 2
	"$run_slot" acquire a/one 3 >/dev/null
	check_count 2
	"$run_slot" release a/one 3
	"$run_slot" release a/one 1
	"$run_slot" acquire --protected a/one 4 >/dev/null
	check_count 1
	expect_slot a/one/4 4 -
	printf 'ok: a second protected Run in one repo is refused\n'
}

case_disk_path() (
	bin=$test_root/bin
	mkdir "$bin"
	cat >"$bin/df" <<'EOF'
#!/bin/sh
printf '%s\n' "$2" >"$DF_PATH_LOG"
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
printf '/dev/fake 100 0 14680064 1%% /\n'
EOF
	chmod +x "$bin/df"
	DF_PATH_LOG=$test_root/df-path
	export DF_PATH_LOG PATH="$bin:$PATH"
	unset RUN_SLOT_FREE_GIB
	RUN_SLOT_DIR=$work/missing/deep/root
	export RUN_SLOT_DIR
	refused "14.0 GiB free" "$run_slot" acquire a/one 1
	if ! grep -Fxq "$work" "$DF_PATH_LOG"; then
		printf 'expected df to check %s, got: %s\n' "$work" "$(cat "$DF_PATH_LOG")" >&2
		return 1
	fi
	check_count 0
	printf 'ok: a missing slot root checks its nearest existing ancestor\n'
)

case_disk() {
	RUN_SLOT_FREE_GIB=14
	export RUN_SLOT_FREE_GIB
	refused "14.0 GiB free" "$run_slot" acquire a/one 1
	refused "mise run gc" "$run_slot" acquire a/one 1
	check_count 0
	RUN_SLOT_FREE_GIB=15
	"$run_slot" acquire a/one 1 >/dev/null
	check_count 1
	printf 'ok: a Run below the disk floor is refused\n'
}

case_release() {
	"$run_slot" acquire a/one 1 >/dev/null
	"$run_slot" acquire a/two 2 >/dev/null
	"$run_slot" set-thread a/one 1 thread-1
	expect_slot a/one/1 1 thread-1
	touch "$work/a/one/1/thread.tmp"
	"$run_slot" release a/one 1
	"$run_slot" acquire a/three 3 >/dev/null
	expect_slot a/three/3 3 -
	check_count 2
	printf 'ok: release frees a slot\n'
}

case_legacy() {
	mkdir -p "$work/a/one" "$work/.machine/1"
	printf '1\n' >"$work/a/one/machine"
	printf '7\n' >"$work/a/one/issue"
	printf 'thread-7\n' >"$work/a/one/thread"
	printf 'a/one\n' >"$work/.machine/1/repo"
	mkdir "$work/.machine/2"
	printf 'other/repo\n' >"$work/.machine/2/repo"
	touch -t 200001010000 "$work/.machine/2"
	expect_slot a/one/7 7 thread-7
	check_count 1
	refused "2 Runs already active on this machine" "$run_slot" acquire a/two 8
	"$run_slot" release a/one
	check_count 0
	if [ -d "$work/.machine/1" ] || [ -d "$work/.machine/2" ]; then
		printf 'expected legacy machine slots to be released\n' >&2
		return 1
	fi
	"$run_slot" acquire a/two 8 >/dev/null
	check_count 1
	expect_slot a/two/8 8 -
	printf 'ok: a legacy slot is migrated on first touch\n'
}

case_legacy_orphan() {
	mkdir -p "$work/a/one" "$work/a/two/8" "$work/.machine/1"
	printf '2\n' >"$work/a/one/machine"
	printf '7\n' >"$work/a/one/issue"
	printf 'a/two\n' >"$work/.machine/1/repo"
	printf '8\n' >"$work/.machine/1/issue"
	printf '1\n' >"$work/a/two/8/machine"
	printf '8\n' >"$work/a/two/8/issue"
	"$run_slot" list >/dev/null
	if [ -d "$work/.machine/2" ]; then
		printf 'migration created a machine slot that was never claimed\n' >&2
		return 1
	fi
	check_count 2
	"$run_slot" acquire a/three 9 >/dev/null
	if [ "$(cat "$work/a/three/9/machine")" != 2 ]; then
		printf 'expected the free machine slot 2, got %s\n' "$(cat "$work/a/three/9/machine")" >&2
		return 1
	fi
	check_count 3
	if [ -f "$work/a/one/7/machine" ]; then
		printf 'the orphaned legacy slot kept a stale machine reference\n' >&2
		return 1
	fi
	"$run_slot" release a/one 7
	if [ ! -d "$work/.machine/2" ] || [ "$(cat "$work/a/three/9/machine")" != 2 ]; then
		printf 'releasing the stale slot freed a live machine slot\n' >&2
		return 1
	fi
	check_count 2
	refused "2 Runs already active on this machine" "$run_slot" acquire a/four 10
	printf 'ok: migration does not create a phantom machine slot\n'
}

case_legacy_partial() {
	mkdir -p "$work/a/one/7"
	printf '1\n' >"$work/a/one/machine"
	printf '7\n' >"$work/a/one/issue"
	printf 'thread-7\n' >"$work/a/one/thread"
	"$run_slot" list >/dev/null
	if [ "$(cat "$work/a/one/7/thread")" != thread-7 ] || [ ! -f "$work/a/one/7/issue" ]; then
		printf 'a partially migrated slot lost its metadata\n' >&2
		return 1
	fi
	if [ -f "$work/a/one/7/machine" ]; then
		printf 'a partially migrated slot kept a machine reference with no machine slot\n' >&2
		return 1
	fi
	expect_slot a/one/7 7 thread-7
	check_count 1
	"$run_slot" acquire a/two 8 >/dev/null
	"$run_slot" acquire a/three 9 >/dev/null
	check_count 3
	refused "2 Runs already active on this machine" "$run_slot" acquire a/four 10
	printf 'ok: a partial migration finishes and keeps the machine cap\n'
}

case_legacy_conflict() {
	mkdir -p "$work/a/one" "$work/b/one/10" "$work/.machine/1"
	printf '1\n' >"$work/a/one/machine"
	printf '7\n' >"$work/a/one/issue"
	printf 'b/one\n' >"$work/.machine/1/repo"
	printf '10\n' >"$work/.machine/1/issue"
	printf '1\n' >"$work/b/one/10/machine"
	printf '10\n' >"$work/b/one/10/issue"
	"$run_slot" list >/dev/null
	if [ -f "$work/a/one/7/machine" ]; then
		printf 'migration kept a machine slot owned by another Run\n' >&2
		return 1
	fi
	"$run_slot" release a/one 7
	if [ ! -d "$work/.machine/1" ]; then
		printf "releasing the stale slot freed another Run's machine slot\n" >&2
		return 1
	fi
	"$run_slot" acquire c/one 11 >/dev/null
	check_count 2
	refused "2 Runs already active on this machine" "$run_slot" acquire d/one 12
	rm -rf "$work/a" "$work/b" "$work/c" "$work/.machine"
	mkdir -p "$work/a/one/7" "$work/.machine/1"
	printf 'a/one\n' >"$work/.machine/1/repo"
	printf '1\n' >"$work/a/one/7/machine"
	printf '7\n' >"$work/a/one/7/issue"
	printf '1\n' >"$work/a/one/machine"
	printf '8\n' >"$work/a/one/issue"
	"$run_slot" list >/dev/null
	if [ -f "$work/a/one/8/machine" ] || [ -f "$work/.machine/1/issue" ]; then
		printf 'migration claimed a machine slot held without an issue file\n' >&2
		return 1
	fi
	"$run_slot" release a/one 8
	if [ ! -d "$work/.machine/1" ]; then
		printf 'releasing the stale slot freed a live machine slot\n' >&2
		return 1
	fi
	"$run_slot" acquire b/two 9 >/dev/null
	check_count 2
	refused "2 Runs already active on this machine" "$run_slot" acquire c/three 10
	printf 'ok: migration drops a machine ref owned by another Run\n'
}

case_legacy_upper() {
	mkdir -p "$work/A/ONE" "$work/.machine/1"
	printf 'a/one\n' >"$work/.machine/1/repo"
	printf '1\n' >"$work/A/ONE/machine"
	printf '7\n' >"$work/A/ONE/issue"
	"$run_slot" list >/dev/null
	if [ "$(cat "$work/A/ONE/7/machine")" != 1 ] || [ "$(cat "$work/.machine/1/issue")" != 7 ]; then
		printf 'migration dropped a valid uppercase legacy machine reference\n' >&2
		return 1
	fi
	expect_slot A/ONE/7 7 -
	check_count 1
	printf 'ok: migration keeps a valid uppercase legacy machine reference\n'
}

case_protected_orphan() {
	mkdir -p "$work/a/one/.protected"
	printf '5\n' >"$work/a/one/.protected/issue"
	refused "a/one already has a protected Run" "$run_slot" acquire --protected a/one 6
	"$run_slot" release a/one 6
	if [ "$(cat "$work/a/one/.protected/issue")" != 5 ]; then
		printf 'releasing a different issue cleared the protected lock\n' >&2
		return 1
	fi
	"$run_slot" release a/one 5
	if [ -d "$work/a/one/.protected" ]; then
		printf 'the orphaned protected lock survived release\n' >&2
		return 1
	fi
	"$run_slot" acquire --protected a/one 6 >/dev/null
	check_count 1
	mkdir -p "$work/b/one/.protected" "$work/b/one/5"
	printf '5\n' >"$work/b/one/.protected/issue"
	printf '1\n' >"$work/b/one/5/machine"
	printf '5\n' >"$work/b/one/5/issue"
	"$run_slot" release b/one 5
	if [ ! -d "$work/b/one/.protected" ]; then
		printf 'an ordinary release cleared a protected lock\n' >&2
		return 1
	fi
	mkdir -p "$work/b/one/5"
	printf '5\n' >"$work/b/one/5/issue"
	touch "$work/b/one/5/protected"
	"$run_slot" release b/one 5
	if [ -d "$work/b/one/.protected" ]; then
		printf 'the protected owner could not clear its lock\n' >&2
		return 1
	fi
	mkdir -p "$work/d/one/.protected" "$work/d/one/5"
	printf '5\n' >"$work/d/one/.protected/issue"
	"$run_slot" release d/one 5
	if [ -d "$work/d/one/.protected" ]; then
		printf 'an interrupted protected acquisition left an unclearable lock\n' >&2
		return 1
	fi
	printf 'ok: an interrupted protected acquisition is recoverable and owned\n'
}

case_release_foreign_ref() {
	mkdir -p "$work/a/one/7" "$work/b/one/10" "$work/.machine/1" "$work/.machine/2"
	printf 'a/one\n' >"$work/.machine/1/repo"
	printf '7\n' >"$work/.machine/1/issue"
	printf 'b/one\n' >"$work/.machine/2/repo"
	printf '10\n' >"$work/.machine/2/issue"
	printf '2\n' >"$work/a/one/7/machine"
	printf '7\n' >"$work/a/one/7/issue"
	printf '2\n' >"$work/b/one/10/machine"
	printf '10\n' >"$work/b/one/10/issue"
	"$run_slot" release a/one 7
	if [ ! -d "$work/.machine/2" ]; then
		printf 'release freed a machine slot owned by another Run\n' >&2
		return 1
	fi
	"$run_slot" acquire c/one 11 >/dev/null
	check_count 2
	refused "2 Runs already active on this machine" "$run_slot" acquire d/one 12
	printf 'ok: release does not free a machine slot owned by another Run\n'
}

case_traversal() {
	refused "invalid repository" "$run_slot" acquire ../evil 1
	check_count 0
	printf 'ok: a traversal is refused\n'
}

case_permission() {
	mkdir -p "$work/a"
	chmod 500 "$work/a"
	refused "cannot create $work/a/one" "$run_slot" acquire a/one 1
	chmod 700 "$work/a"
	check_count 0
	printf 'ok: a permission failure is not a duplicate slot\n'
}

case_concurrent() {
	for n in 1 2 3 4; do
		(
			"$run_slot" acquire "o$n/r" "$n" >/dev/null 2>"$work/err$n"
		) &
	done
	wait
	check_count 2
	printf 'ok: concurrent acquires admit exactly two\n'
}

case_glob_root() {
	RUN_SLOT_DIR=$work/'root[1]'
	export RUN_SLOT_DIR
	"$run_slot" acquire a/one 1 >/dev/null
	"$run_slot" acquire a/two 2 >/dev/null
	check_count 2
	printf 'ok: glob characters in the slot root are literal\n'
}

case_newline_root() {
	RUN_SLOT_DIR=$(printf '%s\n%s' "$work/root" 'newline')
	export RUN_SLOT_DIR
	"$run_slot" acquire a/one 1 >/dev/null
	"$run_slot" acquire a/two 2 >/dev/null
	check_count 2
	touch -t 200001010000 "$RUN_SLOT_DIR/.machine/2"
	"$run_slot" release a/one 1
	check_count 1
	expect_slot a/two/2 2 -
	"$run_slot" acquire a/three 3 >/dev/null
	refused "2 Runs already active on this machine" "$run_slot" acquire a/four 4
	check_count 2
	printf 'ok: newlines preserve live slots\n'
}

case_trailing_root() {
	RUN_SLOT_DIR=$work/root///
	export RUN_SLOT_DIR
	"$run_slot" acquire a/one 1 >/dev/null
	"$run_slot" acquire a/two 2 >/dev/null
	check_count 2
	expect_slot a/one/1 1 -
	printf 'ok: trailing slashes preserve slot names\n'
}

case_dash_root() (
	CDPATH='' cd "$work"
	RUN_SLOT_DIR=-slots
	export RUN_SLOT_DIR
	"$run_slot" acquire a/one 1 >/dev/null
	check_count 1
	expect_slot a/one/1 1 -
	printf 'ok: a leading dash in the slot root is literal\n'
)

case_cdpath() (
	CDPATH='' cd "$work"
	mkdir -p foreign/slots
	# shellcheck disable=SC2030 # The case deliberately confines its environment to this subshell.
	RUN_SLOT_DIR=slots
	CDPATH=$work/foreign
	export RUN_SLOT_DIR CDPATH
	"$run_slot" acquire a/one 1 >/dev/null
	"$run_slot" acquire a/two 2 >/dev/null
	check_count 2
	touch -t 200001010000 "$RUN_SLOT_DIR/.machine/2"
	"$run_slot" release a/one 1
	"$run_slot" acquire a/three 3 >/dev/null
	refused "2 Runs already active on this machine" "$run_slot" acquire a/four 4
	check_count 2
	printf 'ok: relative slot roots ignore CDPATH\n'
)

case_orphan() {
	"$run_slot" acquire a/one 1 >/dev/null
	mkdir "$work/.machine/2"
	touch -t 200001010000 "$work/.machine/2"
	refused "2 Runs already active on this machine" "$run_slot" acquire a/two 2
	"$run_slot" release a/one 1
	if [ -d "$work/.machine/2" ]; then
		printf 'expected the crashed machine slot to be pruned\n' >&2
		return 1
	fi
	if [ -d "$work/a" ]; then
		printf 'expected the owner directory to be released\n' >&2
		return 1
	fi
	"$run_slot" acquire a/two 2 >/dev/null
	check_count 1
	expect_slot a/two/2 2 -
	printf 'ok: a crashed machine slot is pruned\n'
}

case_owner_permission() {
	mkdir "$work/.machine"
	chmod 500 "$work"
	refused "cannot create $work/a" "$run_slot" acquire a/one 1
	chmod 700 "$work"
	check_count 0
	printf 'ok: an owner directory failure names the path\n'
}

check_count() {
	slot_list=$("$run_slot" list)
	if [ -n "$slot_list" ]; then
		actual=$(printf '%s\n' "$slot_list" | wc -l | tr -d ' ')
	else
		actual=0
	fi
	if [ "$actual" -ne "$1" ]; then
		printf 'expected %s slots, found %s\n' "$1" "$actual" >&2
		printf 'run-slot list:\n%s\n' "$slot_list" >&2
		printf 'slot directory tree:\n' >&2
		# shellcheck disable=SC2031 # Each case supplies its own exported slot directory.
		find "$RUN_SLOT_DIR" -ls >&2
		for error_file in "$work"/err1 "$work"/err2 "$work"/err3 "$work"/err4; do
			if [ -f "$error_file" ]; then
				printf 'stderr from %s:\n' "${error_file##*/}" >&2
				cat "$error_file" >&2
			fi
		done
		return 1
	fi
}

refused() {
	expected=$1
	shift
	if "$@" >/dev/null 2>"$stderr_file"; then
		printf 'expected a refusal: %s\n' "$*" >&2
		return 1
	fi
	if ! grep -Fq "$expected" "$stderr_file"; then
		printf 'expected stderr to contain %s, got: %s\n' "$expected" "$(cat "$stderr_file")" >&2
		return 1
	fi
	return 0
}

expect_slot() {
	line=$(printf '%s\t%s\t%s' "$1" "$2" "$3")
	if ! "$run_slot" list | grep -Fq "$line"; then
		printf 'expected a list line for %s\n' "$line" >&2
		return 1
	fi
}

run_case() {
	work=$test_root/$1
	mkdir "$work"
	RUN_SLOT_DIR=$work
	RUN_SLOT_FREE_GIB=100
	export RUN_SLOT_DIR RUN_SLOT_FREE_GIB
	"$1"
}

test_root=$(mktemp -d)
stderr_file=$test_root/stderr
trap 'rm -rf "$test_root"' EXIT
case ${RUN_SLOT_CASE:-all} in
two) run_case case_two ;;
third) run_case case_third ;;
protected) run_case case_protected ;;
disk) run_case case_disk ;;
disk_path) run_case case_disk_path ;;
release) run_case case_release ;;
legacy) run_case case_legacy ;;
legacy_orphan) run_case case_legacy_orphan ;;
legacy_partial) run_case case_legacy_partial ;;
legacy_conflict) run_case case_legacy_conflict ;;
legacy_upper) run_case case_legacy_upper ;;
protected_orphan) run_case case_protected_orphan ;;
release_foreign_ref) run_case case_release_foreign_ref ;;
traversal) run_case case_traversal ;;
permission) run_case case_permission ;;
concurrent) run_case case_concurrent ;;
glob_root) run_case case_glob_root ;;
newline_root) run_case case_newline_root ;;
trailing_root) run_case case_trailing_root ;;
dash_root) run_case case_dash_root ;;
cdpath) run_case case_cdpath ;;
orphan) run_case case_orphan ;;
owner_permission) run_case case_owner_permission ;;
all)
	run_case case_two
	run_case case_third
	run_case case_protected
	run_case case_disk
	run_case case_disk_path
	run_case case_release
	run_case case_legacy
	run_case case_legacy_orphan
	run_case case_legacy_partial
	run_case case_legacy_conflict
	run_case case_legacy_upper
	run_case case_protected_orphan
	run_case case_release_foreign_ref
	run_case case_traversal
	run_case case_permission
	run_case case_concurrent
	run_case case_glob_root
	run_case case_newline_root
	run_case case_trailing_root
	run_case case_dash_root
	run_case case_cdpath
	run_case case_orphan
	run_case case_owner_permission
	;;
*)
	printf 'unknown case: %s\n' "$RUN_SLOT_CASE" >&2
	exit 2
	;;
esac
