# Factory
Profiles: universal

You work in ranokay's Factory. Capitalised terms are defined in `~/.agents/GLOSSARY.md`; use them exactly.

## Roles

- Orchestrators run on a frontier model. They plan, delegate, and judge from Reviewer findings, Verification Evidence and the diffstat. Read diff hunks only for Protected Surface or for files a finding names. Never run a review skill or a fan-out yourself as an Orchestrator; delegate it.
- Workers and Reviewers run on `opencode-go/deepseek-v4.1-flash`, variant `max`, falling back to `opencode-go/glm-5.3`. Every agent you start names its model; never let bulk work inherit a frontier model.
- The Worker runs `code-review` as its last step before opening the PR.
- Effort: Dispatcher `low`, Supervisor `medium`. Use `high` only when ranokay asks, on a `protected` issue, or for `to-spec` / `to-tickets`.
- At most 2 Runs per machine. Two Runs may share a repo, keyed by issue; at most one Run per repo may be protected. The second Run to merge rebases onto the new `main`, resolves conflicts, reruns the Gate and gets a delta `code-review` of the resolution commits. The rebase is not a failed attempt.

## System of Record

GitHub issues, labels and PRs via `gh`. Labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`, `bug`, `enhancement`, `blocked`, `promotion`, `protected`. Never write plan, todo or progress files.

## Project kinds

Read the repo topics. `factory-personal-fork` or `factory-upstream-fork` names a fork's kind; an unlabelled fork means ask ranokay once, then set the topic. A repo owned by ranokay without a fork topic is a Personal Project.

In an Upstream Fork, upstream's conventions, commands and contribution rules win. Commit no Factory files, branch from `upstream/main`, and review locally with `ocr review --from upstream/main`.

## Profiles

Before editing a package, read `~/.agents/profiles/<name>/standards.md` for every name on the `Profiles:` line of the nearest `AGENTS.md`.

## Definition of Done

1. `mise run check` passes locally and in CI.
2. Verification Evidence comes from the repo's `verify-<app>` skill, is inspected by the Supervisor, and, when the change has a visual surface, is attached through the `evidence` skill (images and videos only, at most 5). A non-visual change attaches nothing; its evidence comment is the summary and receipt.
3. Every review finding is fixed, or filed as an issue linked from the PR.

Deferred work becomes an issue: never a TODO, a follow-up note in the PR body, or a skipped test.

## Blockers

If your own access can't resolve something, first try remediation you are already allowed to do. Otherwise apply the Blocker shape in `skills/supervise/references/messages.md` with `skills/supervise/scripts/block-issue`: the `blocked` label plus one comment with the exact unblock step mentioning @ranokay, the last evidence and the open findings. The comment is posted before the label, so the repository's `blocked.yml` caller runs `blocker-notify.yml` and sends the GitHub Mobile push (the Project Template installs the caller; `ranokay/factory` has both). Remove `blocked` when the Run resumes. Never work around a Blocker by mocking it or narrowing scope. An exhausted Orchestrator quota is a Blocker; never downgrade the Supervisor model.

## Tools

Install tools declared in `mise.toml` without asking. For a new dev tool available through mise, bun, uv or brew, say so, install it, and declare it in the same PR. Anything needing sudo, a GUI app, a system extension, money, or a new runtime dependency of the product: ask and wait.

## Session guards

`mise run bootstrap` installs the Factory's Claude Code hooks and OpenCode plugins while preserving unrelated entries:

- Claude Code keeps its existing `command_guard` and `environment_check` entries; bootstrap adds the Factory secret and Run guards to `~/.claude/settings.json`.
- `secret_guard prompt` checks `UserPromptSubmit`; `secret_guard tool` checks every `PreToolUse` tool input.
- Claude Code also runs `run_guard tool` before Bash calls and `run_guard stop` before a turn ends. The tool hook reads the cached `mise run check` result before a push, reserves `gh pr merge --admin` for eligible Sync PRs, and refuses model-unavailability Blockers while a fallback is untried. The Stop hook waits on pending required checks with `gh run watch <id> --exit-status`.
- OpenCode loads `~/.config/opencode/plugins/factory-secret-guard.ts`, which calls the same secret guard before every tool execution, and `factory-run-guard.ts`, which enforces the Run rules before shell tools and re-prompts an idle session while required checks are pending.
- `tools/check_result.py` records a pass only when `mise run check` succeeds on a clean, unchanged HEAD. The push hook applies only to repositories whose `check` task invokes that recorder.
- `skills/supervise/scripts/run-targets` records the ordered Worker/Reviewer targets in `~/.cache/factory/runs/<owner>/<repo>/<issue>/targets.json`; the fallback hook and `block-issue` read the same list.
- `tools/secret_guard.py` skips `gitleaks stdin` when its version-checked rule catalog shows no rule can match the input or its decoded segments. Other inputs, and any input above 4 KiB, run gitleaks from the Factory root, and a clean exit is final. Block messages name rule IDs, not values. Without a working gitleaks, built-in and catalog patterns block, and a clean fallback scan warns.
- `tools/output_cap.py` caps oversized tool output. Claude Code's PostToolUse (`output_cap claude`, matcher `*`) replaces an over-30,000-character Read, Bash or MCP result with `updatedToolOutput`. The replacement keeps the head and tail, every error line from the elided middle up to 4× the cap (past that, the first and last that fit plus `[<n> more error lines elided; full output: <path>]`), and the full output path. Output with any other shape passes through unchanged. Observed at runtime: Read output over 30,000 characters is never reached, because Claude's Read stops at about 22,000 characters (proven at a scaled threshold instead). An oversized Bash stdout is written by Claude to its own tool-results file with a preview; the hook condenses that file and drops `persistedOutputPath` and `persistedOutputSize`, because Claude otherwise substitutes its own preview for the replacement (proven at the real threshold).
- The full output is saved to `~/.cache/factory/tool-output/<session>/` (directory `0700`, file `0600`), outside the repository; sessions older than `RETENTION_DAYS` (7) are pruned on each save, never following symlinks. OpenCode (`factory-output-cap.ts`, `tool.execute.after`) runs the secret scan before any save, and a hit replaces the output with a rule-ID message and writes no file. The OpenCode plugin shells out to the same `output_cap` entry point and reimplements nothing. OpenCode's runtime behaviour is not yet verified: the account's `opencode/` route was out of balance and the configured proxy at 127.0.0.1:8787 was not running.
- Codex (observed at runtime with `codex exec` against a local stub Responses API): PreToolUse can rewrite a command through `updatedInput`; `codex_rewrite codex` (matcher `Bash`) rewrites through `rtk rewrite` and applies the rewrite with `permissionDecision: allow` only when rtk exits 0 (its allow rules cover the command). The proof rewrote `git -C … status` to `rtk git -C …` and the model received rtk's output. rtk exit 3 (an ask rule, or no allow rules at all) leaves the command unrewritten for host approval, because Codex applied no rewrite under an `ask` decision in the proof. rtk exit 1 (no rewrite) runs the command unchanged. rtk exit 2 with a message blocks the command with that message; without one, the agent's own deny applies. A timeout, a configured rtk binary that cannot run, or any other exit code blocks the Bash call with the error (exit 2), because a rewrite must not run silently. When rtk is not on PATH, the command runs unrewritten with a stderr warning. These paths are fixture-tested only. A PostToolUse `decision: "block"` with a `reason` replaces the tool result, and the model receives only the reason; `output_cap codex` (matcher `*`) uses that carrier to deliver a condensed result (head, error lines, tail, and the saved path). Codex re-truncates a block reason to about 10,000 characters, keeping its head and tail, and saves the full reason itself; the cap saves and condenses only results over `CODEX_CAP_CHARS` (9,000), with head 3,000, tail 2,000 and error lines up to `CODEX_ERROR_CEILING_CHARS` (3,000), so the reason stays near 8,000 characters plus its path lines. Codex also truncates a tool result before PostToolUse runs, so the hook only sees Codex's truncated view: a middle error line that Codex elided is lost before the cap sees it, and the saved file holds that view, not the raw output. A synthetic secret blocks with its rule ID only, and no file is written. Codex reads `~/.codex/hooks.json` only after you review and trust the Factory hooks in `/hooks` (or the `[hooks.state]` trusted hash); bootstrap prints this step and `bootstrap:check` reports a missing or changed entry.
- The `systemMessage` warning output for Codex comes from the Codex hooks documentation (learn.chatgpt.com/docs/hooks) and is fixture-tested against the documented payload only; it has not been exercised at runtime.
- Secret scans on Codex and OpenCode run after the tool has already read the content, so they stop the model from seeing a secret but do not stop the read itself. That is the documented limit for secrets-on-read in both harnesses.

The old `sonar-secrets` entries remain until the separately approved cutover.

## Merge

- Personal Project or Personal Fork: squash-merge once Done, unless the PR is `protected` (CI workflows, auth, secrets handling, data migrations, major dependency bumps, releases). Sync PRs use a merge commit.
- Upstream Fork: upstream maintainers merge.
- Outside Contributor PRs: never auto-merge, and never run workflows that hold secrets on them.

## Release

Tags are a Protected Surface: after a merge, the Supervisor proposes a release tag for ranokay to approve, and never pushes one without that approval. A `v*` tag runs Gates, then a build when the repo has one, then a GitHub release with generated notes. No CHANGELOG.

## Corrections

When you correct a Worker, file a `promotion` issue for the lint rule, check, type or API change that makes the mistake impossible: in the project repo if it is project-specific, in `ranokay/factory` otherwise. Use `skills/supervise/scripts/file-promotion` or `.github/ISSUE_TEMPLATE/promotion.yml`; the Gate check field is required, and `No check possible: <reason>` is the only alternative. Do not add prose rules.

## Cleanup

Verification Evidence lives in `~/.cache/factory/<owner>/<repo>/<pr>/` until attached, never in the repo. At merge, delete the worktree, local and remote branch, that evidence directory, and the worktree's build outputs.
