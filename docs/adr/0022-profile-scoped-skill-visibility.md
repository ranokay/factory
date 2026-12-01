# Profile-scoped skill visibility

Every session lists all 43 model-invocable skills, so a universal repository carries the animation and Swift skills into every turn. The listing is a fixed cost paid per turn in every repository, and most of it serves no task in a repository whose `AGENTS.md` names only `universal`.

Applicability lives in one Factory-owned manifest, `scripts/skill-profiles.toml`. It maps a model-invocable skill to the Profiles that serve it; a skill absent from it is global. `skills/`, `skills.lock` and `scripts/skills-sync.py` are unchanged, so vendored bytes and their drift check stay as they were. `disable-model-invocation` skills need no entry: no harness lists them, and they stay invocable everywhere.

Global harness config cannot express per-repository visibility, because a harness does not know a session's repository when it loads its global config. So `mise run bootstrap` renders each Factory project's visibility into that checkout's own project files, which the harness reads from the working directory. A checkout is a Factory project when its `AGENTS.md` has a `Profiles:` line. Bootstrap finds the canonical clones with `canonical-clones.py`'s inventory and renders every `git worktree` of each, so T3 worktrees are covered. A `post-checkout` hook renders a worktree when `git worktree add` creates it. The files are excluded through the common git dir's `info/exclude`, so no tracked file changes.

The per-harness mechanisms, each from the harness's own documentation and checked at runtime:

- **Claude Code**: `.claude/settings.local.json`, `skillOverrides` with `"user-invocable-only"`. A skill so set is hidden from Claude's listing and stays available to the user as `/name`. Source: code.claude.com/docs/en/skills ("Override skill visibility from settings") and settings-reference (`skillOverrides`). `Skill(name)` deny rules were not used: the docs describe blocking invocation, not shrinking the listing.
- **OpenCode**: `.opencode/opencode.json`, `permission.skill` set to `"deny"`. A denied skill is absent from the catalog, per the OpenCode skills docs; project config locations are `<project>/.opencode/opencode.json(c)`. Runtime: the merged config (`opencode debug config`) shows the project's skill denies. The live catalog could not be checked (see Open questions).
- **Codex**: not filtered yet (#309). The documented `[[skills.config]]` entry works in the user layer, and it cannot be scoped to a repository. A project `.codex/config.toml` entry is ignored by codex-cli 0.172.0: `codex debug prompt-input` still lists all 83 skills in a trusted project that carries it, and the same entry in the user `config.toml` drops `animate` to 81. Tracked in #309.

Bootstrap owns only the keys it wrote. Each checkout's `<git dir>/factory/skill-profiles.json` records them, so a re-render removes them and nothing else. A user value for a Factory skill is a conflict: it is kept and reported. A file that does not parse, or a rendered path that git tracks, is refused and left alone.

The post-checkout hook never blocks a checkout. A render failure is a warning on stderr, and the hook exits 0. A foreign `post-checkout` hook is never overwritten; bootstrap reports it. The hook goes into `core.hooksPath` when that is set. It calls the Factory through `$HOME/.agents`, so it keeps working when the Factory checkout moves.

The hook calls the Python interpreter and git by absolute path. Bootstrap writes `sys.executable`, the mise-pinned interpreter it runs under, into the hook, after checking that it is 3.11 or later for `tomllib`, and writes the absolute `git` it resolved, refusing to write the hook if git is not on PATH. `render-worktree` requires `--git`, so a missing flag cannot fall back to PATH. A bare `python3` was rejected: a GUI app may give git a minimal PATH, under which `python3` resolves to macOS's `/usr/bin/python3` 3.9.6, which has no `tomllib`. The render then fails, the hook only warns, and the worktree stays unfiltered. The pinned interpreter is independent of PATH and of the checkout's location. If mise later removes it, the hook warns, and `bootstrap:check` reports the drift because the hook text changes. The fixture test creates a worktree with `env -i`-style PATH `/usr/bin:/bin` and asserts the worktree is rendered.

## Open questions

- **Codex** (#309): no per-repository skill filter exists in codex-cli 0.172.0. Codex stays unfiltered until a route exists.
- **OpenCode live check** (#310): the Go quota is exhausted and the fallback provider needs paid credits, so no session could list the catalog. The config load is verified; the catalog exclusion is documented, not observed.
- **Measurement after release** (#311): the post-release Run cost comparison against the #258 baseline cannot run until this ships.

## Considered Options

- **Global per-Profile symlinks or directories**: one `~/.claude/skills` cannot differ by repository. Rejected.
- **Edit `skills/` or `skills.lock`**: would change vendored bytes that `skills-sync` owns. Rejected in favour of a sidecar manifest.
- **`Skill(name)` deny rules**: the documented effect is on invocation, so the listing could still carry the skill. Rejected for `skillOverrides`.
- **Commit the rendered files to each repository**: a tracked change in every profiled repository for a per-machine concern. Rejected; they are excluded instead.
