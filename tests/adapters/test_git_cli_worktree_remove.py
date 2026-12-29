"""Taking a worktree out of git: its folder is moved aside whole, so nothing half deleted is ever left where it stood."""

import os
import shutil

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
    (tmp_path / "worktrees" / ".removing").mkdir()
    return path


def registered(repo):  # noqa: F811
    return sh(repo, "git", "worktree", "list", "--porcelain")


def test_a_removed_worktree_is_moved_aside_whole_and_its_branch_stays(repo, worktree, git):  # noqa: F811
    (worktree / "vendor").mkdir()
    (worktree / "vendor" / "autoload.php").write_text("built")
    aside = worktree.parent / ".removing" / "app-1.x"

    git.worktree_remove(str(repo), str(worktree), str(aside))

    assert not worktree.exists() and (aside / "vendor" / "autoload.php").read_text() == "built"
    assert "app-1" not in registered(repo)
    assert "review-loop/pr-1" in sh(repo, "git", "branch", "--list", "review-loop/pr-1")


def test_the_next_worktree_can_be_added_while_the_old_folder_is_still_there_to_delete(repo, worktree, git):  # noqa: F811
    head = sh(repo, "git", "rev-parse", "HEAD")
    git.worktree_remove(str(repo), str(worktree), str(worktree.parent / ".removing" / "app-1.x"))

    git.worktree_add(str(repo), str(worktree), "review-loop/pr-1", head)

    assert git.worktree_exists(str(worktree)) and git.is_clean(str(worktree))


def test_a_worktree_git_refuses_to_remove_is_put_back_where_it_was(repo, worktree, git):  # noqa: F811
    sh(repo, "git", "worktree", "lock", str(worktree))
    aside = worktree.parent / ".removing" / "app-1.x"

    with pytest.raises(RuntimeError) as raised:
        git.worktree_remove(str(repo), str(worktree), str(aside))

    assert "locked" in str(raised.value)
    assert git.is_clean(str(worktree)) and not aside.exists()


def test_a_removal_that_cannot_even_start_git_puts_the_folder_back(repo, worktree, git, monkeypatch):  # noqa: F811
    aside = worktree.parent / ".removing" / "app-1.x"

    def no_more_processes(*args, **kwargs):
        raise OSError(35, "Resource temporarily unavailable")

    monkeypatch.setattr(git.process, "run", no_more_processes)
    with pytest.raises(OSError):
        git.worktree_remove(str(repo), str(worktree), str(aside))
    monkeypatch.undo()

    assert git.is_clean(str(worktree)) and not aside.exists()


def test_a_worktree_whose_folder_went_without_git_can_be_added_again(repo, worktree, git):  # noqa: F811
    """A removal killed right after the move, or a folder someone deleted by hand: git still lists it."""
    head = sh(repo, "git", "rev-parse", "HEAD")
    shutil.rmtree(worktree)

    git.worktree_add(str(repo), str(worktree), "review-loop/pr-1", head)

    assert git.is_clean(str(worktree)) and registered(repo).count("app-1") == 1


def test_a_lock_shows_before_anything_is_removed(repo, worktree, git):  # noqa: F811
    assert not git.worktree_locked(str(worktree))

    sh(repo, "git", "worktree", "lock", str(worktree))

    assert git.worktree_locked(str(worktree))


def test_another_worktree_whose_folder_is_missing_keeps_its_registration(repo, worktree, git, tmp_path):  # noqa: F811
    sh(repo, "git", "worktree", "add", "-q", "-b", "mine", str(tmp_path / "usb-stick"))
    (tmp_path / "usb-stick").rename(tmp_path / "unplugged")

    git.worktree_remove(str(repo), str(worktree), str(worktree.parent / ".removing" / "app-1.x"))

    assert "usb-stick" in registered(repo)
