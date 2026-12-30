"""What a finished run gives back, judged on real git: only what the pull request or a saved patch still holds is deleted."""

import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from review_loop.adapters.git_cli import GitCli
from review_loop.adapters.process import SubprocessRunner
from review_loop.repositories import phases as phases_repo
from review_loop.repositories import runs as runs_repo
from review_loop.repositories import verification as verification_repo
from review_loop.repositories.db import connect, migrate
from review_loop.services.cleanup import clean_up
from review_loop.services.phase_support import Deps
from review_loop.types.run import Budgets, Run, RunState
from tests.fakes.clock import FakeClock
from tests.fakes.process import FakeProcessRunner
from tests.fakes.transcripts import FakeTranscripts
from tests.services.test_workspace import real_checkout, sh


WORKTREE = "state/worktrees/webapp-1004"


@pytest.fixture(scope="module")
def scene(tmp_path_factory):
    """Pull request 1004 as its run left it: a bare origin, the registered checkout, and the worktree the run worked in."""
    root = tmp_path_factory.mktemp("scene")
    local, worktree = root / "webapp", root / WORKTREE
    local.mkdir()
    real_checkout(local, root / "origin.git")
    (local / "scripts").mkdir()
    (local / "scripts" / "teardown.sh").write_text("dropdb\n")
    (local / "app.py").write_text("one\n")
    (local / ".gitignore").write_text("vendor/\n")
    sh(local, "git", "add", ".")
    sh(local, "git", "commit", "-q", "-m", "base files")
    sh(local, "git", "push", "-q", "origin", "main")
    sh(local, "git", "worktree", "add", "-q", "-B", "review-loop/pr-1004", str(worktree), "main")
    (worktree / "app.py").write_text("two\n")
    sh(worktree, "git", "commit", "-q", "-am", "the change")
    sh(worktree, "git", "push", "-q", "origin", "HEAD:claude/x")
    return root


def copy_scene(scene, root):
    """Git keeps absolute paths in three files of a checkout with one worktree."""
    shutil.copytree(scene, root, dirs_exist_ok=True)
    for name in ("webapp/.git/config", "webapp/.git/worktrees/webapp-1004/gitdir", f"{WORKTREE}/.git"):
        (root / name).write_text((root / name).read_text().replace(str(scene), str(root)))


