# Parallel Runs share a repository

The seed rule "at most 2 Runs per machine and 1 per repo" had no ADR. Each Run already works in its own worktree, so the per-repo cap bought no file isolation; it only left one of the two machine slots idle whenever a repository had several ready issues. `full-send` launched one issue at a time and stopped looking for work as soon as that issue started, so the second slot went unused even on a busy repository.

`run-slot` now keys a slot by issue at `$RUN_SLOT_DIR/<owner>/<repo>/<issue>`, keeps the machine cap of 2, and admits two Runs in one repo. `list`, `release` and `set-thread` take the issue. An old-layout slot (`$RUN_SLOT_DIR/<owner>/<repo>` with an `issue` file) is migrated into the new layout on first touch, including its machine slot, so `list`, `release` and the machine count stay correct across the upgrade. `release <owner>/<repo>` still works for a repo with exactly one Run.

The one exception is Protected Surface: at most one Run per repo may touch it or carry `protected`. `acquire --protected` claims an atomic per-repo lock and refuses a second protected Run with a message naming the repo. `full-send` passes `--protected` from issue metadata only — a `protected` label, or a spec that names a Protected Surface path as `AGENTS.md` and `supervise` define it (`.github/workflows/**`, auth or secrets handling, data migrations, a release tag or workflow, a major dependency bump). It reads no files or diffs to predict overlap and never refuses two ordinary Runs in one repo. A PR fork that adds `protected` mid-Run does not re-acquire: the lock is a scheduling-time decision, and the fork owns the Protected Surface approval wake.

`run-slot acquire` also refuses a new Run below 15 GiB free disk, naming the free space and `mise run gc` as the cleanup step. Parallel worktrees multiply disk use, so a machine that can start a Run must also have room to finish it. `RUN_SLOT_FREE_GIB` overrides the detected value and `RUN_SLOT_DISK_PATH` selects the filesystem, which keeps fixtures independent of the real disk.

Two Runs in one repo make a merge conflict likely. The second merger rebases onto the new `main`, resolves conflicts, reruns the Gate, and gets a delta `code-review` of the resolution commits with the pre-rebase head as its fixed point. The PR handoff documents this in `supervise`'s `references/messages.md` step 1, and `babysit-pr` executes it. The rebase is ordinary integration work, not a failed Worker attempt; only a failed Gate or a blocking review finding after it spends one of the four attempts.

The cost is that the second merger now owns conflict resolution and a delta review, and the Dispatcher must track several in-flight issues instead of one. The gain is that a repository's ready issues drain through both machine slots, with Protected Surface work still serialised per repo.

## Considered Options

- **Keep one Run per repo**: no conflicts to resolve, but half the machine capacity sits idle and a busy repo queues behind a single Run. Rejected.
- **Raise the machine cap instead**: more concurrent Runs would make disk pressure and approval contention worse without using the second slot that already exists. Rejected.
- **Predict file overlap before co-scheduling**: the Dispatcher would have to read diffs and guess at changes that have not been made; its metadata-only read rule exists to prevent exactly that. Rejected in favour of a conflict path owned by the second merger.
- **No disk floor**: a parallel Run can start and then fail while its worktree half-built on a full disk. Rejected; `mise run gc` already has the cleanup step, so the refusal can name it.
- **Serialise all protected Runs machine-wide**: simpler, but two Protected Surface issues in different repos have no shared worktree or approval order to protect. Rejected in favour of a per-repo exception.
