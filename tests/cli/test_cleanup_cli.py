"""A finished run gives its worktree back whichever command finished it, and says where the worktree went."""

import sqlite3
from pathlib import Path

import pytest

from review_loop.cli import main as cli_main
from review_loop.cli.main import main
from review_loop.repositories import runs as runs_repo
from review_loop.services import run_control
from review_loop.services.locks import RunLock
from review_loop.types.run import PauseReason, RunState
from tests.cli.test_detach import FakeSpawner
from tests.cli.test_main import URL, container
from tests.fakes.agent import FakeAgent
from tests.services.test_coordinator_phases import APPROVE
from tests.services.test_preflight import agents


def drivable(settings):
    """A container whose reviewer approves at once, so a start runs to completion."""
    box = container(settings)
    box.git.remote_heads["claude/change"] = "h" * 40  # the head FakeGitHub gives the pull request
    box.agents = {"codex": FakeAgent(), "claude": FakeAgent()}
    box.agents["codex"].reply(APPROVE)
    box.process.script(["bash", ".claude/worktree-setup.sh"])
    box.process.script([".claude/run-tests.sh", "changed"], stdout="Tests: 42 passed")
    box.process.script(["osascript"])
    return box


def worktree(settings):
    return str(settings.repositories["webapp"].worktree_root / "webapp-1004")


def the_run(box):
    return runs_repo.list_runs(box.conn)[0]


def removals(box):
    return [call for call in box.git.calls if call[0] == "worktree_remove"]


def test_a_run_that_completes_gives_its_worktree_back_and_says_so_before_the_closing_line(settings, capsys):
    box = drivable(settings)

    assert main(["start", URL, "--no-preflight"], container=box) == 0

    *_, cleanup, closing = capsys.readouterr().out.splitlines()
    assert cleanup == f"worktree removed: {worktree(settings)}"
    assert closing.startswith(f"run {the_run(box).id}: complete, outcome complete")
    assert box.git.worktrees == set() and len(removals(box)) == 1


def test_a_run_that_pauses_keeps_its_worktree_for_the_resume(settings, capsys):
    box = drivable(settings)
    box.agents["codex"].on_run = lambda request: main(["pause", the_run(box).id], container=box)

    assert main(["start", URL, "--no-preflight"], container=box) == 1

    assert the_run(box).state == RunState.PAUSED and box.git.worktrees == {worktree(settings)}
    assert removals(box) == [] and "worktree removed" not in capsys.readouterr().out


def test_a_worktree_that_has_to_stay_leaves_the_runs_outcome_and_exit_code_alone(settings, capsys):
    box = drivable(settings)
    box.git.refuse_removal = "fatal: cannot remove a locked working tree"
    Path(worktree(settings)).mkdir(parents=True)

    assert main(["start", URL, "--no-preflight"], container=box) == 0

    out = capsys.readouterr().out
    assert f"worktree kept: {worktree(settings)} (fatal: cannot remove a locked working tree)" in out and "outcome complete" in out


def test_a_cleanup_that_breaks_leaves_the_runs_outcome_and_exit_code_alone_too(settings, capsys):
    box = drivable(settings)

    def broken(*args, **options):
        raise sqlite3.OperationalError("database is locked")

    box.git.worktree_remove = broken

    assert main(["start", URL, "--no-preflight"], container=box) == 0

    printed = capsys.readouterr()
    assert "complete, outcome complete" in printed.out.splitlines()[-1]
    assert "database is locked" in printed.err and "`review-loop clean`" in printed.err


