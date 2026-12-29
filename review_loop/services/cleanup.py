"""A finished run gives back what its pull request holds on this machine: the worktree, whatever the repository's teardown
commands drop, and the transcripts of the agents' sessions. Only what the pull request or a saved patch still holds is
deleted; anything else stays, with the reason. The caller holds the pull request's lock."""

from __future__ import annotations

import dataclasses
import itertools
import shutil
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from review_loop.config.settings import RepositoryConfig
from review_loop.repositories import phases as phases_repo
from review_loop.repositories import runs as runs_repo
from review_loop.services.phase_support import Deps, discarded_patch_path, next_log_path, project_env, record_discarded, remote_head
from review_loop.services.workspace import local_branch, run_commands, save_as_patch, script_files, workspace_path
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


def clean_up(deps: Deps, run: Run, dry_run: bool = False) -> Cleanup:
    """What git, a command or the disk refuses does not raise: the run is over either way, so the reason is recorded on it and
    returned. A worktree that stays keeps its transcripts. `dry_run` reaches the same verdict and changes nothing."""
    path = worktree_of(deps, run)
    if not path:
        return Cleanup(path)
    other = runs_repo.find_active_run(deps.conn, run.repo, run.pr_number)
    if other is not None and other.id != run.id:
        return Cleanup(path, WorktreeFate.KEPT, f"run {other.id} can still resume in it")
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
    try:
        verdict = _judge(deps, run, repo_config, path)
        if verdict.ok and repo_config.workspace.teardown and not dry_run:
            verdict = _tear_down_and_judge_again(deps, run, repo_config, path)
        if not verdict.ok:
            return Cleanup(path, WorktreeFate.KEPT, verdict.error)
        if dry_run:
            return Cleanup(path, WorktreeFate.REMOVED, "unpushed changes would be saved as a patch" if verdict.value else "")
        detail = f"unpushed changes saved as {_save(deps, run, path, verdict.value)}" if verdict.value else ""
        deps.git.worktree_remove(str(repo_config.local_path), path, str(_free_place_aside(path)))
    except (RuntimeError, OSError) as error:
        return Cleanup(path, WorktreeFate.KEPT, " ".join(str(error).split()))
    return Cleanup(path, WorktreeFate.REMOVED, detail)


def _judge(deps: Deps, run: Run, repo_config: RepositoryConfig, path: str) -> Result[UnfinishedFix | None, str]:
    """Ok when the pull request already has everything in the worktree, or when the rest is the loop's own unfinished fix, which
    comes back to be saved. Err says why the worktree has to stay."""
    if not deps.git.worktree_exists(path):
        return Err("it is no longer a git worktree, so review-loop cannot tell what it holds")
    if deps.git.worktree_locked(path):
        return Err("someone ran `git worktree lock` on it")
    branch = deps.git.current_branch(path)
    if branch != local_branch(run.pr_number):
        return Err(f"{branch} is checked out there, not the branch review-loop made")
    if unseen := deps.git.blind_spots(path):
        more = f" and {len(unseen) - 3} more" if len(unseen) > 3 else ""
        return Err(f"git would not report a change in {', '.join(unseen[:3])}{more}")
    if changed := _changed_teardown_scripts(deps, run, repo_config, path):
        return Err(f"its copy of {', '.join(changed)} differs from the base branch, and teardown would run it")
    head = deps.git.head_sha(path)
    shared = _shared_commit(deps, run, repo_config, path, head)
    if shared == head and deps.git.is_clean(path):
        return Ok(None)
    history = runs_repo.list_runs_of_pull(deps.conn, run.repo, run.pr_number)
    if shared != head and any(past.extra.get("unpushed_commits") for past in history):
        return Err("it holds verified commits that were not pushed")
    tree = deps.git.working_tree_hash(path)
    if tree not in {past.extra.get(key) for past in history for key in ("loop_tree", "fix_tree")}:
        return Err("it holds changes review-loop did not make")
    return Ok(UnfinishedFix(shared, tree)) if shared else Err("git cannot tell where its unpushed changes start")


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
    """A script in the checkout is only as trusted as the base branch's copy. One given by absolute path is not the pull request's."""
    scripts = sorted(name for name in script_files(repo_config.workspace.teardown) if not Path(name).is_absolute())
    return deps.git.paths_differing_from(path, run.merge_base_sha, scripts) if scripts else []


def _tear_down_and_judge_again(deps: Deps, run: Run, repo_config: RepositoryConfig, path: str) -> Result[UnfinishedFix | None, str]:
    """The commands can need the worktree to find what to drop, so they run while it exists, and a failure keeps it for the next
    try. They can also take minutes, in which someone can save a file, so only a verdict given after them counts."""
    done, log = run_commands(repo_config.workspace.teardown, deps.process, path, project_env(deps, repo_config, run), TEARDOWN_TIMEOUT_SECONDS)
    log_path = next_log_path(deps, run, "teardown")
    log_path.write_text(log)
    if not done:
        return Err(f"its teardown failed; the log is {log_path}")
    verdict = _judge(deps, run, repo_config, path)
    return verdict if verdict.ok else Err(f"{verdict.error}; its teardown has already run")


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


def _with_note(cleanup: Cleanup, note: str) -> Cleanup:
    return dataclasses.replace(cleanup, detail="; ".join(filter(None, [cleanup.detail, note])))
