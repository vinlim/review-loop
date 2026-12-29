"""What `is_clean` and a tree can miss: cleanup deletes a worktree on their word, so every blind spot has to be known."""

import os
import subprocess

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

    (fresh / "lib" / "notes.txt").write_text("mine\n")

    assert git.is_clean(str(fresh)) and git.blind_spots(str(fresh)) == ["lib"], "git looks no further than the folder"


def test_a_clone_inside_the_worktree_is_a_blind_spot(worktree, git):
    make_repository(worktree / "tools" / "helper")

    assert git.blind_spots(str(worktree)) == ["tools/helper/"]


def test_a_repository_made_in_a_folder_git_tracks_is_a_blind_spot(worktree, git):
    (worktree / "src" / "tools").mkdir(parents=True)
    (worktree / "src" / "tools" / "run.py").write_text("run\n")
    save(worktree, "a folder")
    sh(worktree / "src", "git", "init", "-q", "-b", "main")

    assert git.is_clean(str(worktree)) and git.blind_spots(str(worktree)) == ["src/"]


def test_an_overlooked_file_whose_name_cannot_be_looked_up_counts_as_there(worktree, git):
    blob = sh(worktree, "git", "rev-parse", "HEAD:app.py")
    subprocess.run(["git", "update-index", "--index-info"], cwd=worktree, input=f"100644 {blob}\t".encode() + b"caf\xe9.py\n", check=True)
    subprocess.run(["git", "update-index", "--skip-worktree", "-z", "--stdin"], cwd=worktree, input=b"caf\xe9.py\0", check=True)

    assert git.blind_spots(str(worktree)) == ["caf\ufffd.py"]


def test_a_tree_holds_an_edit_made_in_the_second_the_index_was_written(worktree, git):
    """Same size, same time: git then compares the content, but only while the index is no newer than the file."""
    sh(worktree, "git", "config", "core.trustctime", "false")
    index = worktree / sh(worktree, "git", "rev-parse", "--git-path", "index")
    then = os.stat(worktree / "app.py").st_mtime_ns - 60 * 10**9
    os.utime(worktree / "app.py", ns=(then, then))
    sh(worktree, "git", "add", "app.py")
    (worktree / "app.py").write_text("two\n")
    os.utime(worktree / "app.py", ns=(then, then))
    os.utime(index, ns=(then, then))

    tree = git.working_tree_hash(str(worktree))

    assert sh(worktree, "git", "show", f"{tree}:app.py") == "two"


def stage(worktree, name, staged, left):
    """Stage one version of a file and leave another in the folder, or none."""
    (worktree / name).write_text(staged)
    sh(worktree, "git", "add", name)
    if left is None:
        (worktree / name).unlink()
    else:
        (worktree / name).write_text(left)


@pytest.mark.parametrize("name, left", [("app.py", "one\n"), ("notes.py", None)])
def test_a_tree_of_newer_files_holds_what_was_undone_since_they_were_staged(worktree, git, name, left):
    """The checks stage a fix, and the repair after them takes part of it back. What is staged is judged by its own tree."""
    stage(worktree, name, "the first fix\n", left)

    assert git.changes_missing_from(str(worktree), git.working_tree_hash(str(worktree))) == []


def test_text_a_filter_takes_out_on_the_way_into_git_is_missing_from_the_tree(worktree, git):
    sh(worktree, "git", "config", "filter.strip.clean", "grep -v OUTPUT || true")
    (worktree / ".gitattributes").write_text("*.ipynb filter=strip\n")
    (worktree / "a.ipynb").write_text("cell\n")
    save(worktree, "a notebook")
    (worktree / "a.ipynb").write_text("cell\nOUTPUT hours of compute\n")

    assert git.changes_missing_from(str(worktree), git.working_tree_hash(str(worktree))) == ["a.ipynb"]


def test_a_tree_misses_nothing_of_ordinary_edits(worktree, git):
    (worktree / "docs").mkdir()
    (worktree / "docs" / "a file.md").write_text("new\n")
    sh(worktree, "git", "mv", "app.py", "main.py")
    (worktree / ".gitignore").write_text("vendor/\nbuild/\n")

    assert git.changes_missing_from(str(worktree), git.working_tree_hash(str(worktree))) == []


def test_the_staged_tree_is_what_a_commit_would_hold_and_reading_it_changes_no_staging(worktree, git):
    stage(worktree, "app.py", "staged\n", "later\n")
    before = sh(worktree, "git", "status", "--porcelain")

    tree = git.staged_tree_hash(str(worktree))

    assert sh(worktree, "git", "show", f"{tree}:app.py") == "staged" and sh(worktree, "git", "status", "--porcelain") == before