@pytest.mark.parametrize("flags, probe_passes", [([], False), (["--detach"], False), (["--detach"], True)])
def test_a_run_stopped_while_a_resume_probes_its_agents_still_gives_its_worktree_back(settings, capsys, flags, probe_passes):
    box = drivable(settings)
    main(["start", URL, "--no-run"], container=box)
    run = the_run(box)
    box.git.worktree_add("/repo", worktree(settings), "review-loop/pr-1004", run.head_sha)
    run.state, run.pause_reason, run.resume_state = RunState.PAUSED, PauseReason.AGENT_FAILED, RunState.REVIEWING
    runs_repo.save_run(box.conn, run)
    box.agents, box.spawn = agents(author_ok=probe_passes), FakeSpawner()
    box.process.script(["git", "init"])
    box.agents["claude"].on_run = lambda request: main(["stop", run.id], container=box)

    main(["resume", run.id, *flags], container=box)
    for spawned in box.spawn.calls:  # the coordinator a detached resume starts finds the run stopped
        assert main(spawned["argv"][3:], container=box) == 2

    assert the_run(box).state == RunState.CANCELLED and box.git.worktrees == set()
    assert f"worktree removed: {worktree(settings)}" in capsys.readouterr().out


def test_a_run_stopped_while_a_coordinator_drives_it_is_cleaned_up_by_that_coordinator(settings, capsys):
    box = drivable(settings)
    box.agents["codex"].on_run = lambda request: main(["stop", the_run(box).id], container=box)

    assert main(["start", URL, "--no-preflight"], container=box) == 1

    out = capsys.readouterr().out
    assert "its coordinator is still finishing a phase and cleans up after it" in out
    assert out.index("cleans up after it") < out.index("worktree removed:") < out.index("cancelled;")
    assert len(removals(box)) == 1


def with_a_paused_run(settings):
    box = drivable(settings)
    main(["start", URL, "--no-run"], container=box)
    run = the_run(box)
    box.git.worktree_add("/repo", worktree(settings), "review-loop/pr-1004", run.head_sha)
    run.state, run.pause_reason, run.resume_state = RunState.PAUSED, PauseReason.AGENT_FAILED, RunState.REVIEWING
    runs_repo.save_run(box.conn, run)
    return box, run.id


def stop_during(monkeypatch, owner, name, box, run_id):
    """A stop from another terminal, in the moment before the call named here does its work."""
    real = getattr(owner, name)

    def interrupted(*args, **options):
        monkeypatch.setattr(owner, name, real)
        main(["stop", run_id()], container=box)
        return real(*args, **options)

    monkeypatch.setattr(owner, name, interrupted)


@pytest.mark.parametrize("flags", [[], ["--no-run"]])
def test_a_stop_that_finds_a_resume_holding_the_lock_is_cleaned_up_when_the_resume_ends(settings, capsys, monkeypatch, flags):
    box, run_id = with_a_paused_run(settings)
    stop_during(monkeypatch, box.git, "remote_branch_head", box, lambda: run_id)

    main(["resume", run_id, *flags], container=box)

    assert the_run(box).state == RunState.CANCELLED and box.git.worktrees == set() and len(removals(box)) == 1
    assert f"worktree removed: {worktree(settings)}" in capsys.readouterr().out
    assert not RunLock(settings.state_dir, "webapp", 1004).is_held()


def test_a_stop_that_lands_while_a_coordinator_reports_its_pause_is_cleaned_up_too(settings, capsys, monkeypatch):
    box = drivable(settings)
    box.agents["codex"].on_run = lambda request: main(["pause", the_run(box).id], container=box)
    stop_during(monkeypatch, cli_main, "_report_final", box, lambda: the_run(box).id)

    main(["start", URL, "--no-preflight"], container=box)

    assert the_run(box).state == RunState.CANCELLED and box.git.worktrees == set()
    assert f"worktree removed: {worktree(settings)}" in capsys.readouterr().out


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, sqlite3.OperationalError])
def test_a_cleanup_that_was_interrupted_is_left_for_the_next_one(settings, capsys, interruption):
    """Trying again at once would run teardown a second time, against the wish of whoever pressed Ctrl-C."""
    box, tries = drivable(settings), []

    def interrupted(*args, **options):
        tries.append(args)
        raise interruption("now")

    box.git.worktree_remove = interrupted
    try:
        main(["start", URL, "--no-preflight"], container=box)
    except KeyboardInterrupt:
        pass

    assert len(tries) == 1 and the_run(box).state == RunState.COMPLETE and "worktree_cleanup" not in the_run(box).extra


