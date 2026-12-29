"""`clean` gives every pull request the cleanup its run never got, and leaves alone what a run can still use."""

import dataclasses
import sqlite3

import pytest

from review_loop.repositories import phases as phases_repo
from review_loop.repositories import runs as runs_repo
from review_loop.repositories.db import connect, migrate
from review_loop.services import run_control
from review_loop.services.locks import RunLock
from review_loop.services.phase_support import Deps
from review_loop.services.sweep import sweep
from review_loop.types.run import Budgets, PauseReason, Run, RunState
from tests.fakes.clock import FakeClock
from tests.fakes.git import FakeGit
from tests.fakes.github import FakeGitHub
from tests.fakes.process import FakeProcessRunner
from tests.fakes.transcripts import FakeTranscripts


class Machine:
    """A state directory after a while of use, on fakes."""

    def __init__(self, settings, tmp_path):
        self.root = settings.repositories["webapp"].worktree_root
        self.conn = connect(":memory:")
        migrate(self.conn)
        self.git, self.github, self.transcripts = FakeGit(), FakeGitHub(), FakeTranscripts()
        self.deps = Deps(settings=settings, conn=self.conn, git=self.git, github=self.github, process=FakeProcessRunner(), clock=FakeClock(),
                         agents={}, prompts_dir=tmp_path, schemas_dir=tmp_path, base_env={}, runs_dir=tmp_path / "runs",
                         find_author_session=lambda *args: "", transcripts=self.transcripts)

    def add_run(self, pr, state=RunState.COMPLETE, worktree=True, **fields):
        run = Run(id=f"webapp-{pr}", repo="webapp", pr_number=pr, pr_url=f"https://github.com/acme/webapp/pull/{pr}", pr_author="vinlim",
                  head_ref=f"claude/{pr}", base_ref="main", head_sha="h" * 40, base_sha="b" * 40, merge_base_sha="m" * 40, state=state,
                  budgets=Budgets(7, 2, 1), versions={}, worktree_path=self.path(pr), created_at=f"2026-12-{pr:02}", updated_at="t",
                  pause_reason=PauseReason.CHECKS_FAILED if state == RunState.PAUSED else None, extra={"remote_head": "h" * 40})
        run = dataclasses.replace(run, **fields)
        runs_repo.create_run(self.conn, run)
        phases_repo.finish_attempt(self.conn, phases_repo.record_attempt(self.conn, run.id, "fix", 1, 1, "t"), "ok", "t", f"sess-{pr}")
        self.transcripts.sessions[self.path(pr)] = {f"sess-{pr}"}
        if worktree:
            self.git.worktree_add("/repo", self.path(pr), f"review-loop/pr-{pr}", "h" * 40)
        return run

    def path(self, pr):
        return str(self.root / f"webapp-{pr}")

    def sweep(self, dry_run=False):
        return {result.path: result for result in sweep(self.deps, dry_run=dry_run)}

    def state(self, pr):
        return runs_repo.get_run(self.conn, f"webapp-{pr}").state


@pytest.fixture
def machine(settings, tmp_path):
    return Machine(settings, tmp_path)


def test_every_finished_run_that_still_has_a_worktree_gives_it_back(machine):
    machine.add_run(1)
    machine.add_run(2, state=RunState.CANCELLED, worktree_path="")  # stopped before its preparation recorded the path

    results = machine.sweep()

    assert {path: result.worktree for path, result in results.items()} == {machine.path(1): "removed", machine.path(2): "removed"}
    assert machine.git.worktrees == set() and machine.transcripts.sessions == {machine.path(1): set(), machine.path(2): set()}


def test_a_run_that_can_still_resume_keeps_everything_and_is_named(machine):
    machine.add_run(3, state=RunState.PAUSED)
    machine.github.add_pull(3)

    result = machine.sweep()[machine.path(3)]

    assert result.worktree == "kept" and "webapp-3 can still resume" in result.detail
    assert machine.state(3) == RunState.PAUSED and machine.transcripts.sessions[machine.path(3)] == {"sess-3"}


@pytest.mark.parametrize("state", [RunState.PAUSED, RunState.REVIEWING])
def test_an_unfinished_run_whose_pull_request_closed_is_stopped_and_cleaned_up(machine, state):
    machine.add_run(4, state=state)
    machine.github.add_pull(4, state="closed")

    result = machine.sweep()[machine.path(4)]

    assert result.worktree == "removed" and result.stopped_run == "webapp-4" and machine.state(4) == RunState.CANCELLED


