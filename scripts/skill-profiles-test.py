#!/usr/bin/env python3
"""Fixture tests for Profile-scoped skill visibility.

Fixtures are throwaway git repositories under a temporary directory. The policy
(skills/, profiles/, scripts/skill-profiles.toml) is the real Factory one, so
the universal, web and global cases test what sessions actually see.
"""

import importlib.util
import json
import os
import shlex
import shutil
import subprocess  # nosec B404 -- git runs from an argument list; /bin/sh runs only the hook text this module generates
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import skill_profiles as sp  # noqa: E402

spec = importlib.util.spec_from_file_location("bootstrap", SCRIPTS / "bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
sys.modules["bootstrap"] = bootstrap
spec.loader.exec_module(bootstrap)

# A developer's global core.hooksPath must not leak into fixtures; the renderer reads it.
os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}


def git(path: Path, *args: str, env: dict | None = None) -> str:
    merged = {**os.environ, **GIT_ENV, **(env or {})}
    return subprocess.run(  # nosec B603  # noqa: S603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.dangerous-subprocess-use.dangerous-subprocess-use -- argv list, no shell; GIT_BIN is the absolute git resolved before the tests
        [GIT_BIN, "-C", str(path), *args], check=True, capture_output=True, text=True, env=merged
    ).stdout.strip()


def make_repo(parent: Path, name: str, profiles: str | None) -> Path:
    repo = parent / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "remote", "add", "origin", f"https://github.com/ranokay/{name}.git")
    agents = "# Fixture\n" + (f"Profiles: {profiles}\n" if profiles is not None else "")
    (repo / "AGENTS.md").write_text(agents, encoding="utf-8")
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init")
    return repo


GIT_BIN = shutil.which("git")
if GIT_BIN is None:
    raise RuntimeError("the tests need git on PATH")
TOOLS = sp.HookTools(interpreter=sys.executable, git=GIT_BIN)


def render(repo: Path) -> list[str]:
    changes, errors = sp.plan_all([repo], GIT_BIN, tools=TOOLS)
    return errors + sp.apply(changes)


def visible_in(repo: Path, skill: str) -> bool:
    """A skill is hidden when a rendered file names it."""
    hidden = False
    claude = repo / sp.CLAUDE_PATH
    if claude.is_file():
        hidden |= skill in json.loads(claude.read_text(encoding="utf-8")).get("skillOverrides", {})
    opencode = repo / sp.OPENCODE_PATH
    if opencode.is_file():
        hidden |= skill in json.loads(opencode.read_text(encoding="utf-8")).get("permission", {}).get("skill", {})
    return not hidden


class PolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.skills = sp.model_invocable_skills(ROOT / "skills")
        self.known = sp.profile_names(ROOT / "profiles")
        self.manifest = sp.load_manifest(ROOT / sp.MANIFEST_NAME, self.skills, self.known)

    def test_single_quoted_frontmatter_unescapes_doubled_quotes(self) -> None:
        self.assertEqual(sp.parse_frontmatter("---\ndescription: 'don''t'\n---\n")["description"], "don't")

    def test_a_swift_repository_keeps_the_swift_skills(self) -> None:
        hidden = sp.hidden_skills(self.manifest, frozenset({"universal", "swift"}))
        self.assertNotIn("write-swift", hidden)
        self.assertNotIn("periphery-scan", hidden)

    def test_folded_and_plain_frontmatter_parse(self) -> None:
        text = "---\nname: x\ndescription: >-\n  first line\n  second line\n---\nbody\n"
        self.assertEqual(sp.parse_frontmatter(text)["description"], "first line second line")
        self.assertEqual(sp.parse_frontmatter('---\ndescription: "quoted"\n---\n')["description"], "quoted")
        self.assertEqual(self.skills["modernize"], "For getting old prs up to date. Use when asked to rebase a pr or \"modernize\".")

    def test_disable_model_invocation_skills_are_not_listed_or_in_the_manifest(self) -> None:
        self.assertNotIn("implement", self.skills)
        self.assertNotIn("implement", self.manifest)
        self.assertIn("tdd", self.skills)

    def test_manifest_names_only_model_invocable_skills_and_known_profiles(self) -> None:
        self.assertEqual(self.manifest["animate"], frozenset({"web"}))
        with tempfile.TemporaryDirectory() as tmp:
            bad_skill = Path(tmp) / "bad.toml"
            bad_skill.write_text('[skills.implement]\nprofiles = ["web"]\n', encoding="utf-8")
            with self.assertRaisesRegex(sp.SkillProfileError, "not a model-invocable skill"):
                sp.load_manifest(bad_skill, self.skills, self.known)
            bad_profile = Path(tmp) / "profile.toml"
            bad_profile.write_text('[skills.animate]\nprofiles = ["rust"]\n', encoding="utf-8")
            with self.assertRaisesRegex(sp.SkillProfileError, "unknown profiles"):
                sp.load_manifest(bad_profile, self.skills, self.known)

    def test_universal_hides_ui_and_animation_skills_web_lists_them_and_global_is_in_both(self) -> None:
        universal = sp.hidden_skills(self.manifest, frozenset({"universal"}))
        web = sp.hidden_skills(self.manifest, frozenset({"universal", "web"}))
        self.assertIn("animate", universal)
        self.assertIn("ask-sonner", universal)
        self.assertNotIn("animate", web)
        self.assertNotIn("tdd", universal)
        self.assertNotIn("tdd", web)
        self.assertLess(
            sp.listing_bytes(self.skills, set(universal)),
            sp.listing_bytes(self.skills, set(web)),
        )
        self.assertLess(sp.listing_bytes(self.skills, set(web)), sp.listing_bytes(self.skills))


class RenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def test_universal_repo_hides_animation_skills_in_every_harness_file(self) -> None:
        repo = make_repo(self.tmp, "universal-fixture", "universal")
        self.assertEqual(render(repo), [])
        self.assertFalse(visible_in(repo, "animate"))
        self.assertTrue(visible_in(repo, "tdd"))
        claude = json.loads((repo / sp.CLAUDE_PATH).read_text(encoding="utf-8"))
        self.assertEqual(claude["skillOverrides"]["animate"], "user-invocable-only")
        opencode = json.loads((repo / sp.OPENCODE_PATH).read_text(encoding="utf-8"))
        self.assertEqual(opencode["permission"]["skill"]["animate"], "deny")
        self.assertFalse((repo / ".codex").exists())

    def test_web_repo_lists_animation_skills_and_global_skills_in_both(self) -> None:
        repo = make_repo(self.tmp, "web-fixture", "universal web")
        self.assertEqual(render(repo), [])
        self.assertTrue(visible_in(repo, "animate"))
        self.assertTrue(visible_in(repo, "tdd"))
        self.assertNotIn("animate", (repo / sp.CLAUDE_PATH).read_text(encoding="utf-8"))
        self.assertFalse(visible_in(repo, "periphery-scan"))

    def test_repo_without_agents_is_not_a_factory_project(self) -> None:
        repo = make_repo(self.tmp, "plain-fixture", None)
        self.assertEqual(render(repo), [])
        self.assertFalse((repo / sp.CLAUDE_PATH).exists())

    def test_profiles_line_missing_or_unknown_is_an_error(self) -> None:
        empty = make_repo(self.tmp, "empty-line", "")
        errors = sp.plan_all([empty], GIT_BIN, tools=TOOLS)[1]
        self.assertTrue(any("empty Profiles: line" in error for error in errors), errors)
        unknown = make_repo(self.tmp, "unknown-profile", "universal rust")
        errors = sp.plan_all([unknown], GIT_BIN, tools=TOOLS)[1]
        self.assertTrue(any("unknown profiles" in error for error in errors))

    def test_rendering_is_idempotent_and_leaves_no_pending_change(self) -> None:
        repo = make_repo(self.tmp, "idempotent", "universal")
        render(repo)
        changes, errors = sp.plan_all([repo], GIT_BIN, tools=TOOLS)
        self.assertEqual(errors, [])
        self.assertEqual(sp.pending(changes), [])

    def test_user_keys_in_each_rendered_file_survive(self) -> None:
        repo = make_repo(self.tmp, "keeps-user-keys", "universal")
        (repo / ".claude").mkdir()
        (repo / sp.CLAUDE_PATH).write_text(json.dumps({"model": "mine", "skillOverrides": {"tdd": "off"}}), encoding="utf-8")
        (repo / ".opencode").mkdir()
        (repo / sp.OPENCODE_PATH).write_text(json.dumps({"theme": "dark", "permission": {"bash": "ask"}}), encoding="utf-8")
        self.assertEqual(render(repo), [])
        claude = json.loads((repo / sp.CLAUDE_PATH).read_text(encoding="utf-8"))
        self.assertEqual(claude["model"], "mine")
        self.assertEqual(claude["skillOverrides"]["tdd"], "off")
        self.assertEqual(claude["skillOverrides"]["animate"], "user-invocable-only")
        opencode = json.loads((repo / sp.OPENCODE_PATH).read_text(encoding="utf-8"))
        self.assertEqual(opencode["theme"], "dark")
        self.assertEqual(opencode["permission"]["bash"], "ask")

    def test_a_user_value_for_a_factory_skill_is_a_conflict_and_is_kept(self) -> None:
        repo = make_repo(self.tmp, "conflict", "universal")
        (repo / ".claude").mkdir()
        (repo / sp.CLAUDE_PATH).write_text(json.dumps({"skillOverrides": {"animate": "on"}}), encoding="utf-8")
        errors = render(repo)
        self.assertTrue(any("skillOverrides.animate is set by you" in error for error in errors))
        claude = json.loads((repo / sp.CLAUDE_PATH).read_text(encoding="utf-8"))
        self.assertEqual(claude["skillOverrides"]["animate"], "on")

    def test_changing_profile_removes_only_the_keys_this_render_wrote(self) -> None:
        repo = make_repo(self.tmp, "profile-change", "universal")
        (repo / ".claude").mkdir()
        (repo / sp.CLAUDE_PATH).write_text(json.dumps({"model": "mine"}), encoding="utf-8")
        render(repo)
        (repo / "AGENTS.md").write_text("# Fixture\nProfiles: universal web\n", encoding="utf-8")
        self.assertEqual(render(repo), [])
        claude = json.loads((repo / sp.CLAUDE_PATH).read_text(encoding="utf-8"))
        self.assertEqual(claude["model"], "mine")
        self.assertEqual(set(claude["skillOverrides"]), {"periphery-scan", "periphery-scan-setup", "write-swift"})
        self.assertTrue(visible_in(repo, "animate"))
        opencode = json.loads((repo / sp.OPENCODE_PATH).read_text(encoding="utf-8"))
        self.assertNotIn("animate", opencode["permission"]["skill"])

    def test_a_tracked_rendered_file_is_refused_and_left_alone(self) -> None:
        repo = make_repo(self.tmp, "tracked", "universal")
        (repo / ".claude").mkdir()
        (repo / sp.CLAUDE_PATH).write_text("{}\n", encoding="utf-8")
        git(repo, "add", "-f", str(sp.CLAUDE_PATH))
        git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "track")
        errors = render(repo)
        self.assertTrue(any("tracked by git" in error for error in errors))
        self.assertEqual((repo / sp.CLAUDE_PATH).read_text(encoding="utf-8"), "{}\n")

    def test_invalid_existing_files_are_errors_and_are_not_overwritten(self) -> None:
        json_repo = make_repo(self.tmp, "invalid-json", "universal")
        (json_repo / ".claude").mkdir()
        (json_repo / sp.CLAUDE_PATH).write_text("{not json", encoding="utf-8")
        self.assertTrue(any("not valid JSON" in error for error in render(json_repo)))
        self.assertEqual((json_repo / sp.CLAUDE_PATH).read_text(encoding="utf-8"), "{not json")

    def test_exclude_block_is_written_once_in_the_common_git_dir(self) -> None:
        repo = make_repo(self.tmp, "exclude", "universal")
        render(repo)
        render(repo)
        exclude = ((repo / git(repo, "rev-parse", "--git-common-dir")) / "info" / "exclude").read_text(encoding="utf-8")
        self.assertEqual(exclude.count(sp.EXCLUDE_BEGIN), 1)
        for path in sp.RENDERED:
            self.assertIn(f"/{path.as_posix()}", exclude)
        self.assertEqual(git(repo, "status", "--porcelain", "--untracked-files=all"), "")