class Finished:
    """One test's own copy of the scene, with the run recorded as complete."""

    def __init__(self, settings, tmp_path, scene):
        copy_scene(scene, tmp_path)
        configured = settings.repositories["webapp"]
        self.origin, self.local, self.path = tmp_path / "origin.git", configured.local_path, tmp_path / WORKTREE
        self.git = GitCli(SubprocessRunner(), {"PATH": os.environ["PATH"]})
        base, self.head = sh(self.path, "git", "rev-parse", "main", "HEAD").splitlines()
        self.process = FakeProcessRunner()
        self.transcripts = FakeTranscripts({str(self.path): {"sess-fix", "opened-by-hand"}})
        self.conn = connect(":memory:")
        migrate(self.conn)
        self.deps = Deps(settings=replace(settings, repositories={"webapp": replace(configured, remote=str(self.origin))}), conn=self.conn,
                         git=self.git, github=None, process=self.process, clock=FakeClock(), agents={}, prompts_dir=tmp_path,
                         schemas_dir=tmp_path, base_env={"PATH": "/usr/bin"}, runs_dir=tmp_path / "runs",
                         find_author_session=lambda *args: "", transcripts=self.transcripts)
        self.run = Run(id="webapp-1004-1", repo="webapp", pr_number=1004, pr_url="https://github.com/acme/webapp/pull/1004", pr_author="vinlim",
                       head_ref="claude/x", base_ref="main", head_sha=self.head, base_sha=base, merge_base_sha=base, state=RunState.COMPLETE,
                       budgets=Budgets(7, 2, 1), versions={}, worktree_path=str(self.path), created_at="t", updated_at="t",
                       extra={"remote_head": self.head, "loop_tree": self.tree()})
        runs_repo.create_run(self.conn, self.run)
        phases_repo.finish_attempt(self.conn, phases_repo.record_attempt(self.conn, self.run.id, "fix", 1, 1, "t"), "ok", "t", "sess-fix")

    def commit(self, message):
        sh(self.path, "git", "add", "-A")
        sh(self.path, "git", "commit", "-q", "-m", message)
        return sh(self.path, "git", "rev-parse", "HEAD")

    def push(self):
        sh(self.path, "git", "push", "-q", "origin", "HEAD:claude/x")

    def tree(self):
        return self.git.working_tree_hash(str(self.path))

    def record(self, **extra):
        self.run.extra.update(extra)
        runs_repo.save_run(self.conn, self.run)

    def configure(self, **workspace):
        repo = self.deps.settings.repositories["webapp"]
        self.deps.settings.repositories["webapp"] = replace(repo, workspace=replace(repo.workspace, **workspace))

    def clean_up(self, dry_run=False):
        return clean_up(self.deps, runs_repo.get_run(self.conn, self.run.id), dry_run=dry_run)

    def recorded(self):
        return runs_repo.get_run(self.conn, self.run.id)

    def assert_kept(self, result, reason):
        """Kept means all of it: the folder, what teardown would drop, and the transcripts."""
        assert result.worktree == "kept" and reason in result.detail, result
        assert self.git.worktree_exists(str(self.path)) and self.transcripts.sessions[str(self.path)] == {"sess-fix", "opened-by-hand"}
        assert self.recorded().extra["worktree_cleanup"] == {"status": "kept", "detail": result.detail}

    def assert_removed(self, result, moved_aside=True):
        assert result.worktree == "removed", result
        assert not self.path.exists() and list(self.path.parent.rglob("*")) == ([self.path.parent / ".removing"] if moved_aside else [])
        assert "webapp-1004" not in sh(self.local, "git", "worktree", "list")
        assert self.transcripts.sessions[str(self.path)] == {"opened-by-hand"}
        assert self.recorded().extra["worktree_cleanup"] == {"status": "removed", "detail": result.detail}


@pytest.fixture
def finished(settings, tmp_path, scene):
    return Finished(settings, tmp_path, scene)


# --- nothing in it but the pull request's commit: it goes -----------------------------------------------------------

def test_a_worktree_holding_only_the_pull_requests_commit_goes_with_its_ignored_files_and_transcripts(finished):
    (finished.path / "vendor").mkdir()
    (finished.path / "vendor" / "autoload.php").write_text("built")

    result = finished.clean_up()

    finished.assert_removed(result)
    assert result.detail == "" and result.transcripts.count == 1
    assert "review-loop/pr-1004" in sh(finished.local, "git", "branch"), "the branch stays"


def test_a_worktree_behind_the_pull_request_goes_too(finished):
    (finished.path / "app.py").write_text("three\n")
    newer = finished.commit("pushed by someone else")
    finished.push()
    sh(finished.path, "git", "reset", "-q", "--hard", finished.head)
    finished.record(remote_head=newer)

    finished.assert_removed(finished.clean_up())


def test_a_push_the_run_never_recorded_counts_even_after_others_pushed_on_top(finished, tmp_path):
    (finished.path / "app.py").write_text("three\n")
    finished.commit("pushed, then the coordinator died")
    finished.push()
    sh(tmp_path, "git", "clone", "-q", "-b", "claude/x", str(finished.origin), "elsewhere")
    sh(tmp_path / "elsewhere", "git", "-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-q", "--allow-empty", "-m", "on top")
    sh(tmp_path / "elsewhere", "git", "push", "-q")

    result = finished.clean_up()

    finished.assert_removed(result)
    assert result.detail == "", "nothing had to be saved"


# --- only the loop's own unfinished fix: saved as a patch, then it goes ----------------------------------------------

