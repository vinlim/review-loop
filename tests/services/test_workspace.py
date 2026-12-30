import os
import subprocess
from dataclasses import replace
from pathlib import Path

from review_loop.adapters.git_cli import GitCli
from review_loop.adapters.process import SubprocessRunner
from review_loop.services.workspace import WorkspaceProblem, prepare_workspace
from review_loop.types.run import Budgets, Run, RunState
from tests.fakes.git import FakeGit
from tests.fakes.process import FakeProcessRunner


def run_for(pr=1004):
    return Run(id=f"webapp-{pr}-x", repo="webapp", pr_number=pr, pr_url="u", pr_author="vinlim", head_ref="claude/x",
               base_ref="main", head_sha="h" * 40, base_sha="b" * 40, merge_base_sha="m" * 40, state=RunState.PREPARING,
               budgets=Budgets(7, 2, 1), versions={})


def make(settings, tmp_path):
    log = []
    git, process = FakeGit(log), FakeProcessRunner(log)
    process.script(["bash", ".claude/worktree-setup.sh"])
    repo = settings.repositories["webapp"]
    return log, git, process, repo


def sh(cwd, *argv):
    return subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def real_checkout(local: Path, origin: Path) -> str:
    """A registered checkout: `main` and the PR head on a bare origin, per-worktree config on. Returns the head sha."""
    sh(local.parent, "git", "init", "--bare", "-q", "-b", "main", str(origin))
    sh(local, "git", "init", "-q", "-b", "main")
    sh(local, "git", "config", "user.email", "t@example.com")
    sh(local, "git", "config", "user.name", "t")
    sh(local, "git", "config", "extensions.worktreeConfig", "true")
    sh(local, "git", "commit", "-q", "--allow-empty", "-m", "base")
    sh(local, "git", "remote", "add", "origin", str(origin))
    sh(local, "git", "push", "-q", "origin", "main", "main:claude/x")
    return sh(local, "git", "rev-parse", "HEAD")


def test_prepare_fetches_adds_the_worktree_then_runs_the_prepare_command_in_a_guarded_environment(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    base_env = {"PATH": "/usr/bin", "GH_TOKEN": "secret", "DB_URL": "pgsql://x", "DB_HOST": "h", "HOME": "/h", "CLAUDE_CODE_OAUTH_TOKEN": "t"}

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state",
                               base_env=base_env, changed_paths=["app/Foo.php"])

    assert result.ok
    expected_path = str(repo.worktree_root / "webapp-1004")
    assert log == [("git", "fetch"), ("git", "worktree_add"), ("git", "set_worktree_push_url"), ("process", ["bash", ".claude/worktree-setup.sh"])]
    assert git.calls[0] == ("fetch", str(repo.local_path), "origin", ["main", "claude/x"])
    assert git.calls[1] == ("worktree_add", str(repo.local_path), expected_path, "review-loop/pr-1004", "h" * 40)
    assert git.calls[2] == ("set_worktree_push_url", expected_path, "origin", "DISABLED")
    prepare_call = process.calls[0]
    assert prepare_call["cwd"] == expected_path
    env = prepare_call["env"]
    assert env["PATH"].startswith(str(tmp_path / "state" / "shims") + ":")
    assert "GH_TOKEN" not in env and "DB_URL" not in env and "DB_HOST" not in env and env["HOME"] == "/h"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env["GIT_CONFIG_KEY_0"] == "remote.origin.pushurl" and env["GIT_CONFIG_VALUE_0"] == "DISABLED"
    assert (tmp_path / "state" / "shims" / "gh").exists()
    assert result.value.path == expected_path and result.value.local_branch == "review-loop/pr-1004"


def test_prepare_commands_see_the_configured_environment_with_the_pull_request_number(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    repo = replace(repo, workspace=replace(repo.workspace, env={"DB_DATABASE": "webapp_test_{pr}"}))

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state",
                               base_env={"PATH": "/usr/bin", "DB_DATABASE": "webapp"}, changed_paths=[])

    assert result.ok
    assert process.calls[0]["env"]["DB_DATABASE"] == "webapp_test_1004"


