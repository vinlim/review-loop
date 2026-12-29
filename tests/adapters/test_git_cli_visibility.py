"""What `is_clean` and a tree can miss: cleanup deletes a worktree on their word, so every blind spot has to be known."""

import os

import pytest

from review_loop.adapters.git_cli import GitCli
from review_loop.adapters.process import SubprocessRunner
from tests.adapters.test_git_cli import repo, sh  # noqa: F401 - `repo` is a fixture


@pytest.fixture
def git():
    return GitCli(SubprocessRunner(), env={"PATH": os.environ["PATH"]})


@pytest.fixture
def worktree(repo, tmp_path, git):  # noqa: F811
    path = tmp_path / "worktrees" / "app-1"
    git.worktree_add(str(repo), str(path), "review-loop/pr-1", sh(repo, "git", "rev-parse", "HEAD"))
    (path / ".gitignore").write_text("vendor/\n")
    (path / "app.py").write_text("one\n")
    save(path, "files")
    return path


def save(path, message):
    sh(path, "git", "add", "-A")
    sh(path, "git", "-c", "user.name=Dev", "-c", "user.email=d@example.com", "commit", "-q", "-m", message)


def make_repository(path):
    path.mkdir(parents=True)
    sh(path, "git", "init", "-q", "-b", "main")
    (path / "lib.py").write_text("lib\n")
    save(path, "lib")
    return path


def add_submodule(worktree, tmp_path):
    library = make_repository(tmp_path / "library")
    sh(worktree, "git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "lib")
    save(worktree, "add the submodule")


def test_an_untracked_file_counts_even_when_git_is_configured_to_leave_it_out(repo, worktree, git):  # noqa: F811
    sh(repo, "git", "config", "status.showUntrackedFiles", "no")
    assert git.is_clean(str(worktree))

    (worktree / "notes.txt").write_text("mine\n")

    assert not git.is_clean(str(worktree))


def test_an_ordinary_worktree_has_no_blind_spots(worktree, git):
    make_repository(worktree / "vendor" / "tool")  # ignored, so it goes like anything else a build made
    (worktree / "app.py").write_text("edited\n")
    (worktree / "notes.txt").write_text("mine\n")

    assert git.blind_spots(str(worktree)) == []


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_a_file_git_was_told_to_overlook_is_a_blind_spot(worktree, git, flag):
    sh(worktree, "git", "update-index", flag, "app.py")

    assert git.blind_spots(str(worktree)) == ["app.py"]


def test_files_a_sparse_checkout_left_out_are_not_there_to_lose(worktree, git):
    sh(worktree, "git", "update-index", "--skip-worktree", "app.py")
    (worktree / "app.py").unlink()

    assert git.blind_spots(str(worktree)) == []


def test_an_initialised_submodule_is_a_blind_spot_until_its_own_repository_is_gone(worktree, git, tmp_path):
    add_submodule(worktree, tmp_path)
    assert git.blind_spots(str(worktree)) == ["lib"]

    sh(worktree, "git", "submodule", "deinit", "-q", "-f", "lib")

    [kept_by_git] = git.blind_spots(str(worktree))
    assert kept_by_git.endswith("/modules"), "its branches are still there"


def test_a_submodule_nobody_initialised_holds_nothing(repo, worktree, git, tmp_path):  # noqa: F811
    add_submodule(worktree, tmp_path)
    fresh = tmp_path / "worktrees" / "app-2"
    git.worktree_add(str(repo), str(fresh), "review-loop/pr-2", sh(worktree, "git", "rev-parse", "HEAD"))

    assert (fresh / "lib").is_dir() and git.blind_spots(str(fresh)) == []


def test_a_clone_inside_the_worktree_is_a_blind_spot(worktree, git):
    make_repository(worktree / "tools" / "helper")

    assert git.blind_spots(str(worktree)) == ["tools/helper/"]
