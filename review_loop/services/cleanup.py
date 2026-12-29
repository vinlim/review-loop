"""A finished run gives back what its pull request holds on this machine: the worktree, whatever the repository's teardown
commands drop, and the transcripts of the agents' sessions. Only what the pull request or a saved patch still holds is
deleted; anything else stays, with the reason. The caller holds the pull request's lock."""

from __future__ import annotations

import dataclasses
import itertools
import os
import shutil
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from review_loop.config.settings import RepositoryConfig
from review_loop.repositories import phases as phases_repo
from review_loop.repositories import runs as runs_repo
from review_loop.repositories import verification as verification_repo
from review_loop.services.phase_support import Deps, discarded_patch_path, next_log_path, project_env, record_discarded, remote_head
from review_loop.services.workspace import local_branch, run_commands, save_as_patch, workspace_path
from review_loop.types.protocols import Transcripts
from review_loop.types.result import Err, Ok, Result
from review_loop.types.run import Run

TEARDOWN_TIMEOUT_SECONDS = 600


class WorktreeFate(StrEnum):
    NONE = "none"  # there was no worktree
    REMOVED = "removed"
    KEPT = "kept"


@dataclass(frozen=True)
class Cleanup:
    path: str
    worktree: WorktreeFate = WorktreeFate.NONE
    detail: str = ""  # why the worktree stays, or what its removal left behind
    transcripts: Transcripts = Transcripts()
    stopped_run: str = ""  # the unfinished run that was ended first, because its pull request is closed


@dataclass(frozen=True)
class UnfinishedFix:
    base: str  # the newest commit the worktree shares with the pull request
    tree: str


Verdict = Result[UnfinishedFix | None, str]


def clean_up(deps: Deps, run: Run, dry_run: bool = False) -> Cleanup:
    """What git, a command or the disk refuses does not raise: the run is over either way, so the reason is recorded on it and
    returned. A worktree that stays keeps its transcripts. `dry_run` reaches the same verdict and changes nothing."""
    path = worktree_of(deps, run)
    if not path:
        return Cleanup(path)
    other = runs_repo.find_active_run(deps.conn, run.repo, run.pr_number)
    if other is not None and other.id != run.id:
        return Cleanup(path, WorktreeFate.KEPT, f"run {other.id} can still resume in it")
    if not dry_run:
        deps.git.worktree_recover(path)
    cleanup = _give_back(deps, run, path, dry_run) if has_worktree(deps, path) else Cleanup(path)
    if not dry_run:
        _record(deps, run, cleanup)  # first, because deleting a folder is slow enough to be interrupted
        cleanup = _delete_what_moved_aside(cleanup)
    if cleanup.worktree != WorktreeFate.KEPT:
        cleanup = _give_back_transcripts(deps, run, cleanup, dry_run)
    if not dry_run:
        _record(deps, run, cleanup)
    return cleanup


def worktree_of(deps: Deps, run: Run) -> str:
    """Where the run's worktree is or would be: a run stopped before its preparation finished never recorded it."""
    repo_config = deps.settings.repositories.get(run.repo)
    return run.worktree_path or (workspace_path(repo_config, run.pr_number) if repo_config else "")


def has_worktree(deps: Deps, path: str) -> bool:
    return bool(path) and (deps.git.worktree_exists(path) or Path(path).exists())


def _record(deps: Deps, run: Run, cleanup: Cleanup) -> None:
    if cleanup.worktree == WorktreeFate.NONE:
        return
    run.worktree_path, run.extra["worktree_cleanup"] = cleanup.path, {"status": cleanup.worktree.value, "detail": cleanup.detail}
    runs_repo.save_run_keeping_control(deps.conn, run)


def _give_back(deps: Deps, run: Run, path: str, dry_run: bool) -> Cleanup:
    """The worktree out of git and its folder moved aside to be deleted. Any refusal or failure leaves it where it is."""
    repo_config = deps.settings.repositories.get(run.repo)
    if repo_config is None:
        return Cleanup(path, WorktreeFate.KEPT, f"{run.repo} is no longer registered")
    verdict = _judge(deps, run, repo_config, path)
    if verdict.ok and dry_run:
        return Cleanup(path, WorktreeFate.REMOVED, "unpushed changes would be saved as a patch" if verdict.value else "")
    if verdict.ok and repo_config.workspace.teardown:
        return _tear_down_and_take_out(deps, run, repo_config, path)
    return _take_out(deps, run, repo_config, path, verdict)


