"""`review-loop clean`: the end-of-run cleanup for every pull request that missed it, because its coordinator died, its worktree
had to stay at the time, or its run was left unfinished and the pull request has closed since."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from pathlib import Path

from review_loop.repositories import runs as runs_repo
from review_loop.services import run_control
from review_loop.services.cleanup import Cleanup, WorktreeFate, clean_up, has_worktree, worktree_of
from review_loop.services.locks import AlreadyLocked, RunLock
from review_loop.services.phase_support import Deps, ref
from review_loop.types.run import Run


def sweep(deps: Deps, dry_run: bool = False) -> Iterator[Cleanup]:
    """One result, as it happens, for each pull request with something to remove, keep, stop or report, then one for each
    folder that no run accounts for."""
    accounted_for = set()
    for repo_name, pr_number in runs_repo.list_pulls(deps.conn):
        run = runs_repo.find_active_run(deps.conn, repo_name, pr_number) or runs_repo.list_runs_of_pull(deps.conn, repo_name, pr_number)[0]
        try:
            result = _sweep_pull(deps, run, dry_run)
        except Exception as error:  # noqa: BLE001 - the other pull requests still get their cleanup
            result = dataclasses.replace(_kept(deps, run, ""), detail=f"its cleanup failed: {error!r}")
        accounted_for.add(result.path)
        if result.worktree != WorktreeFate.NONE or result.detail or result.transcripts.count or result.stopped_run:
            yield result
    for folder in _folders(deps):
        if str(folder) not in accounted_for:
            yield Cleanup(str(folder), WorktreeFate.KEPT, "no run is recorded for it")


def _sweep_pull(deps: Deps, run: Run, dry_run: bool) -> Cleanup:
    """GitHub is asked before the lock is taken: a detached start leaves the lock free for its coordinator, which tries it once."""
    needed = _still_needed(deps, run) if _is_unfinished(deps, run) else ""
    if needed and _is_unfinished(deps, run):  # read again, because a stop can land while GitHub answers
        return _kept(deps, run, needed)
    lock = RunLock(deps.settings.state_dir, run.repo, run.pr_number)
    try:
        lock.acquire()
    except AlreadyLocked:
        return _kept(deps, run, "a coordinator is working in it")
    try:
        if not _is_unfinished(deps, run):
            return clean_up(deps, runs_repo.get_run(deps.conn, run.id), dry_run)
        if not dry_run:
            run_control.stop(deps.conn, run, deps.clock)
        return dataclasses.replace(clean_up(deps, runs_repo.get_run(deps.conn, run.id), dry_run), stopped_run=run.id)
    finally:
        lock.release()


def _is_unfinished(deps: Deps, run: Run) -> bool:
    return runs_repo.get_run(deps.conn, run.id).state not in runs_repo.TERMINAL_STATES


def _still_needed(deps: Deps, run: Run) -> str:
    """Why an unfinished run must be left alone, or "" when its pull request is closed and it can never continue."""
    try:
        pull = deps.github.fetch_pull(ref(run))
    except RuntimeError as error:
        return f"run {run.id} is unfinished, and GitHub did not say whether its pull request is open: {' '.join(str(error).split())}"
    return f"run {run.id} can still resume in it" if pull.state == "open" else ""


def _kept(deps: Deps, run: Run, reason: str) -> Cleanup:
    path = worktree_of(deps, run)
    return Cleanup(path, WorktreeFate.KEPT, reason) if has_worktree(deps, path) else Cleanup(path)


def _folders(deps: Deps) -> list[Path]:
    roots = {repo.worktree_root for repo in deps.settings.repositories.values()}
    return [folder for root in sorted(roots) if root.is_dir() for folder in sorted(root.iterdir())
            if folder.is_dir() and not folder.name.startswith(".")]
