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


def anything(moved):
    """The caller's last look, when it finds nothing new."""
    return True


def registered(repo):  # noqa: F811
    return sh(repo, "git", "worktree", "list", "--porcelain")


def test_a_removed_worktree_is_moved_aside_whole_and_its_branch_stays(repo, worktree, git):  # noqa: F811
    (worktree / "vendor").mkdir()
    (worktree / "vendor" / "autoload.php").write_text("built")
    aside = worktree.parent / ".removing" / "app-1.x"

    git.worktree_remove(str(repo), str(worktree), str(aside), anything)

    assert not worktree.exists() and (aside / "vendor" / "autoload.php").read_text() == "built"
    assert "app-1" not in registered(repo)
    assert "review-loop/pr-1" in sh(repo, "git", "branch", "--list", "review-loop/pr-1")


def test_the_next_worktree_can_be_added_while_the_old_folder_is_still_there_to_delete(repo, worktree, git):  # noqa: F811
    head = sh(repo, "git", "rev-parse", "HEAD")
    git.worktree_remove(str(repo), str(worktree), str(worktree.parent / ".removing" / "app-1.x"), anything)

    git.worktree_add(str(repo), str(worktree), "review-loop/pr-1", head)

    assert git.worktree_exists(str(worktree)) and git.is_clean(str(worktree))


def test_a_record_git_does_not_drop_undoes_nothing_and_goes_with_the_next_worktree(repo, worktree, git, monkeypatch):  # noqa: F811
    head, aside = sh(repo, "git", "rev-parse", "HEAD"), worktree.parent / ".removing" / "app-1.x"

    def no_more_processes(*args, **kwargs):
        raise OSError(35, "Resource temporarily unavailable")

    monkeypatch.setattr(git.process, "run", no_more_processes)
    git.worktree_remove(str(repo), str(worktree), str(aside), anything)
    monkeypatch.undo()
    assert aside.exists() and not worktree.exists() and "app-1" in registered(repo)

    git.worktree_add(str(repo), str(worktree), "review-loop/pr-1", head)

    assert git.is_clean(str(worktree)) and registered(repo).count("app-1") == 1


def test_a_removal_that_cannot_look_puts_the_folder_back(repo, worktree, git):  # noqa: F811
    aside = worktree.parent / ".removing" / "app-1.x"

    def broken(moved):
        raise OSError(35, "Resource temporarily unavailable")

    with pytest.raises(OSError):
        git.worktree_remove(str(repo), str(worktree), str(aside), broken)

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

    git.worktree_remove(str(repo), str(worktree), str(worktree.parent / ".removing" / "app-1.x"), anything)

    assert "usb-stick" in registered(repo)


def test_the_last_look_is_taken_at_the_new_place_where_git_still_answers(repo, worktree, git):  # noqa: F811
    aside = worktree.parent / ".removing" / "app-1.x"
    looked = []

    git.worktree_remove(str(repo), str(worktree), str(aside), lambda moved: looked.append((moved, worktree.exists(), git.is_clean(moved))) or True)

    assert looked == [(f"{worktree}.leaving", False, True)] and aside.exists()


def test_a_worktree_that_changed_before_the_move_is_put_back(repo, worktree, git):  # noqa: F811
    aside = worktree.parent / ".removing" / "app-1.x"

    with pytest.raises(RuntimeError, match="changed while it was being removed"):
        git.worktree_remove(str(repo), str(worktree), str(aside), lambda moved: False)

    assert git.is_clean(str(worktree)) and not aside.exists() and "app-1" in registered(repo)


def saved_at_the_old_place(worktree, answer):
    """An editor or a program that has a file open makes the folder again to save it."""
    def look(moved):
        worktree.mkdir()
        (worktree / "a.log").write_text("day 3\n")
        return answer
    return look


def test_a_file_saved_at_the_old_place_stays_there_when_the_worktree_goes(repo, worktree, git):  # noqa: F811
    git.worktree_remove(str(repo), str(worktree), str(worktree.parent / ".removing" / "app-1.x"), saved_at_the_old_place(worktree, True))

    assert [entry.name for entry in worktree.iterdir()] == ["a.log"] and (worktree.parent / ".removing" / "app-1.x").exists()


def test_a_file_saved_at_the_old_place_never_replaces_the_one_in_a_worktree_that_stays(repo, worktree, git):  # noqa: F811
    (worktree / "a.log").write_text("day 1, day 2\n")

    for number in (1, 2):
        with pytest.raises(RuntimeError, match=f"what was written at its old place meanwhile is in .*app-1.written-{number}"):
            git.worktree_remove(str(repo), str(worktree), str(worktree.parent / ".removing" / "app-1.x"), saved_at_the_old_place(worktree, False))

    assert (worktree / "a.log").read_text() == "day 1, day 2\n" and git.worktree_exists(str(worktree))
    assert [(worktree.parent / f"app-1.written-{number}" / "a.log").read_text() for number in (1, 2)] == ["day 3\n"] * 2


@pytest.mark.parametrize("killed_after", ["leaving", "aside"])
def test_a_removal_killed_after_either_move_leaves_a_worktree_or_nothing(repo, worktree, git, monkeypatch, killed_after):  # noqa: F811
    """A kill runs no handler, so the state on disk after each step has to be one that recovery and the next worktree can use."""
    head, aside = sh(repo, "git", "rev-parse", "HEAD"), worktree.parent / ".removing" / "app-1.x"
    if killed_after == "leaving":
        worktree.rename(f"{worktree}.leaving")
    else:
        monkeypatch.setattr(git, "_forget_worktree", lambda *args: None)
        git.worktree_remove(str(repo), str(worktree), str(aside), anything)
        monkeypatch.undo()

    git.worktree_recover(str(worktree))

    assert worktree.exists() == (killed_after == "leaving")
    if not worktree.exists():
        git.worktree_add(str(repo), str(worktree), "review-loop/pr-1", head)
    assert git.is_clean(str(worktree)) and git.current_branch(str(worktree)) == "review-loop/pr-1"


def test_nothing_is_moved_aside_to_be_deleted_before_the_last_look(repo, worktree, git):  # noqa: F811
    aside = worktree.parent / ".removing" / "app-1.x"

    git.worktree_remove(str(repo), str(worktree), str(aside), lambda moved: not aside.exists())

    assert any(aside.iterdir()) and [entry.name for entry in worktree.parent.iterdir()] == [".removing"]


def test_a_removal_interrupted_during_the_last_look_leaves_the_worktree_where_it_was(repo, worktree, git):  # noqa: F811
    def interrupted(moved):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        git.worktree_remove(str(repo), str(worktree), str(worktree.parent / ".removing" / "app-1.x"), interrupted)

    assert git.is_clean(str(worktree))


def test_an_empty_folder_at_the_old_place_does_not_strand_a_worktree_whose_removal_was_killed(repo, worktree, git):  # noqa: F811
    (worktree / "notes.txt").write_text("mine\n")
    worktree.rename(f"{worktree}.leaving")
    worktree.mkdir()

    git.worktree_recover(str(worktree))

    assert (worktree / "notes.txt").read_text() == "mine\n" and git.worktree_exists(str(worktree))


def test_a_folder_with_files_at_the_old_place_is_left_alone_by_the_recovery(repo, worktree, git):  # noqa: F811
    worktree.rename(f"{worktree}.leaving")
    worktree.mkdir()
    (worktree / "saved.txt").write_text("newer\n")

    git.worktree_recover(str(worktree))

    assert [entry.name for entry in worktree.iterdir()] == ["saved.txt"] and (worktree.parent / "app-1.leaving" / ".git").exists()