def _take_out(deps: Deps, run: Run, repo_config: RepositoryConfig, path: str, verdict: Verdict) -> Cleanup:
    """Judged once more where the folder has moved to, because a person can save a file while git answers or the patch is written."""
    if not verdict.ok:
        return Cleanup(path, WorktreeFate.KEPT, verdict.error)
    try:
        detail = f"unpushed changes saved as {_save(deps, run, path, verdict.value)}" if verdict.value else ""
        deps.git.worktree_remove(str(repo_config.local_path), path, str(_free_place_aside(path)),
                                 unchanged=lambda moved: _judge(deps, run, repo_config, moved) == verdict)
    except (RuntimeError, OSError) as error:
        return Cleanup(path, WorktreeFate.KEPT, _one_line(error))
    return Cleanup(path, WorktreeFate.REMOVED, detail)


def _judge(deps: Deps, run: Run, repo_config: RepositoryConfig, path: str) -> Verdict:
    """Ok when the pull request already has everything in the worktree, or when the rest is the loop's own unfinished fix, which
    comes back to be saved. Err says why the worktree has to stay, and what git cannot answer is a reason too."""
    try:
        return _what_would_be_lost(deps, run, repo_config, path)
    except (RuntimeError, OSError) as error:
        return Err(_one_line(error))


def _what_would_be_lost(deps: Deps, run: Run, repo_config: RepositoryConfig, path: str) -> Verdict:
    if not deps.git.worktree_exists(path):
        return Err("it is no longer a git worktree, so review-loop cannot tell what it holds")
    if deps.git.worktree_locked(path):
        return Err("someone ran `git worktree lock` on it")
    branch = deps.git.current_branch(path)
    if branch != local_branch(run.pr_number):
        return Err(f"{branch} is checked out there, not the branch review-loop made")
    if unseen := deps.git.blind_spots(path):
        return Err(f"git would not report a change in {_a_few(unseen)}")
    if changed := _changed_teardown_scripts(deps, run, repo_config, path):
        return Err(f"its copy of {_a_few(changed)} differs from the base branch, and teardown names it")
    head = deps.git.head_sha(path)
    shared = _shared_commit(deps, run, repo_config, path, head)
    if shared == head and deps.git.is_clean(path):
        return Ok(None)
    history = runs_repo.list_runs_of_pull(deps.conn, run.repo, run.pr_number)
    if shared != head and any(past.extra.get("unpushed_commits") for past in history):
        return Err("it holds verified commits that were not pushed")
    tree, own_trees = deps.git.working_tree_hash(path), _trees_the_loop_left(deps, history)
    if tree not in own_trees:
        return Err("it holds changes review-loop did not make")
    if deps.git.staged_tree_hash(path) not in own_trees | {deps.git.commit_tree(path, head)}:
        return Err("it holds staged changes review-loop did not make")
    if missing := deps.git.changes_missing_from(path, tree):
        return Err(f"a patch would not hold the change in {_a_few(missing)}")
    return Ok(UnfinishedFix(shared, tree)) if shared else Err("git cannot tell where its unpushed changes start")


def _trees_the_loop_left(deps: Deps, history: list[Run]) -> set[str]:
    """What the author or the checks left in the worktree, staged or not. A tree that changed under the checks holds an edit
    someone else made."""
    checked = [result for past in history for result in verification_repo.list_results(deps.conn, past.id)]
    return ({past.extra[key] for past in history for key in ("loop_tree", "fix_tree", "fix_staged") if past.extra.get(key)}
            | {result["tree_hash"] for result in checked if result["status"] != "tree_changed"})