def test_prepare_refuses_pushes_from_its_worktree_and_leaves_the_main_checkout_push_url_alone(settings, tmp_path):
    repo = settings.repositories["webapp"]
    head = real_checkout(repo.local_path, tmp_path / "origin.git")
    main_push_url = sh(repo.local_path, "git", "remote", "get-url", "--push", "--all", "origin")
    process = FakeProcessRunner()
    process.script(["bash", ".claude/worktree-setup.sh"])

    result = prepare_workspace(replace(run_for(), head_sha=head), repo, git=GitCli(SubprocessRunner(), env={"PATH": os.environ["PATH"]}),
                               process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"}, changed_paths=[])

    assert result.ok
    assert sh(repo.local_path, "git", "remote", "get-url", "--push", "--all", "origin") == main_push_url
    push = subprocess.run(["git", "push", "-q", "origin", "HEAD:refs/heads/leak"], cwd=result.value.path, capture_output=True, text=True)
    assert push.returncode != 0
    assert sh(repo.local_path, "git", "ls-remote", "origin", "refs/heads/leak") == ""


def test_prepare_runs_the_extra_command_only_when_a_changed_path_matches(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    process.script(["bash", ".claude/worktree-setup.sh", "--js"])

    prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                      changed_paths=["resources/js/app.ts"])
    js_calls = [call for call in process.calls if call["argv"][-1] == "--js"]
    assert len(js_calls) == 1

    log.clear(); process.calls.clear()
    prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                      changed_paths=["app/Foo.php"])
    assert not [call for call in process.calls if call["argv"][-1] == "--js"]


def test_an_existing_worktree_is_reset_to_the_head_when_clean(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    path = str(repo.worktree_root / "webapp-1004")
    git.worktrees.add(path)
    git.branches[path] = "review-loop/pr-1004"

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=[])

    assert result.ok
    assert ("reset_hard", path, "h" * 40) in git.calls
    assert not any(call[0] == "worktree_add" for call in git.calls)


def test_a_dirty_worktree_pauses_with_workspace_dirty_and_touches_nothing(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    path = str(repo.worktree_root / "webapp-1004")
    git.worktrees.add(path)
    git.branches[path] = "review-loop/pr-1004"
    git.clean[path] = False

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=[])

    assert not result.ok and result.error == WorkspaceProblem.DIRTY
    assert not any(call[0] in ("reset_hard", "worktree_add") for call in git.calls)
    assert process.calls == []


def test_a_failing_prepare_command_is_reported_not_ignored(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    process.scripts.clear()
    process.script(["bash", ".claude/worktree-setup.sh"], exit_code=1, stderr="composer: not found")

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=[])

    assert not result.ok and result.error == WorkspaceProblem.PREPARE_FAILED


def test_a_failing_prepare_writes_a_log_with_the_command_its_exit_code_and_output_then_runs_nothing_else(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    process.scripts.clear()
    process.script(["bash", ".claude/worktree-setup.sh"], exit_code=1, stdout="composer install", stderr="composer: not found")
    log_path = tmp_path / "prepare-1.log"

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=["resources/js/app.ts"], log_path=log_path)

    assert not result.ok and result.error == WorkspaceProblem.PREPARE_FAILED
    assert log_path.read_text() == "$ bash .claude/worktree-setup.sh\nexit 1\ncomposer install\ncomposer: not found"
    assert len(process.calls) == 1


def test_a_successful_prepare_writes_its_log_too_one_block_per_command(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    process.scripts.clear()
    process.script(["bash", ".claude/worktree-setup.sh"], stdout="dependencies installed")
    log_path = tmp_path / "prepare-1.log"

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=["resources/js/app.ts"], log_path=log_path)

    assert result.ok
    assert log_path.read_text() == ("$ bash .claude/worktree-setup.sh\nexit 0\ndependencies installed\n\n"
                                    "$ bash .claude/worktree-setup.sh --js\nexit 0\ndependencies installed\n")


def test_a_timed_out_prepare_command_fails_the_preparation_and_is_marked_in_the_log(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    process.scripts.clear()
    process.script(["bash", ".claude/worktree-setup.sh"], exit_code=-1, timed_out=True, stdout="downloading vendor packages")
    log_path = tmp_path / "prepare-1.log"

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=[], log_path=log_path)

    assert not result.ok and result.error == WorkspaceProblem.PREPARE_FAILED
    assert log_path.read_text().startswith("$ bash .claude/worktree-setup.sh\nexit -1 (timed out)\ndownloading vendor packages")


