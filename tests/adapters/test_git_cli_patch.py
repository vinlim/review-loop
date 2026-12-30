"""The patch kept for a discarded fix restores it exactly: trailing blank context, CRLF lines, binary files and text that is not
UTF-8 included. What it was made from is deleted afterwards, so a patch git could not finish is an error."""

import os
import subprocess
from pathlib import Path

import pytest

from review_loop.adapters.git_cli import GitCli
from review_loop.adapters.process import SubprocessRunner
from review_loop.types.protocols import CompletedRun
from tests.adapters.test_git_cli import repo, sh  # noqa: F401 - `repo` is a fixture


def test_the_written_patch_applied_to_the_reset_worktree_reproduces_the_discarded_tree(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}  # no user diff settings either

    def sh(*argv):
        return subprocess.run(argv, cwd=repo, env=env, check=True, capture_output=True).stdout.decode().strip()

    repo = tmp_path / "repo"
    repo.mkdir()
    sh("git", "init", "-q", "-b", "main")
    sh("git", "config", "user.email", "t@example.com")
    sh("git", "config", "user.name", "t")
    (repo / "crlf.txt").write_bytes(b"first\r\nsecond\r\n")
    (repo / "image.bin").write_bytes(bytes(range(256)))
    (repo / "latin.txt").write_bytes(b"gel\xf6scht\n")
    (repo / "trailing.txt").write_text("one\ntwo\nthree\n\n\n")  # sorts last, so its hunk ends the patch
    sh("git", "add", "-A")
    sh("git", "commit", "-q", "-m", "base")
    head = sh("git", "rev-parse", "HEAD")
    (repo / "crlf.txt").write_bytes(b"first\r\nchanged\r\n")
    (repo / "image.bin").write_bytes(bytes(reversed(range(256))))
    (repo / "latin.txt").write_bytes(b"ge\xe4ndert\n")
    (repo / "new.bin").write_bytes(b"\x00\x01binary\xff")
    (repo / "trailing.txt").write_text("one\nTWO\nthree\n\n\n")  # the hunk ends on blank context lines
    git = GitCli(SubprocessRunner(), env=env)
    tree = git.working_tree_hash(str(repo))
    patch = tmp_path / "discarded-fix-1.patch"

    git.write_patch(str(repo), head, tree, str(patch))
    sh("git", "reset", "-q", "--hard", head)
    sh("git", "clean", "-q", "-fd")
    sh("git", "apply", str(patch))

    assert git.working_tree_hash(str(repo)) == tree


def test_a_patch_the_disk_had_no_room_for_is_an_error_and_leaves_no_half_of_one(tmp_path):
    class FullDisk:
        """As git behaves: it reports the failure when it writes to stdout, and exits 0 when it was given --output."""

        def run(self, argv, cwd, env, timeout_seconds, stdin="", stdout_path=None):
            output = stdout_path or next(argument.partition("=")[2] for argument in argv if argument.startswith("--output="))
            Path(output).write_text("diff --git a/x b/x\n@@ -1")
            return CompletedRun(argv, 128, "", "fatal: write failure on standard output: No space left on device") if stdout_path else CompletedRun(argv, 0, "", "")

    patch = tmp_path / "discarded-fix-1.patch"

    with pytest.raises(RuntimeError, match="No space left on device"):
        GitCli(FullDisk(), env={}).write_patch(str(tmp_path), "base", "tree", str(patch))

    assert not patch.exists()


@pytest.mark.parametrize("setting", ["diff.context=0", "diff.submodule=log", "diff.ignoreSubmodules=all", "diff.noprefix=true", "diff.renames=copies"])
def test_a_persons_diff_settings_do_not_change_the_patch(repo, tmp_path, setting):  # noqa: F811
    (repo / "app.py").write_text("".join(f"line {number}\n" for number in range(9)))
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},lib")
    sh(repo, "git", "-c", "user.name=Dev", "-c", "user.email=d@example.com", "commit", "-q", "-m", "a file and a submodule")
    head = sh(repo, "git", "rev-parse", "HEAD")
    sh(repo, "git", "config", *setting.split("="))
    (repo / "app.py").write_text("".join(f"line {number}\n" for number in range(9) if number != 4))
    (repo / "copy.py").write_text("".join(f"line {number}\n" for number in range(9)))
    sh(repo, "git", "rm", "-q", "--cached", "lib")
    git, patch = GitCli(SubprocessRunner(), env={"PATH": os.environ["PATH"]}), tmp_path / "fix.patch"
    tree = git.working_tree_hash(str(repo))

    git.write_patch(str(repo), head, tree, str(patch))

    sh(repo, "git", "read-tree", "HEAD")
    sh(repo, "git", "apply", "--cached", str(patch))
    assert sh(repo, "git", "write-tree") == tree