def test_a_dry_run_reports_the_same_and_stops_nothing(machine):
    machine.add_run(4, state=RunState.PAUSED)
    machine.github.add_pull(4, state="closed")

    result = machine.sweep(dry_run=True)[machine.path(4)]

    assert result.worktree == "removed" and result.stopped_run == "webapp-4" and result.transcripts.count == 1
    assert machine.state(4) == RunState.PAUSED and machine.git.worktrees == {machine.path(4)}


def test_a_pull_request_github_cannot_answer_for_keeps_its_unfinished_run(machine):
    machine.add_run(5, state=RunState.PAUSED)

    def unreachable(ref):
        raise RuntimeError("gh api failed (exit 1): HTTP 502")

    machine.github.fetch_pull = unreachable

    result = machine.sweep()[machine.path(5)]

    assert result.worktree == "kept" and "HTTP 502" in result.detail and machine.state(5) == RunState.PAUSED


def test_a_worktree_a_coordinator_is_working_in_is_left_alone(machine, settings):
    machine.add_run(6)
    lock = RunLock(settings.state_dir, "webapp", 6)
    lock.acquire()
    try:
        result = machine.sweep()[machine.path(6)]
    finally:
        lock.release()

    assert result.worktree == "kept" and "coordinator" in result.detail and machine.git.worktrees == {machine.path(6)}


def test_a_later_run_decides_for_the_pull_request(machine):
    machine.add_run(7)
    machine.add_run(7, id="webapp-7-2", state=RunState.PAUSED, created_at="2026-12-28", worktree=False)
    machine.github.add_pull(7)

    result = machine.sweep()[machine.path(7)]

    assert result.worktree == "kept" and "webapp-7-2 can still resume" in result.detail


def test_transcripts_outliving_their_worktree_go_and_a_pull_request_with_nothing_left_is_not_mentioned(machine):
    machine.add_run(8, worktree=False)
    machine.add_run(9, worktree=False)
    machine.transcripts.sessions[machine.path(9)] = set()

    results = machine.sweep()

    assert list(results) == [machine.path(8)] and results[machine.path(8)].worktree == "none" and results[machine.path(8)].transcripts.count == 1


def test_an_unfinished_run_without_a_worktree_keeps_its_transcripts_without_a_word(machine):
    machine.add_run(10, state=RunState.PAUSED, worktree=False)
    machine.github.add_pull(10)

    assert machine.sweep() == {} and machine.transcripts.sessions[machine.path(10)] == {"sess-10"}


def test_a_folder_no_run_is_recorded_for_stays_and_is_named(machine):
    (machine.root / "webapp-999").mkdir(parents=True)
    (machine.root / ".removing").mkdir()
    (machine.root / ".DS_Store").write_text("")

    results = machine.sweep()

    assert {path: result.detail for path, result in results.items()} == {str(machine.root / "webapp-999"): "no run is recorded for it"}


def test_transcripts_that_cannot_be_deleted_are_mentioned_even_when_the_worktree_is_long_gone(machine):
    machine.add_run(11, worktree=False)
    machine.transcripts.failure = PermissionError("projects is read-only")

    result = machine.sweep()[machine.path(11)]

    assert result.worktree == "none" and "projects is read-only" in result.detail


def test_a_pull_request_whose_cleanup_breaks_is_named_and_the_next_one_still_gets_its_own(machine):
    machine.add_run(12)
    machine.add_run(13)
    head_sha = machine.git.head_sha

    def broken(path):
        if path == machine.path(12):
            raise sqlite3.OperationalError("database is locked")
        return head_sha(path)

    machine.git.head_sha = broken

    results = machine.sweep()

    assert results[machine.path(12)].worktree == "kept" and "database is locked" in results[machine.path(12)].detail
    assert results[machine.path(13)].worktree == "removed"


def while_github_answers(machine, pr, happens):
    fetch = machine.github.fetch_pull

    def fetch_pull(ref):
        happens()
        return fetch(ref)

    machine.github.add_pull(pr)
    machine.github.fetch_pull = fetch_pull


def test_github_is_asked_with_the_lock_free_so_a_detached_coordinator_starting_now_can_take_it(machine, settings):
    machine.add_run(14, state=RunState.PAUSED)
    held = []
    while_github_answers(machine, 14, lambda: held.append(RunLock(settings.state_dir, "webapp", 14).is_held()))

    machine.sweep()

    assert held == [False]


def test_a_run_stopped_while_github_answers_is_cleaned_up_like_any_other(machine):
    run = machine.add_run(15, state=RunState.PAUSED)
    while_github_answers(machine, 15, lambda: run_control.stop(machine.conn, run, machine.deps.clock))

    result = machine.sweep()[machine.path(15)]

    assert result.worktree == "removed" and result.stopped_run == ""