def applied_to_the_pull_request(finished, patch):
    sh(finished.local, "git", "checkout", "-q", "--detach", finished.head)
    sh(finished.local, "git", "apply", "--index", patch)
    return sh(finished.local, "git", "write-tree")


def test_an_uncommitted_fix_of_the_loops_own_is_saved_whole_before_the_worktree_goes(finished):
    (finished.path / "app.py").write_text("half a fix\n")
    (finished.path / "new.py").write_text("a file the fix added\n")
    finished.record(loop_tree=finished.tree())
    unfinished = finished.tree()

    result = finished.clean_up()

    finished.assert_removed(result)
    [patch] = finished.recorded().extra["discarded_fix_patches"]
    assert result.detail == f"unpushed changes saved as {patch}"
    assert applied_to_the_pull_request(finished, patch) == unfinished


def test_what_an_interrupted_fix_left_is_saved_the_same_way(finished):
    (finished.path / "app.py").write_text("cut off mid-ed")
    finished.record(fix_tree=finished.tree())
    unfinished = finished.tree()

    finished.assert_removed(finished.clean_up())

    [patch] = finished.recorded().extra["discarded_fix_patches"]
    assert applied_to_the_pull_request(finished, patch) == unfinished


def test_a_fix_committed_but_stopped_before_its_push_is_saved_the_same_way(finished):
    (finished.path / "app.py").write_text("a verified fix\n")
    finished.commit("fix: withheld by a stop")
    finished.record(loop_tree=finished.tree())
    unfinished = finished.tree()

    finished.assert_removed(finished.clean_up())

    [patch] = finished.recorded().extra["discarded_fix_patches"]
    assert applied_to_the_pull_request(finished, patch) == unfinished


def test_a_fix_an_earlier_run_of_the_pull_request_left_is_recognised_as_the_loops_own(finished):
    (finished.path / "app.py").write_text("half a fix\n")
    finished.record(loop_tree=finished.tree())
    later = replace(finished.run, id="webapp-1004-2", state=RunState.CANCELLED, worktree_path="", created_at="u", extra={"remote_head": finished.head})
    runs_repo.create_run(finished.conn, later)

    result = clean_up(finished.deps, later)

    assert result.worktree == "removed" and not finished.path.exists()
    assert runs_repo.get_run(finished.conn, later.id).worktree_path == str(finished.path), "show can say where it was"


# --- anything else: it stays, untouched, with the reason ----------------------------------------------------------

def test_an_edit_the_loop_did_not_make_keeps_the_worktree_as_it_is(finished):
    (finished.path / "app.py").write_text("half a fix\n")
    finished.record(loop_tree=finished.tree())
    (finished.path / "notes.txt").write_text("mine\n")
    before = sh(finished.path, "git", "status", "--porcelain")

    result = finished.clean_up()

    finished.assert_kept(result, "changes review-loop did not make")
    assert sh(finished.path, "git", "status", "--porcelain") == before and (finished.path / "notes.txt").read_text() == "mine\n"
    assert "discarded_fix_patches" not in finished.recorded().extra


def test_a_commit_someone_made_in_the_worktree_keeps_it(finished):
    (finished.path / "app.py").write_text("my own idea\n")
    finished.commit("mine")

    finished.assert_kept(finished.clean_up(), "changes review-loop did not make")


def test_verified_commits_the_configuration_held_back_keep_the_worktree(finished):
    (finished.path / "app.py").write_text("a verified fix\n")
    sha = finished.commit("fix: push_verified_fixes is off")
    finished.record(loop_tree=finished.tree(), unpushed_commits=[sha])

    finished.assert_kept(finished.clean_up(), "were not pushed")