def test_show_does_not_call_a_worktree_kept_that_has_gone_since(settings, capsys):
    box, run_id = with_a_paused_run(settings)
    box.git.clean[worktree(settings)] = False
    Path(worktree(settings)).mkdir(parents=True)
    main(["stop", run_id], container=box)
    main(["show", run_id], container=box)
    assert "(kept: it holds changes review-loop did not make)" in capsys.readouterr().out

    Path(worktree(settings)).rmdir()
    main(["show", run_id], container=box)

    assert f"worktree: {worktree(settings)} (gone: it was kept when the run ended: it holds changes review-loop did not make)" in capsys.readouterr().out


def test_stop_cleans_up_itself_when_no_coordinator_has_the_run(settings, capsys):
    box = drivable(settings)
    main(["start", URL, "--no-run"], container=box)
    box.git.worktree_add("/repo", worktree(settings), "review-loop/pr-1004", "h" * 40)
    capsys.readouterr()

    assert main(["stop", the_run(box).id], container=box) == 0

    assert capsys.readouterr().out.splitlines() == [f"stopped {the_run(box).id}; its records are kept", f"worktree removed: {worktree(settings)}"]
    assert not RunLock(settings.state_dir, "webapp", 1004).is_held()


def test_stop_names_what_keeps_the_worktree(settings, capsys):
    box = drivable(settings)
    main(["start", URL, "--no-run"], container=box)
    box.git.worktree_add("/repo", worktree(settings), "review-loop/pr-1004", "h" * 40)
    box.git.clean[worktree(settings)] = False
    Path(worktree(settings)).mkdir(parents=True)
    capsys.readouterr()

    assert main(["stop", the_run(box).id], container=box) == 0

    assert f"worktree kept: {worktree(settings)} (it holds changes review-loop did not make)" in capsys.readouterr().out
    assert box.git.worktrees == {worktree(settings)}


def test_show_says_what_became_of_the_worktree(settings, capsys):
    box = drivable(settings)
    main(["start", URL, "--no-preflight"], container=box)
    capsys.readouterr()

    main(["show", the_run(box).id], container=box)

    assert f"worktree: {worktree(settings)} (removed)" in capsys.readouterr().out.splitlines()


def test_wait_says_where_the_worktree_went(settings, capsys):
    box = drivable(settings)
    main(["start", URL, "--no-preflight"], container=box)
    capsys.readouterr()

    assert main(["wait", the_run(box).id, "--interval", "0"], container=box) == 0

    assert capsys.readouterr().out.splitlines()[-2] == f"worktree removed: {worktree(settings)}"


def test_a_run_that_never_had_a_worktree_says_nothing_about_one(settings, capsys):
    box = drivable(settings)
    main(["start", URL, "--no-run"], container=box)
    capsys.readouterr()

    main(["stop", the_run(box).id], container=box)

    assert "worktree" not in capsys.readouterr().out


def test_a_run_of_a_repository_no_longer_registered_can_still_be_stopped(settings, capsys):
    box = drivable(settings)
    main(["start", URL, "--no-run"], container=box)
    settings.repositories.clear()

    assert main(["stop", the_run(box).id], container=box) == 0

    assert the_run(box).state == RunState.CANCELLED


def test_the_transcripts_of_the_runs_sessions_go_with_the_worktree(settings, capsys):
    box = drivable(settings)
    folder = box.claude_projects / "".join(c if c.isalnum() else "-" for c in worktree(settings))
    folder.mkdir(parents=True)
    (folder / "sess-review.jsonl").write_text("x")
    box.agents["codex"].outputs.clear()
    box.agents["codex"].reply(APPROVE, session_id="sess-review")

    main(["start", URL, "--no-preflight"], container=box)

    assert not folder.exists()