def test_the_shims_directory_holds_the_empty_git_and_gh_configuration_the_environment_points_at(tmp_path):
    from review_loop.services.workspace import ensure_shims

    shims = ensure_shims(tmp_path / "state")

    assert (shims / "empty-gitconfig").exists() and (shims / "empty-gh-config").is_dir()


def test_a_fallback_check_script_counts_as_a_registered_script(settings):
    import dataclasses

    from review_loop.services.workspace import registered_script_files

    repo = settings.repositories["webapp"]
    repo = dataclasses.replace(repo, verification=dataclasses.replace(repo.verification, fallback=[["scripts/full-suite.sh"]]))

    assert "scripts/full-suite.sh" in registered_script_files(repo)


def test_a_dirty_worktree_holding_exactly_the_loops_unverified_fix_is_discarded_and_kept_as_a_patch(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    path = str(repo.worktree_root / "webapp-1004")
    git.worktrees.add(path)
    git.branches[path] = "review-loop/pr-1004"
    git.heads[path] = "o" * 40  # the old head the fix was made on
    git.clean[path] = False
    git.working_trees[path] = "f" * 40
    git.diff_text = "diff --git a/app/X.php b/app/X.php\n+the unverified fix\n"
    patch = tmp_path / "runs" / "webapp-1004-x" / "discarded-fix-1.patch"

    recorded = []

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=[], loop_tree="f" * 40, discarded_patch_path=patch,
                               on_discard=lambda written: recorded.append((written, [call[0] for call in git.calls])))

    assert result.ok and result.value.discarded_patch == str(patch)
    assert patch.read_text() == git.diff_text and ("write_patch", path, "o" * 40, "f" * 40, str(patch)) in git.calls
    names = [call[0] for call in git.calls]
    assert names.index("write_patch") < names.index("stage_all") < names.index("reset_hard") and ("reset_hard", path, "h" * 40) in git.calls
    assert recorded == [(str(patch), names[:names.index("write_patch") + 1])], "the receipt is recorded before staging or the reset"


def test_a_dirty_worktree_that_is_not_exactly_the_loops_fix_still_pauses_and_its_index_is_untouched(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    path = str(repo.worktree_root / "webapp-1004")
    git.worktrees.add(path)
    git.branches[path] = "review-loop/pr-1004"
    git.clean[path] = False
    git.working_trees[path] = "x" * 40  # someone edited the tree after the loop left it

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=[], loop_tree="f" * 40, discarded_patch_path=tmp_path / "p.patch")

    assert not result.ok and result.error == WorkspaceProblem.DIRTY
    assert not any(call[0] in ("stage_all", "reset_hard", "write_patch") for call in git.calls)
    assert not (tmp_path / "p.patch").exists()


def test_a_clean_worktree_holding_someone_elses_commit_is_never_reset(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    path = str(repo.worktree_root / "webapp-1004")
    git.worktrees.add(path)
    git.branches[path] = "review-loop/pr-1004"
    git.heads[path] = "u" * 40  # a person committed in the worktree; git reports it clean
    git.working_trees[path] = "x" * 40

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=[], loop_tree="f" * 40, discarded_patch_path=tmp_path / "p.patch")

    assert not result.ok and result.error == WorkspaceProblem.UNEXPECTED_COMMIT
    assert not any(call[0] in ("reset_hard", "stage_all", "write_patch") for call in git.calls) and git.heads[path] == "u" * 40
    assert process.calls == []


def test_a_clean_worktree_left_at_an_earlier_head_of_the_pull_request_is_reset_to_the_adopted_head(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    path = str(repo.worktree_root / "webapp-1004")
    git.worktrees.add(path)
    git.branches[path] = "review-loop/pr-1004"
    git.heads[path] = "e" * 40  # where an earlier run of this pull request ended; the branch has moved on since
    git.ancestors["h" * 40] = {"e" * 40}

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=[])

    assert result.ok and ("reset_hard", path, "h" * 40) in git.calls
    assert ("is_ancestor", path, "e" * 40, "h" * 40) in git.calls


