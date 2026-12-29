"""The git binary behind the GitClient protocol."""

from __future__ import annotations

import contextlib
import itertools
import os
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from review_loop.types.protocols import ProcessRunner
from review_loop.types.result import Err, Ok, Result


class GitCli:
    def __init__(self, process: ProcessRunner, env: dict[str, str], timeout_seconds: int = 600):
        self.process = process
        self.env = env
        self.timeout_seconds = timeout_seconds

    def merge_base(self, repo_path: str, one: str, two: str) -> str:
        return self._git(repo_path, "merge-base", one, two)

    def is_ancestor(self, path: str, ancestor: str, descendant: str) -> bool:
        # Exit 1 is git's answer, not a failure; anything else is.
        completed = self.process.run(["git", "merge-base", "--is-ancestor", ancestor, descendant], cwd=path, env=self.env,
                                     timeout_seconds=self.timeout_seconds)
        if completed.exit_code not in (0, 1):
            raise RuntimeError(f"git merge-base --is-ancestor in {path} failed (exit {completed.exit_code}): {completed.stderr.strip()}")
        return completed.exit_code == 0

    def fetch(self, repo_path: str, remote: str, refs: list[str]) -> None:
        self._git(repo_path, "fetch", "--quiet", "--", remote, *refs)

    def worktree_exists(self, path: str) -> bool:
        return (Path(path) / ".git").exists()

    def worktree_add(self, repo_path: str, path: str, branch: str, start_point: str) -> None:
        if not Path(path).exists():
            self._forget_worktree(repo_path, path)
        self._git(repo_path, "worktree", "add", "-B", branch, path, start_point)

    def worktree_remove(self, repo_path: str, path: str, aside: str, unchanged: Callable[[str], bool]) -> None:
        """The folder moves in one step, so nothing half deleted ever stands at `path`. Nobody can save into it by its old path
        any more, which makes the look `unchanged` takes there the last one needed. What is in `aside` gets deleted, so the folder
        goes there only after that look. Git's record goes last: a kill before that leaves one that `worktree_add` drops."""
        leaving = _leaving(path)
        Path(path).rename(leaving)
        try:
            may_go = unchanged(leaving)
            if may_go:
                Path(leaving).rename(aside)
        except BaseException:
            _put_back(leaving, path)
            raise
        if not may_go:
            raise RuntimeError("something in it changed while it was being removed" + _put_back(leaving, path))
        self._forget_worktree(repo_path, path)

    def _forget_worktree(self, repo_path: str, path: str) -> None:
        """Drop git's record of a worktree whose folder is gone, because git refuses to add another at a path it still has one for.
        Its answer does not matter: usually there is none to drop, and one that stays is dropped before the next add."""
        with contextlib.suppress(OSError):
            self.process.run(["git", "worktree", "remove", path], cwd=repo_path, env=self.env, timeout_seconds=self.timeout_seconds)

    def worktree_recover(self, path: str) -> None:
        if Path(_leaving(path)).exists() and not (Path(path).exists() and any(Path(path).iterdir())):
            Path(_leaving(path)).rename(path)  # a rename replaces an empty folder

    def worktree_locked(self, path: str) -> bool:
        return (Path(path) / self._git(path, "rev-parse", "--git-path", "locked")).exists()

    def is_clean(self, path: str) -> bool:
        # Said outright, because a person's settings can make status leave untracked files out.
        return self._git(path, "status", "--porcelain", "--untracked-files=normal") == ""

    def blind_spots(self, path: str) -> list[str]:
        """Files marked skip-worktree or assume-unchanged, submodule folders with anything in them, and other repositories inside
        the worktree, unless git ignores them."""
        flagged, submodules, folders = [], [], set()
        for entry in _names(self._git_raw(path, "ls-files", "-v", "--stage", "-z")):
            attributes, name = entry.split("\t", 1)
            tag, mode, *_ = attributes.split()
            folders.update(str(folder) for folder in PurePosixPath(name).parents if folder.name)
            if mode == "160000":
                submodules += [name] if _holds_anything(Path(path) / name) else []
            elif (tag == "S" or tag.islower()) and _may_exist(path, name):  # a sparse checkout flags what it leaves out
                flagged.append(name)
        clones = [name for name in _names(self._git_raw(path, "ls-files", "--others", "--exclude-standard", "-z")) if name.endswith("/")]
        clones += [f"{folder}/" for folder in sorted(folders) if os.path.lexists(Path(path) / folder / ".git")]
        stored = Path(path) / self._git(path, "rev-parse", "--git-path", "modules")  # a submodule's branches outlive its deinit
        return flagged + clones + (submodules or ([str(stored)] if stored.is_dir() else []))

    def changes_missing_from(self, path: str, tree: str) -> list[str]:
        """Files `git status` calls changed since they were staged, although `tree` has them as they were staged: a clean filter
        takes the change out on the way into git."""
        status = self._git_raw(path, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")
        held = self._git_raw(path, "diff-tree", "-r", "--name-only", "-z", "--ignore-submodules=none", self.staged_tree_hash(path), tree)
        return sorted({entry[3:] for entry in _names(status) if entry[1] != " "} - set(_names(held)))

    def reset_hard(self, path: str, sha: str) -> None:
        self._git(path, "reset", "--hard", "--quiet", sha)

    def set_worktree_push_url(self, path: str, remote: str, url: str) -> None:
        """Make `url` the only push URL of `remote` in this worktree. It goes in the worktree's own config file, since every checkout reads the shared one."""
        if self._git(path, "config", "--local", "--type=bool", "--default=false", "--get", "extensions.worktreeConfig") != "true":
            raise RuntimeError(f"cannot set the push URL of {remote} for {path} alone: its repository has extensions.worktreeConfig off. "
                               f"Turn it on once with `git -C {path} config extensions.worktreeConfig true`")
        key = f"remote.{remote}.pushurl"
        # Push URLs add up across config files; the empty value drops any the shared config sets.
        self._git(path, "config", "--worktree", "--replace-all", key, "")
        self._git(path, "config", "--worktree", "--add", key, url)
        others = set(self._git(path, "remote", "get-url", "--push", "--all", remote).splitlines()) - {"", url}
        if others:
            raise RuntimeError(f"{remote} in {path} would still push to {', '.join(sorted(others))}; "
                               "clearing push URLs inherited from the shared config needs git 2.46 or newer")

    def changed_files(self, repo_path: str, base: str, head: str) -> list[str]:
        return _names(self._git_raw(repo_path, "diff", "--name-only", "-z", f"{base}..{head}"))

    def diff(self, repo_path: str, base: str, head: str) -> str:
        return self._git(repo_path, "diff", f"{base}..{head}") + "\n"

    def write_patch(self, path: str, base: str, tree: str, destination: str) -> None:
        """Written by git itself, so nothing strips a trailing blank context line or rewrites line endings, and by the command that
        does not read a person's `diff.*` settings, some of which leave changes out. It writes to stdout, because git exits 0 even
        when `--output` ran out of disk space and left the patch cut short."""
        try:
            self._git_raw(path, "diff-tree", "-p", "--no-color", "--binary", "--full-index", "--no-ext-diff", "--no-textconv",
                          "--ignore-submodules=none", "--src-prefix=a/", "--dst-prefix=b/", base, tree, "--",
                          stdout_path=str(Path(destination).resolve()))
        except RuntimeError:
            Path(destination).unlink(missing_ok=True)
            raise

    def log_between(self, repo_path: str, base: str, head: str) -> list[str]:
        lines = self._git(repo_path, "log", "--format=%H %s", f"{base}..{head}").splitlines()
        return [f"{line[:9]} {line[41:]}" for line in lines]

    def head_sha(self, path: str) -> str:
        return self._git(path, "rev-parse", "HEAD")

    def current_branch(self, path: str) -> str:
        return self._git(path, "rev-parse", "--abbrev-ref", "HEAD")

    def commit_tree(self, path: str, sha: str) -> str:
        return self._git(path, "rev-parse", f"{sha}^{{tree}}")

    def file_hash(self, path: str, sha: str, file: str) -> str:
        completed = self.process.run(["git", "rev-parse", f"{sha}:{file}"], cwd=path, env=self.env, timeout_seconds=self.timeout_seconds)
        return completed.stdout.strip() if completed.exit_code == 0 else ""

    def paths_differing_from(self, path: str, base: str, pathspecs: list[str]) -> list[str]:
        """Tracked paths whose working-tree content differs from base, and every untracked path, ignored ones included,
        limited to pathspecs."""
        tracked = self._git_raw(path, "diff", "--name-only", "-z", base, "--", *pathspecs)
        untracked = self._git_raw(path, "ls-files", "--others", "-z", "--", *pathspecs)
        return _names(tracked + untracked)

    def working_changed_files(self, path: str) -> list[str]:
        """Tracked paths that differ from HEAD, staged or not, both sides of a move included, and untracked paths git
        does not ignore."""
        tracked = self._git_raw(path, "diff", "--name-only", "-z", "--no-renames", "HEAD", "--")
        untracked = self._git_raw(path, "ls-files", "--others", "--exclude-standard", "-z", "--")
        return _names(tracked + untracked)

    def working_tree_hash(self, path: str) -> str:
        return self._tree_from_a_copy_of_the_index(path, ("add", "-A"), ("write-tree",))

    def staged_tree_hash(self, path: str) -> str:
        return self._tree_from_a_copy_of_the_index(path, ("write-tree",))

    def _tree_from_a_copy_of_the_index(self, path: str, *commands: tuple[str, ...]) -> str:
        """A copy, so a worktree that is not ours keeps its staging as found. The copy keeps the index's time, by which git tells
        that a file edited in the same second needs a closer look."""
        index = Path(path) / self._git(path, "rev-parse", "--git-path", "index")
        with tempfile.TemporaryDirectory() as scratch:
            copy = Path(scratch) / "index"
            if index.exists():
                shutil.copy2(index, copy)
            env = {**self.env, "GIT_INDEX_FILE": str(copy)}
            for args in commands:
                completed = self.process.run(["git", *args], cwd=path, env=env, timeout_seconds=self.timeout_seconds)
                if completed.exit_code != 0:
                    raise RuntimeError(f"git {' '.join(args)} in {path} failed (exit {completed.exit_code}): {completed.stderr.strip()}")
            return completed.stdout.strip()

    def stage_all_and_tree_hash(self, path: str) -> str:
        self._git(path, "add", "-A")
        return self._git(path, "write-tree")

    def commit(self, path: str, message: str) -> str:
        """No hooks at all: --no-verify leaves prepare-commit-msg running, and a hook could append a trailer."""
        self._git(path, "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "--no-verify", "-m", message)
        return self.head_sha(path)

    def commit_info(self, path: str, sha: str) -> tuple[str, str]:
        parents = self._git(path, "rev-list", "--parents", "-n", "1", sha).split()[1:]
        message = self._git(path, "log", "-1", "--format=%B", sha)
        return (parents[0] if parents else "", message)

    def push_guarded(self, path: str, url: str, sha: str, remote_branch: str, expected_remote_sha: str) -> Result[str, str]:
        """Push one verified commit to one branch: the remote must still show the expected parent, the push
        is by SHA with a lease and no implicit refs, and the remote must show the SHA afterwards."""
        remote_sha = self.remote_branch_head(path, url, remote_branch)
        if remote_sha == sha:
            return Ok(sha)
        if remote_sha != expected_remote_sha:
            return Err("head_changed")
        if remote_sha and not self.is_ancestor(path, remote_sha, sha):
            return Err("not_fast_forward")
        completed = self.process.run(["git", "push", "--quiet", "--no-follow-tags", "--recurse-submodules=no", url,
                                      f"{sha}:refs/heads/{remote_branch}", f"--force-with-lease=refs/heads/{remote_branch}:{expected_remote_sha}"],
                                     cwd=path, env=self.env, timeout_seconds=self.timeout_seconds)
        if completed.exit_code != 0:
            if "stale info" in completed.stderr or "rejected" in completed.stderr:
                return Err("head_changed")
            raise RuntimeError(f"git push to {remote_branch} failed (exit {completed.exit_code}): {completed.stderr.strip()}")
        if self.remote_branch_head(path, url, remote_branch) != sha:
            return Err("push_unverified")
        return Ok(sha)

    def remote_branch_head(self, path: str, url: str, branch: str) -> str:
        listed = self._git(path, "ls-remote", url, f"refs/heads/{branch}").split()
        return listed[0] if listed else ""

    def _git(self, cwd: str, *args: str) -> str:
        return self._git_raw(cwd, *args).strip()

    def _git_raw(self, cwd: str, *args: str, stdout_path: str | None = None) -> str:
        completed = self.process.run(["git", *args], cwd=cwd, env=self.env, timeout_seconds=self.timeout_seconds, stdout_path=stdout_path)
        if completed.exit_code != 0:
            raise RuntimeError(f"git {' '.join(args)} in {cwd} failed (exit {completed.exit_code}): {completed.stderr.strip()}")
        return completed.stdout


def _leaving(path: str) -> str:
    return f"{path}.leaving"


def _put_back(leaving: str, path: str) -> str:
    """Says where to find what was written at the old place meanwhile. It stays apart, because it can be a new version of a file
    or a fragment that must not replace one."""
    written = next(place for number in itertools.count(1) if not (place := Path(f"{path}.written-{number}")).exists())
    try:
        if Path(path).exists():
            Path(path).rename(written)
        Path(leaving).rename(path)
    except OSError as error:
        raise RuntimeError(f"it could not be moved back and is now at {leaving}: {error}") from error
    return f"; what was written at its old place meanwhile is in {written}" if written.exists() else ""


def _holds_anything(folder: Path) -> bool:
    return folder.is_dir() and any(folder.iterdir())


def _may_exist(path: str, name: str) -> bool:
    """A name that is not UTF-8 arrives with replacement characters and cannot be looked up, so it counts as there."""
    return "\ufffd" in name or os.path.lexists(Path(path) / name)


def _names(output: str) -> list[str]:
    """Paths from a -z listing, read unstripped: line output quotes unusual names, and stripping trims whitespace a
    name may start or end with."""
    return [name for name in output.split("\0") if name]