# --- clean ------------------------------------------------------------------------------------------------------

def leave_worktrees(settings, box, *pulls):
    """Finished runs from before cleanup existed: the worktree is still there."""
    import dataclasses

    main(["start", URL, "--no-run"], container=box)
    first = the_run(box)
    for number in pulls:
        path = str(settings.repositories["webapp"].worktree_root / f"webapp-{number}")
        run = dataclasses.replace(first, id=f"webapp-{number}", pr_number=number, state=RunState.COMPLETE, worktree_path=path)
        runs_repo.create_run(box.conn, run)
        box.git.worktree_add("/repo", path, f"review-loop/pr-{number}", run.head_sha)
    return [str(settings.repositories["webapp"].worktree_root / f"webapp-{number}") for number in pulls]


def test_clean_lists_what_it_removes_and_keeps_then_the_totals(settings, capsys):
    box = drivable(settings)
    one, two = leave_worktrees(settings, box, 1, 2)
    box.git.clean[two] = False
    capsys.readouterr()

    assert main(["clean"], container=box) == 0

    assert capsys.readouterr().out.splitlines() == [f"removed {one}", f"kept {two} (it holds changes review-loop did not make)",
                                                    "removed 1 worktree and 0 transcripts; kept 1 worktree"]
    assert box.git.worktrees == {two}


def test_a_dry_run_of_clean_says_what_would_happen(settings, capsys):
    box = drivable(settings)
    one, two = leave_worktrees(settings, box, 1, 2)
    folder = box.claude_projects / "".join(c if c.isalnum() else "-" for c in one)
    folder.mkdir(parents=True)
    (folder / "sess-1.jsonl").write_text("x" * 2_500_000)
    from review_loop.repositories import phases as phases_repo
    phases_repo.finish_attempt(box.conn, phases_repo.record_attempt(box.conn, "webapp-1", "fix", 1, 1, "t"), "ok", "t", "sess-1")
    capsys.readouterr()

    assert main(["clean", "--dry-run"], container=box) == 0

    assert capsys.readouterr().out.splitlines() == [f"would remove {one}", f"would remove {two}",
                                                    "would remove 2 worktrees and 1 transcript (2.5 MB); would keep 0 worktrees"]
    assert box.git.worktrees == {one, two} and (folder / "sess-1.jsonl").exists()


def test_clean_says_which_unfinished_runs_it_stopped_and_why(settings, capsys):
    box = drivable(settings)
    main(["start", URL, "--no-run"], container=box)
    box.github.add_pull(1004, state="closed")
    capsys.readouterr()

    main(["clean"], container=box)

    assert capsys.readouterr().out.splitlines()[0] == f"stopped {the_run(box).id}: its pull request is closed"
    assert the_run(box).state == RunState.CANCELLED


def test_clean_says_what_is_left_of_a_worktree_that_is_gone(settings, capsys):
    from review_loop.repositories import phases as phases_repo

    box = drivable(settings)
    [one] = leave_worktrees(settings, box, 1)
    box.git.worktrees.clear()
    phases_repo.finish_attempt(box.conn, phases_repo.record_attempt(box.conn, "webapp-1", "fix", 1, 1, "t"), "ok", "t", "sess-1")
    subagents = box.claude_projects / "".join(c if c.isalnum() else "-" for c in one) / "sess-1"
    subagents.mkdir(parents=True)
    (subagents / "agent.jsonl").write_text("x")
    subagents.chmod(0o500)
    capsys.readouterr()

    assert main(["clean"], container=box) == 0
    subagents.chmod(0o700)

    first, total = capsys.readouterr().out.splitlines()
    assert first.startswith(f"no worktree at {one}, but its transcripts could not be deleted: ")
    assert total == "removed 0 worktrees and 0 transcripts; kept 0 worktrees"


def test_clean_with_nothing_to_do_says_so(settings, capsys):
    assert main(["clean"], container=container(settings)) == 0

    assert capsys.readouterr().out == "nothing to clean up\n"