def test_a_clean_worktree_at_the_loops_own_commit_is_reset_to_the_adopted_head(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    path = str(repo.worktree_root / "webapp-1004")
    git.worktrees.add(path)
    git.branches[path] = "review-loop/pr-1004"
    git.heads[path] = "c" * 40  # the loop's verified commit, whose tree is the loop's snapshot
    git.working_trees[path] = "f" * 40

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=[], loop_tree="f" * 40, discarded_patch_path=tmp_path / "p.patch")

    assert result.ok and ("reset_hard", path, "h" * 40) in git.calls


def test_without_a_snapshot_a_clean_worktree_is_reset_only_from_a_commit_the_run_recorded(settings, tmp_path):
    def prepare_from(head):
        log, git, process, repo = make(settings, tmp_path)
        path = str(repo.worktree_root / "webapp-1004")
        git.worktrees.add(path)
        git.branches[path] = "review-loop/pr-1004"
        git.heads[path] = head
        result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                                   changed_paths=[], own_heads={"a" * 40, "c" * 40})
        return result, any(call[0] == "reset_hard" for call in git.calls)

    prepared_head, reset = prepare_from("a" * 40)
    assert prepared_head.ok and reset
    own_commit, reset = prepare_from("c" * 40)
    assert own_commit.ok and reset
    foreign, reset = prepare_from("u" * 40)
    assert not foreign.ok and foreign.error == WorkspaceProblem.UNEXPECTED_COMMIT and not reset


def test_a_teardown_script_counts_as_a_registered_script(settings):
    import dataclasses

    from review_loop.services.workspace import registered_script_files

    repo = settings.repositories["webapp"]
    repo = dataclasses.replace(repo, workspace=dataclasses.replace(repo.workspace, teardown=[["bash", ".claude/worktree-teardown.sh"]]))

    assert ".claude/worktree-teardown.sh" in registered_script_files(repo)


def test_a_folder_that_is_not_a_worktree_pauses_with_its_files_as_they_are(settings, tmp_path):
    """An editor can make the folder again after a cleanup removed the worktree."""
    log, git, process, repo = make(settings, tmp_path)
    left = repo.worktree_root / "webapp-1004" / "notes.txt"
    left.parent.mkdir(parents=True)
    left.write_text("mine\n")

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"}, changed_paths=[])

    assert result.error == WorkspaceProblem.FOREIGN and left.read_text() == "mine\n"
    assert process.calls == [] and "worktree_add" not in [call[0] for call in git.calls]


def test_a_change_the_patch_would_not_hold_pauses_instead_of_being_discarded_with_the_loops_fix(settings, tmp_path):
    log, git, process, repo = make(settings, tmp_path)
    path = str(repo.worktree_root / "webapp-1004")
    git.worktrees.add(path)
    git.branches[path], git.clean[path], git.working_trees[path] = "review-loop/pr-1004", False, "f" * 40
    git.missing = ["notes.py"]

    result = prepare_workspace(run_for(), repo, git=git, process=process, state_dir=tmp_path / "state", base_env={"PATH": "/usr/bin"},
                               changed_paths=[], loop_tree="f" * 40, discarded_patch_path=tmp_path / "fix.patch")

    assert result.error == WorkspaceProblem.DIRTY
    assert not any(call[0] in ("write_patch", "stage_all", "reset_hard") for call in git.calls)


def test_a_worktree_whose_cleanup_was_killed_is_put_back_before_a_new_one_could_replace_it(settings, tmp_path):
    repo = settings.repositories["webapp"]
    head = real_checkout(repo.local_path, tmp_path / "origin.git")
    git, process = GitCli(SubprocessRunner(), env={"PATH": os.environ["PATH"]}), FakeProcessRunner()
    process.script(["bash", ".claude/worktree-setup.sh"])
    path = repo.worktree_root / "webapp-1004"
    git.worktree_add(str(repo.local_path), str(path), "review-loop/pr-1004", head)
    (path / "notes.txt").write_text("mine\n")
    path.rename(f"{path}.leaving")

    result = prepare_workspace(replace(run_for(), head_sha=head), repo, git=git, process=process, state_dir=tmp_path / "state",
                               base_env={"PATH": "/usr/bin"}, changed_paths=[])

    assert result.error == WorkspaceProblem.DIRTY and (path / "notes.txt").read_text() == "mine\n"