class BlockTests(unittest.TestCase):
    def test_splicing_a_block_leaves_the_surrounding_bytes_alone(self) -> None:
        text = "build \n\nnote"
        once = sp.replace_block(text, sp.EXCLUDE_BEGIN, sp.EXCLUDE_END, [sp.EXCLUDE_BEGIN, "/x", sp.EXCLUDE_END])
        self.assertEqual(once, f"build \n\nnote\n{sp.EXCLUDE_BEGIN}\n/x\n{sp.EXCLUDE_END}\n")
        self.assertEqual(sp.replace_block(once, sp.EXCLUDE_BEGIN, sp.EXCLUDE_END, [sp.EXCLUDE_BEGIN, "/x", sp.EXCLUDE_END]), once)

    def test_a_lone_managed_block_marker_is_an_error(self) -> None:
        text = f"{sp.EXCLUDE_BEGIN}\n/.claude/settings.local.json\n"
        with self.assertRaisesRegex(sp.SkillProfileError, "missing"):
            sp.replace_block(text, sp.EXCLUDE_BEGIN, sp.EXCLUDE_END, ["x"])

    def test_an_existing_block_is_replaced_and_removed_when_it_is_empty(self) -> None:
        text = f"a\n{sp.EXCLUDE_BEGIN}\nold\n{sp.EXCLUDE_END}\nb\n"
        replaced = sp.replace_block(text, sp.EXCLUDE_BEGIN, sp.EXCLUDE_END, [sp.EXCLUDE_BEGIN, "new", sp.EXCLUDE_END])
        self.assertEqual(replaced, f"a\n{sp.EXCLUDE_BEGIN}\nnew\n{sp.EXCLUDE_END}\nb\n")
        self.assertEqual(sp.replace_block(text, sp.EXCLUDE_BEGIN, sp.EXCLUDE_END, []), "a\nb\n")


class PlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def test_a_foreign_hook_does_not_stop_the_project_files_from_rendering(self) -> None:
        repo = make_repo(self.tmp, "foreign-hook-plan", "universal")
        hook = repo / ".git" / "hooks" / "post-checkout"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
        changes, errors = sp.plan_all([repo], GIT_BIN, tools=TOOLS)
        self.assertTrue(any("foreign post-checkout hook" in error for error in errors), errors)
        self.assertIn(repo / sp.CLAUDE_PATH, changes)

    def test_an_unwritable_hooks_directory_is_reported_and_the_project_files_still_render(self) -> None:
        repo = make_repo(self.tmp, "readonly-hooks", "universal")
        hooks = self.tmp / "readonly-hooks-dir"
        hooks.mkdir()
        git(repo, "config", "core.hooksPath", str(hooks))
        hooks.chmod(0o500)
        try:
            changes, errors = sp.plan_all([repo], GIT_BIN, tools=TOOLS)
            failures = sp.apply(changes)
            self.assertTrue(any("post-checkout" in failure for failure in failures), failures)
            self.assertTrue((repo / sp.CLAUDE_PATH).is_file())
        finally:
            hooks.chmod(0o700)

    def test_an_unprofiled_checkout_is_not_read_or_refused(self) -> None:
        repo = make_repo(self.tmp, "unprofiled-broken-settings", None)
        (repo / ".claude").mkdir()
        (repo / sp.CLAUDE_PATH).write_text("{not json", encoding="utf-8")
        self.assertEqual(render(repo), [])
        self.assertEqual((repo / sp.CLAUDE_PATH).read_text(encoding="utf-8"), "{not json")

    def test_removing_the_profiles_line_clears_what_was_rendered(self) -> None:
        repo = make_repo(self.tmp, "stale-profiles", "universal")
        self.assertEqual(render(repo), [])
        (repo / "AGENTS.md").write_text("# Fixture\n", encoding="utf-8")
        self.assertEqual(render(repo), [])
        self.assertFalse((repo / sp.CLAUDE_PATH).exists())
        exclude = repo / ".git" / "info" / "exclude"
        self.assertNotIn(sp.EXCLUDE_BEGIN, exclude.read_text(encoding="utf-8") if exclude.exists() else "")

    def test_an_info_string_line_inside_a_fence_does_not_close_it(self) -> None:
        repo = make_repo(self.tmp, "fence-info", "universal")
        (repo / "AGENTS.md").write_text("# Fixture\n```\n```bash\nProfiles: web\n```\nProfiles: universal\n", encoding="utf-8")
        self.assertEqual(sp.checkout_profiles(repo, sp.profile_names(ROOT / "profiles")), frozenset({"universal"}))

    def test_an_unclosed_code_fence_is_an_error_not_a_silent_skip(self) -> None:
        repo = make_repo(self.tmp, "unclosed-fence", "universal")
        (repo / "AGENTS.md").write_text("# Fixture\n```\nProfiles: web\nProfiles: universal\n", encoding="utf-8")
        with self.assertRaisesRegex(sp.SkillProfileError, "unclosed code fence"):
            sp.checkout_profiles(repo, sp.profile_names(ROOT / "profiles"))

    def test_an_unclosed_fence_is_an_error_even_without_a_profiles_line(self) -> None:
        repo = make_repo(self.tmp, "unclosed-empty", "universal")
        (repo / "AGENTS.md").write_text("# Fixture\n```\nexample only\n", encoding="utf-8")
        with self.assertRaisesRegex(sp.SkillProfileError, "unclosed code fence"):
            sp.checkout_profiles(repo, sp.profile_names(ROOT / "profiles"))

    def test_an_indented_four_space_fence_is_content_not_a_closer(self) -> None:
        repo = make_repo(self.tmp, "fence-four-space", "universal")
        (repo / "AGENTS.md").write_text("# Fixture\n```\n    ```\nProfiles: web\n```\nProfiles: universal\n", encoding="utf-8")
        self.assertEqual(sp.checkout_profiles(repo, sp.profile_names(ROOT / "profiles")), frozenset({"universal"}))

    def test_indented_and_tilde_fences_follow_commonmark(self) -> None:
        repo = make_repo(self.tmp, "fences-commonmark", "universal")
        (repo / "AGENTS.md").write_text(
            "# Fixture\n   ```\nProfiles: web\n   ```\n~~~\nProfiles: swift\n~~~\nProfiles: universal\n",
            encoding="utf-8",
        )
        self.assertEqual(sp.checkout_profiles(repo, sp.profile_names(ROOT / "profiles")), frozenset({"universal"}))

    def test_a_profiles_line_inside_a_code_fence_is_not_the_declaration(self) -> None:
        repo = make_repo(self.tmp, "fenced-profiles", "universal")
        (repo / "AGENTS.md").write_text("# Fixture\n```\nProfiles: web\n```\nProfiles: universal\n", encoding="utf-8")
        self.assertEqual(sp.checkout_profiles(repo, sp.profile_names(ROOT / "profiles")), frozenset({"universal"}))


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        (self.home / ".agents").symlink_to(ROOT)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def test_hook_is_installed_and_a_foreign_hook_is_refused(self) -> None:
        repo = make_repo(self.tmp, "hooked", "universal")
        render(repo)
        hook = (repo / git(repo, "rev-parse", "--git-common-dir")) / "hooks" / "post-checkout"
        self.assertEqual(hook.read_text(encoding="utf-8"), sp.hook_text(TOOLS))
        self.assertTrue(os.access(hook, os.X_OK))

        foreign = make_repo(self.tmp, "foreign", "universal")
        foreign_hook = (foreign / git(foreign, "rev-parse", "--git-common-dir")) / "hooks" / "post-checkout"
        foreign_hook.parent.mkdir(parents=True, exist_ok=True)
        foreign_hook.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
        errors = render(foreign)
        self.assertTrue(any("foreign post-checkout hook; not overwriting" in error for error in errors))
        self.assertEqual(foreign_hook.read_text(encoding="utf-8"), "#!/bin/sh\necho mine\n")

    def test_core_hooks_path_is_respected(self) -> None:
        repo = make_repo(self.tmp, "hooks-path", "universal")
        git(repo, "config", "core.hooksPath", ".githooks")
        render(repo)
        self.assertEqual((repo / ".githooks" / "post-checkout").read_text(encoding="utf-8"), sp.hook_text(TOOLS))
        self.assertFalse(((repo / git(repo, "rev-parse", "--git-common-dir")) / "hooks" / "post-checkout").exists())

    def run_hook(self, cwd: Path, *args: str, home: Path | None = None) -> subprocess.CompletedProcess:
        env = {**os.environ, "HOME": str(home or self.home)}
        return subprocess.run(["/bin/sh", "-c", sp.hook_text(TOOLS), "hook", *args], cwd=cwd, env=env, capture_output=True, text=True)  # nosec B603  # noqa: S603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.dangerous-subprocess-use.dangerous-subprocess-use -- argv list; /bin/sh runs only the hook text this module generates

    def test_hook_renders_on_creation_only_and_never_fails(self) -> None:
        repo = make_repo(self.tmp, "hook-run", "universal")
        zero = "0" * 40
        sha = git(repo, "rev-parse", "HEAD")
        self.assertEqual(self.run_hook(repo, zero, sha, "1").returncode, 0)
        self.assertTrue((repo / sp.CLAUDE_PATH).is_file())
        (repo / sp.CLAUDE_PATH).unlink()
        self.assertEqual(self.run_hook(repo, sha, sha, "1").returncode, 0)
        self.assertFalse((repo / sp.CLAUDE_PATH).exists(), "a branch switch must not render")

    def test_hook_failure_is_a_warning_and_exits_zero(self) -> None:
        repo = make_repo(self.tmp, "hook-fail", "universal")
        broken_home = self.tmp / "no-agents"
        broken_home.mkdir()
        result = self.run_hook(repo, "0" * 40, "abc", "1", home=broken_home)
        self.assertEqual(result.returncode, 0)
        self.assertIn("skill visibility was not rendered", result.stderr)

    def test_git_worktree_add_renders_the_new_worktree_under_a_minimal_path(self) -> None:
        repo = make_repo(self.tmp, "worktree-source", "universal")
        render(repo)
        installed = (repo / ".git" / "hooks" / "post-checkout").read_text(encoding="utf-8")
        self.assertIn(shlex.quote(sys.executable), installed)
        self.assertIn(shlex.quote(TOOLS.git), installed)
        self.assertNotRegex(installed, r"(^|\s)python3\s")
        worktree = self.tmp / "worktree-new"
        minimal = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", **GIT_ENV}
        subprocess.run(  # nosec B603  # noqa: S603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.dangerous-subprocess-use.dangerous-subprocess-use -- argv list, no shell; GIT_BIN is the absolute git resolved before the tests
            [GIT_BIN, "-C", str(repo), "worktree", "add", "-q", str(worktree), "-b", "feature"],
            check=True,
            capture_output=True,
            text=True,
            env=minimal,
        )
        self.assertTrue((worktree / sp.CLAUDE_PATH).is_file(), "the worktree was not rendered")
        self.assertFalse(visible_in(worktree, "animate"))
        self.assertTrue(visible_in(worktree, "tdd"))


class BootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        (self.home / "Developer").mkdir(parents=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def test_check_reports_unrendered_checkouts_and_worktrees_until_applied(self) -> None:
        repo = make_repo(self.home / "Developer", "bootstrap-fixture", "universal")
        worktree = self.tmp / "bootstrap-worktree"
        git(repo, "worktree", "add", "-q", str(worktree), "-b", "feature")
        pending = bootstrap.skill_profile_errors(self.home, apply=False)
        self.assertTrue(any(f"{worktree / sp.CLAUDE_PATH}" in error for error in pending), pending)
        self.assertEqual(bootstrap.skill_profile_errors(self.home, apply=True), [])
        self.assertEqual(bootstrap.skill_profile_errors(self.home, apply=False), [])
        self.assertFalse(visible_in(worktree, "animate"))

    def test_a_worktree_whose_path_is_missing_is_an_error(self) -> None:
        repo = make_repo(self.home / "Developer", "missing-worktree", "universal")
        worktree = self.tmp / "gone"
        git(repo, "worktree", "add", "-q", str(worktree), "-b", "gone")
        shutil.rmtree(worktree)
        errors = bootstrap.skill_profile_errors(self.home, apply=False)
        self.assertTrue(any("worktree path is missing" in error for error in errors), errors)


    def test_an_ambiguous_canonical_clone_makes_bootstrap_exit_one(self) -> None:
        developer = self.home / "Developer"
        for name in ("first", "second"):
            repo = developer / name
            repo.mkdir()
            git(repo, "init", "-q", "-b", "main")
            git(repo, "remote", "add", "origin", "https://github.com/ranokay/same-repo.git")
            git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "init")
        run = subprocess.run(  # nosec B603  # noqa: S603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit, python.lang.security.dangerous-subprocess-use.dangerous-subprocess-use -- argv list, no shell; sys.executable runs this checkout's bootstrap.py against a fixture home
            [sys.executable, str(ROOT / "scripts" / "bootstrap.py"), "--skill-profiles", "--home", str(self.home)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("ambiguous canonical clone", run.stderr)


if __name__ == "__main__":
    unittest.main()