def test_a_worktree_switched_to_another_branch_is_kept(finished):
    sh(finished.path, "git", "switch", "-q", "-c", "mine")

    finished.assert_kept(finished.clean_up(), "mine is checked out there")


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_an_edit_git_was_told_to_overlook_keeps_the_worktree(finished, flag):
    sh(finished.path, "git", "update-index", flag, "app.py")
    (finished.path / "app.py").write_text("hours of work\n")

    finished.assert_kept(finished.clean_up(), "git would not report a change in app.py")


def test_an_untracked_file_the_users_git_settings_hide_keeps_the_worktree(finished):
    sh(finished.local, "git", "config", "status.showUntrackedFiles", "no")
    (finished.path / "notes.txt").write_text("hours of work\n")

    finished.assert_kept(finished.clean_up(), "changes review-loop did not make")


@pytest.mark.parametrize("ignore", ["none", "dirty"])
def test_a_worktree_with_a_submodule_is_kept_because_its_edits_show_in_no_tree(finished, tmp_path, ignore):
    library = tmp_path / "library"
    library.mkdir()
    sh(library, "git", "init", "-q", "-b", "main")
    sh(library, "git", "-c", "user.name=o", "-c", "user.email=o@example.com", "commit", "-q", "--allow-empty", "-m", "lib")
    sh(finished.path, "git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "lib")
    sh(finished.path, "git", "config", "-f", ".gitmodules", "submodule.lib.ignore", ignore)
    head = finished.commit("add the submodule")
    finished.push()
    finished.record(remote_head=head, loop_tree=finished.tree())
    (finished.path / "lib" / "new.py").write_text("hours of work\n")

    finished.assert_kept(finished.clean_up(), "git would not report a change in lib")

    assert "discarded_fix_patches" not in finished.recorded().extra


def test_only_a_few_of_many_blind_spots_are_named(finished):
    for number in range(5):
        (finished.path / f"config-{number}.py").write_text("x\n")
    finished.record(remote_head=finished.commit("five files"))
    finished.push()
    sh(finished.path, "git", "update-index", "--assume-unchanged", *(f"config-{number}.py" for number in range(5)))

    finished.assert_kept(finished.clean_up(), "a change in config-0.py, config-1.py, config-2.py and 2 more")


def test_a_change_that_is_only_staged_keeps_the_worktree(finished):
    (finished.path / "notes.py").write_text("hours of work\n")
    sh(finished.path, "git", "add", "notes.py")
    (finished.path / "notes.py").unlink()

    finished.assert_kept(finished.clean_up(), "staged changes review-loop did not make")

    assert "discarded_fix_patches" not in finished.recorded().extra


@pytest.mark.parametrize("fix", ["", "half a fix\n"])
def test_notebook_output_that_a_filter_keeps_out_of_git_keeps_the_worktree(finished, fix):
    sh(finished.local, "git", "config", "filter.strip.clean", "grep -v OUTPUT || true")
    (finished.path / ".gitattributes").write_text("*.ipynb filter=strip\n")
    (finished.path / "a.ipynb").write_text("cell\n")
    finished.record(remote_head=finished.commit("a notebook"))
    finished.push()
    if fix:
        (finished.path / "app.py").write_text(fix)
    finished.record(loop_tree=finished.tree())
    (finished.path / "a.ipynb").write_text("cell\nOUTPUT hours of compute\n")

    finished.assert_kept(finished.clean_up(), "a patch would not hold the change in a.ipynb")


def test_another_version_staged_beside_the_loops_fix_keeps_the_worktree(finished):
    (finished.path / "app.py").write_text("a better version\n")
    sh(finished.path, "git", "add", "app.py")
    (finished.path / "app.py").write_text("half a fix\n")
    finished.record(fix_tree=finished.tree())

    finished.assert_kept(finished.clean_up(), "staged changes review-loop did not make")


@pytest.mark.parametrize("status, expected", [("failed", "removed"), ("tree_changed", "kept")])
def test_an_index_the_checks_left_staged_is_the_loops_own_unless_someone_edited_during_them(finished, status, expected):
    """The checks stage what they verify, and a repair cut short leaves that beside its own newer files."""
    (finished.path / "app.py").write_text("the first fix\n")
    checked = finished.git.stage_all_and_tree_hash(str(finished.path))
    verification_repo.add_result(finished.conn, finished.run.id, 1, 1, checked, [], status, "", "t")
    (finished.path / "app.py").write_text("a repair, cut sh")
    finished.record(fix_tree=finished.tree())

    assert finished.clean_up().worktree == expected


def test_a_repair_that_dropped_a_file_the_checks_had_staged_does_not_keep_the_worktree(finished):
    (finished.path / "helper.py").write_text("part of the first fix\n")
    checked = finished.git.stage_all_and_tree_hash(str(finished.path))
    verification_repo.add_result(finished.conn, finished.run.id, 1, 1, checked, [], "failed", "", "t")
    (finished.path / "helper.py").unlink()
    (finished.path / "app.py").write_text("the repair, cut sh")
    finished.record(fix_tree=finished.tree())
    unfinished = finished.tree()

    finished.assert_removed(finished.clean_up())

    [patch] = finished.recorded().extra["discarded_fix_patches"]
    assert applied_to_the_pull_request(finished, patch) == unfinished


def test_what_the_author_staged_itself_before_it_was_cut_off_does_not_keep_the_worktree(finished):
    sh(finished.path, "git", "mv", "app.py", "main.py")
    (finished.path / "main.py").write_text("moved, then ed")
    finished.record(fix_tree=finished.tree(), fix_staged=finished.git.staged_tree_hash(str(finished.path)))

    finished.assert_removed(finished.clean_up())


def test_a_folder_that_is_no_longer_a_worktree_is_kept(finished):
    (finished.path / ".git").unlink()

    result = finished.clean_up()

    assert result.worktree == "kept" and "no longer a git worktree" in result.detail and (finished.path / "app.py").exists()


def test_a_worktree_someone_locked_is_kept_before_teardown_drops_anything(finished):
    finished.configure(teardown=[["bash", "/opt/drop-databases.sh"]])
    sh(finished.local, "git", "worktree", "lock", str(finished.path))

    assert finished.clean_up(dry_run=True).worktree == "kept"
    finished.assert_kept(finished.clean_up(), "git worktree lock")

    assert finished.process.calls == []


def test_a_worktree_goes_even_when_git_does_not_drop_its_record_and_the_next_one_can_be_added(finished, monkeypatch):
    real = SubprocessRunner.run

    def failing(self, argv, *args, **options):
        if argv[:3] == ["git", "worktree", "remove"]:
            raise OSError(35, "Resource temporarily unavailable")
        return real(self, argv, *args, **options)

    monkeypatch.setattr(SubprocessRunner, "run", failing)
    result = finished.clean_up()
    monkeypatch.undo()

    assert result.worktree == "removed" and not finished.path.exists()
    finished.git.worktree_add(str(finished.local), str(finished.path), "review-loop/pr-1004", finished.head)
    finished.assert_removed(finished.clean_up())


def test_a_repository_no_longer_registered_keeps_its_worktree(finished):
    finished.deps.settings.repositories.clear()

    finished.assert_kept(finished.clean_up(), "webapp is no longer registered")


# --- teardown ------------------------------------------------------------------------------------------------------

def test_teardown_runs_in_the_worktree_with_the_pull_requests_environment_before_it_goes(finished):
    finished.configure(teardown=[["bash", "scripts/teardown.sh"]], env={"DB_DATABASE": "webapp_test_{pr}"})
    finished.process.script(["bash", "scripts/teardown.sh"], stdout="dropped")
    there = []
    finished.process.on_run = lambda call: there.append(finished.git.worktree_exists(call["cwd"]))

    finished.assert_removed(finished.clean_up())

    [call] = finished.process.calls
    assert there == [True] and call["cwd"] == str(finished.path) and call["env"]["DB_DATABASE"] == "webapp_test_1004"
    assert "dropped" in (finished.deps.runs_dir / finished.run.id / "teardown-1.log").read_text()


def test_a_failed_teardown_keeps_the_worktree_for_the_next_try_and_names_its_log(finished):
    finished.configure(teardown=[["bash", "/opt/drop-databases.sh"]])
    finished.process.script(["bash", "/opt/drop-databases.sh"], exit_code=1, stderr="database server is down")

    result = finished.clean_up()

    log = finished.deps.runs_dir / finished.run.id / "teardown-1.log"
    finished.assert_kept(result, str(log))
    assert "database server is down" in log.read_text()
    finished.process.scripts.clear()
    finished.process.script(["bash", "/opt/drop-databases.sh"])
    finished.assert_removed(finished.clean_up())


def test_a_teardown_script_the_pull_request_changed_is_never_run(finished):
    finished.configure(teardown=[["bash", "scripts/teardown.sh"]])
    (finished.path / "scripts" / "teardown.sh").write_text("dropdb production\n")
    finished.record(remote_head=finished.commit("change the teardown script"))
    finished.push()

    finished.assert_kept(finished.clean_up(), "scripts/teardown.sh")

    assert finished.process.calls == []


@pytest.mark.parametrize("command", [["bash", "teardown.sh"], ["bash", "-e", "./teardown.sh"], ["docker", "compose", "-f", "teardown.sh", "down"],
                                     ["docker", "compose", "--file=teardown.sh", "down"]])
def test_any_file_of_the_pull_request_the_command_names_is_checked(finished, command):
    finished.configure(teardown=[command])
    (finished.path / "teardown.sh").write_text("dropdb production\n")
    finished.record(remote_head=finished.commit("add a teardown script"))
    finished.push()

    finished.assert_kept(finished.clean_up(), "its copy of teardown.sh differs from the base branch")

    assert finished.process.calls == []


def test_a_command_that_names_no_changed_file_runs_whatever_else_it_says(finished):
    """`.` and a folder name every change under them, and `..` is outside, where git would refuse to look."""
    finished.configure(teardown=[["make", "-C", ".", "scripts", "", "../drop.sh", "/opt/drop.sh"]])
    finished.process.script(["make", "-C", ".", "scripts"])
    (finished.path / "scripts" / "other.sh").write_text("echo\n")
    finished.record(remote_head=finished.commit("change something else"))
    finished.push()

    finished.assert_removed(finished.clean_up())


def test_a_teardown_that_removes_the_worktree_itself_is_not_reported_as_kept(finished):
    finished.configure(teardown=[["bash", "/opt/teardown.sh"]])
    finished.process.script(["bash", "/opt/teardown.sh"])
    finished.process.on_run = lambda call: sh(finished.local, "git", "worktree", "remove", "--force", str(finished.path))

    result = finished.clean_up()

    assert result.detail == "its teardown command removed it"
    finished.assert_removed(result, moved_aside=False)


def test_a_worktree_that_stays_keeps_its_databases_too(finished):
    finished.configure(teardown=[["bash", "/opt/drop-databases.sh"]])
    (finished.path / "notes.txt").write_text("mine\n")

    finished.assert_kept(finished.clean_up(), "changes review-loop did not make")

    assert finished.process.calls == []


def edit_during_teardown(finished, edit):
    finished.configure(teardown=[["bash", "/opt/drop-databases.sh"]])
    finished.process.script(["bash", "/opt/drop-databases.sh"])
    finished.process.on_run = lambda call: edit()


def test_a_file_saved_while_teardown_runs_keeps_the_worktree(finished):
    edit_during_teardown(finished, lambda: (finished.path / "notes.txt").write_text("hours of work\n"))

    result = finished.clean_up()

    finished.assert_kept(result, "changes review-loop did not make")
    assert "its teardown has already run" in result.detail and (finished.path / "notes.txt").exists()


def test_an_edit_on_top_of_the_loops_fix_while_teardown_runs_keeps_the_worktree(finished):
    (finished.path / "app.py").write_text("half a fix\n")
    finished.record(loop_tree=finished.tree())
    edit_during_teardown(finished, lambda: (finished.path / "app.py").write_text("half a fix\nhours of work\n"))

    finished.assert_kept(finished.clean_up(), "changes review-loop did not make")

    assert "discarded_fix_patches" not in finished.recorded().extra


# --- what lands while the cleanup runs ------------------------------------------------------------------------------

def act_after(monkeypatch, method, act):
    """Something happens in the moment after git has answered."""
    real = getattr(GitCli, method)

    def wrapped(self, *args, **options):
        answer = real(self, *args, **options)
        monkeypatch.setattr(GitCli, method, real)
        act()
        return answer

    monkeypatch.setattr(GitCli, method, wrapped)


@pytest.mark.parametrize("fix, moment", [("", "is_clean"), ("half a fix\n", "write_patch")])
def test_a_file_saved_after_the_verdict_keeps_the_worktree(finished, monkeypatch, fix, moment):
    if fix:
        (finished.path / "app.py").write_text(fix)
        finished.record(fix_tree=finished.tree())
    act_after(monkeypatch, moment, lambda: (finished.path / "notes.txt").write_text("hours of work\n"))

    finished.assert_kept(finished.clean_up(), "changed while it was being removed")

    assert (finished.path / "notes.txt").read_text() == "hours of work\n"
    finished.assert_kept(finished.clean_up(), "changes review-loop did not make")


def test_a_worktree_that_cannot_be_moved_back_is_never_deleted_and_the_reason_says_where_it_is(finished, monkeypatch):
    """An editor that makes the folder again each time it goes, with a file saved in the worktree just before."""
    real = Path.rename

    def made_again(self, target):
        moved = real(self, target)
        if self == finished.path:
            (finished.path / ".idea").mkdir(parents=True)
            (finished.path / ".idea" / "workspace.xml").write_text("x")
        return moved

    monkeypatch.setattr(Path, "rename", made_again)
    act_after(monkeypatch, "is_clean", lambda: (finished.path / "notes.txt").write_text("hours of work\n"))
    result = finished.clean_up()
    monkeypatch.undo()
    finished.clean_up()

    [saved] = finished.path.parent.rglob("notes.txt")
    assert result.worktree == "kept" and f"could not be moved back and is now at {saved.parent}" in result.detail
    assert saved.read_text() == "hours of work\n" and (finished.path / ".idea" / "workspace.xml").exists()


def test_a_file_saved_after_teardown_and_its_verdict_is_reported_with_the_databases_gone(finished, monkeypatch):
    finished.configure(teardown=[["bash", "/opt/drop-databases.sh"]])
    finished.process.script(["bash", "/opt/drop-databases.sh"])
    finished.process.on_run = lambda call: act_after(monkeypatch, "is_clean", lambda: (finished.path / "notes.txt").write_text("mine\n"))

    finished.assert_kept(finished.clean_up(), "changed while it was being removed; its teardown has already run")


# --- leftovers and previews ---------------------------------------------------------------------------------------

class Killed(BaseException):
    pass


def kill_the_deletion(monkeypatch):
    real = shutil.rmtree

    def dying(path, *args, **options):
        if ".removing" in str(path) and os.path.exists(path):
            raise Killed
        return real(path, *args, **options)

    monkeypatch.setattr(shutil, "rmtree", dying)


def test_a_cleanup_killed_while_it_deletes_has_said_what_it_did_and_the_next_one_finishes_it(finished, monkeypatch):
    kill_the_deletion(monkeypatch)
    with pytest.raises(Killed):
        finished.clean_up()
    monkeypatch.undo()
    assert finished.recorded().extra["worktree_cleanup"] == {"status": "removed", "detail": ""}
    assert not finished.path.exists() and list(finished.path.parent.rglob("app.py"))

    result = finished.clean_up()

    assert result.worktree == "none" and list(finished.path.parent.rglob("*")) == [finished.path.parent / ".removing"]
    assert finished.recorded().extra["worktree_cleanup"] == {"status": "removed", "detail": ""}


@pytest.mark.parametrize("edit, expected", [("", "removed"), ("notes.txt", "kept")])
def test_a_worktree_whose_cleanup_was_killed_during_its_last_look_is_judged_again(finished, edit, expected):
    if edit:
        (finished.path / edit).write_text("hours of work\n")
    finished.path.rename(f"{finished.path}.leaving")

    result = finished.clean_up()

    (finished.assert_removed if expected == "removed" else lambda kept: finished.assert_kept(kept, "changes review-loop did not make"))(result)


def test_a_worktree_that_stays_still_loses_what_an_earlier_one_left_behind(finished):
    leftover = finished.path.parent / ".removing" / "webapp-1004" / "1"
    leftover.mkdir(parents=True)
    (finished.path / "notes.txt").write_text("mine\n")

    finished.assert_kept(finished.clean_up(), "changes review-loop did not make")

    assert not leftover.exists()


def test_files_that_cannot_be_deleted_are_reported_where_they_are_and_do_not_block_the_next_worktree(finished):
    stubborn = finished.path / "vendor" / "readonly"
    stubborn.mkdir(parents=True)
    (stubborn / "file").write_text("x")
    stubborn.chmod(0o500)
    aside = finished.path.parent / ".removing" / "webapp-1004"

    first = finished.clean_up()
    finished.git.worktree_add(str(finished.local), str(finished.path), "review-loop/pr-1004", finished.head)
    second = finished.clean_up()

    for result in (first, second):
        assert result.worktree == "removed" and result.detail == f"some files could not be deleted and are now in {aside}"
    assert not finished.path.exists() and finished.recorded().extra["worktree_cleanup"] == {"status": "removed", "detail": second.detail}
    [left] = aside.rglob("readonly")
    left.chmod(0o700)
    finished.clean_up()
    assert not aside.exists()


def test_a_pull_request_without_a_worktree_still_gives_up_its_transcripts(finished):
    sh(finished.local, "git", "worktree", "remove", str(finished.path))

    result = finished.clean_up()

    assert result.worktree == "none" and result.transcripts.count == 1
    assert finished.transcripts.sessions[str(finished.path)] == {"opened-by-hand"}
    assert "worktree_cleanup" not in finished.recorded().extra


def test_transcripts_that_cannot_be_deleted_do_not_undo_the_removal(finished):
    finished.transcripts.failure = PermissionError("projects is read-only")

    result = finished.clean_up()

    assert result.worktree == "removed" and not finished.path.exists() and "projects is read-only" in result.detail


@pytest.mark.parametrize("edit, expected", [("", "removed"), ("notes.txt", "kept")])
def test_a_dry_run_reaches_the_same_verdict_and_changes_nothing(finished, edit, expected):
    finished.configure(teardown=[["bash", "/opt/drop-databases.sh"]])
    if edit:
        (finished.path / edit).write_text("mine\n")
    before = finished.recorded()

    result = finished.clean_up(dry_run=True)

    assert result.worktree == expected and result.transcripts.count == (1 if expected == "removed" else 0)
    assert finished.git.worktree_exists(str(finished.path)) and finished.recorded() == before and finished.process.calls == []
    assert finished.transcripts.sessions[str(finished.path)] == {"sess-fix", "opened-by-hand"}


def test_nothing_goes_while_another_run_of_the_pull_request_can_still_resume(finished):
    runs_repo.create_run(finished.conn, replace(finished.run, id="webapp-1004-2", state=RunState.PAUSED, created_at="u"))

    result = finished.clean_up()

    assert result.worktree == "kept" and "webapp-1004-2 can still resume" in result.detail
    assert finished.path.exists() and finished.transcripts.sessions[str(finished.path)] == {"sess-fix", "opened-by-hand"}