def _shared_commit(deps: Deps, run: Run, repo_config: RepositoryConfig, path: str, head: str) -> str:
    """The newest commit the worktree shares with the pull request, "" when git cannot tell. The branch is asked only when the head
    the run recorded does not settle it: a push can land without being recorded, and other people push too."""
    try:
        shared = deps.git.merge_base(path, head, remote_head(run))
    except RuntimeError:  # the recorded head was never fetched, or is gone
        shared = ""
    if shared == head:
        return shared
    try:
        deps.git.fetch(str(repo_config.local_path), "origin", [run.head_ref])
        return deps.git.merge_base(path, head, deps.git.remote_branch_head(path, repo_config.remote, run.head_ref))
    except RuntimeError:  # offline, or the branch was deleted: what the run recorded has to do
        return shared


def _changed_teardown_scripts(deps: Deps, run: Run, repo_config: RepositoryConfig, path: str) -> list[str]:
    """A file in the checkout that the commands name, as a script or an option's value, is only as trusted as the base branch's
    copy. One outside the checkout is not the pull request's."""
    arguments = [argument for command in repo_config.workspace.teardown for argument in command]
    named = {os.path.normpath(name) for argument in arguments for name in (argument, argument.partition("=")[2])}
    inside = sorted(name for name in named if name != "." and not name.startswith(("/", "..")))
    differing = deps.git.paths_differing_from(path, run.merge_base_sha, inside) if inside else []
    return [name for name in differing if name in named]


def _tear_down_and_take_out(deps: Deps, run: Run, repo_config: RepositoryConfig, path: str) -> Cleanup:
    """The commands can need the worktree to find what to drop, so they run while it exists, and a failure keeps it for the next
    try. They can also take minutes, in which someone can save a file, so only a verdict given after them counts."""
    try:
        done, log = run_commands(repo_config.workspace.teardown, deps.process, path, project_env(deps, repo_config, run), TEARDOWN_TIMEOUT_SECONDS)
        log_path = next_log_path(deps, run, "teardown")
        log_path.write_text(log)
    except OSError as error:
        return Cleanup(path, WorktreeFate.KEPT, f"its teardown failed: {_one_line(error)}")
    if not done:
        return Cleanup(path, WorktreeFate.KEPT, f"its teardown failed; the log is {log_path}")
    if not has_worktree(deps, path):
        return Cleanup(path, WorktreeFate.REMOVED, "its teardown command removed it")
    cleanup = _take_out(deps, run, repo_config, path, _judge(deps, run, repo_config, path))
    return _with_note(cleanup, "its teardown has already run") if cleanup.worktree == WorktreeFate.KEPT else cleanup


def _save(deps: Deps, run: Run, path: str, fix: UnfinishedFix) -> Path:
    destination = discarded_patch_path(deps, run)
    save_as_patch(deps.git, path, fix.base, fix.tree, destination, lambda saved: record_discarded(deps, run, saved))
    return destination


def _give_back_transcripts(deps: Deps, run: Run, cleanup: Cleanup, dry_run: bool) -> Cleanup:
    sessions = phases_repo.session_ids(deps.conn, run.repo, run.pr_number)
    try:
        total = (deps.transcripts.measure if dry_run else deps.transcripts.remove)(cleanup.path, sessions)
    except OSError as error:
        return _with_note(cleanup, f"its transcripts could not be deleted: {error}")
    return dataclasses.replace(cleanup, transcripts=total)


def _aside(path: str) -> Path:
    """Beside the worktree, so moving there is a rename, and named after it, so the pull request's lock covers it too."""
    return Path(path).parent / ".removing" / Path(path).name


def _free_place_aside(path: str) -> Path:
    """Numbered, because an earlier worktree of the pull request can still be there with files that refused to go."""
    aside = _aside(path)
    aside.mkdir(parents=True, exist_ok=True)
    return next(place for number in itertools.count(1) if not (place := aside / str(number)).exists())


def _delete_what_moved_aside(cleanup: Cleanup) -> Cleanup:
    """This worktree's folder, and whatever an interrupted cleanup left there before it."""
    aside = _aside(cleanup.path)
    shutil.rmtree(aside, ignore_errors=True)
    return _with_note(cleanup, f"some files could not be deleted and are now in {aside}") if aside.exists() else cleanup


def _one_line(error: Exception) -> str:
    return " ".join(str(error).split())


def _a_few(names: list[str]) -> str:
    return ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def _with_note(cleanup: Cleanup, note: str) -> Cleanup:
    return dataclasses.replace(cleanup, detail="; ".join(filter(None, [cleanup.detail, note])))
