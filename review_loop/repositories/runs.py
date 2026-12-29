from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict

from review_loop.types.run import AgentChoice, Budgets, Outcome, PauseReason, Run, RunState

TERMINAL_STATES = (RunState.COMPLETE, RunState.FAILED, RunState.CANCELLED)
ACTIVE_STATES = tuple(state.value for state in RunState if state not in TERMINAL_STATES)
_NOT_TERMINAL = f"state not in ({', '.join('?' for _ in TERMINAL_STATES)})"
_TERMINAL_VALUES = tuple(state.value for state in TERMINAL_STATES)

_COLUMNS = (
    "id, repo, pr_number, pr_url, pr_author, head_ref, base_ref, head_sha, base_sha, merge_base_sha, state, "
    "pause_reason, resume_state, outcome, pass_no, budgets_json, versions_json, worktree_path, local_branch, "
    "author_session, extra_json, agents_json, created_at, updated_at"
)


def create_run(conn: sqlite3.Connection, run: Run) -> None:
    conn.execute(
        f"insert into runs ({_COLUMNS}) values ({', '.join('?' for _ in _COLUMNS.split(', '))})",
        _row_values(run),
    )


def save_run(conn: sqlite3.Connection, run: Run) -> None:
    _update(conn, run, "1 = 1", ())


def save_run_unless_controlled(conn: sqlite3.Connection, run: Run) -> bool:
    """Write unless a person cancelled the run or paused it by hand meanwhile: that control wins over the coordinator.
    One statement, so nothing can land between the check and the write."""
    return _update(conn, run, "state != ? and not (state = ? and pause_reason = ?)",
                   (RunState.CANCELLED.value, RunState.PAUSED.value, PauseReason.MANUAL.value))


def save_run_if_unchanged(conn: sqlite3.Connection, run: Run, seen_state: RunState, seen_pause_reason: PauseReason | None,
                          seen_updated_at: str) -> bool:
    """Write only while the row still reads as it was seen; a write that lost the race leaves the other party's state alone."""
    return _update(conn, run, "state = ? and coalesce(pause_reason, '') = ? and updated_at = ?",
                   (seen_state.value, seen_pause_reason.value if seen_pause_reason else "", seen_updated_at))


def pause_manually(conn: sqlite3.Connection, run_id: str, at: str) -> tuple[bool, Run | None]:
    """A person's pause touches only the control columns, so progress a coordinator persisted after the caller read the
    run is kept; where the run resumes comes from the state on the row, not from the caller's copy. A finished run is
    left as it is: the first value says whether the pause applied, the second is the row as it stands."""
    cursor = conn.execute("update runs set resume_state = case when state = ? then resume_state else state end, state = ?, "
                          f"pause_reason = ?, updated_at = ? where id = ? and {_NOT_TERMINAL}",
                          (RunState.PAUSED.value, RunState.PAUSED.value, PauseReason.MANUAL.value, at, run_id, *_TERMINAL_VALUES))
    return cursor.rowcount == 1, get_run(conn, run_id)


def cancel(conn: sqlite3.Connection, run_id: str, at: str) -> tuple[bool, Run | None]:
    """A stop touches only the control columns, for the same reason, and a finished run keeps its outcome."""
    cursor = conn.execute(f"update runs set state = ?, pause_reason = null, resume_state = null, updated_at = ? where id = ? and {_NOT_TERMINAL}",
                          (RunState.CANCELLED.value, at, run_id, *_TERMINAL_VALUES))
    return cursor.rowcount == 1, get_run(conn, run_id)


CONTROL_COLUMNS = ("state", "pause_reason", "resume_state")
_CONTROLLED = "(state = 'cancelled' or (state = 'paused' and pause_reason = 'manual'))"


def save_run_keeping_control(conn: sqlite3.Connection, run: Run) -> Run | None:
    """Write the run's progress (pass, head, extra, everything but the control columns) unconditionally, and the control
    columns only while no person has cancelled the run or paused it by hand. One statement, so a coordinator checkpoint
    taken while a pause landed keeps the work and the pause both; the row as it stands comes back."""
    columns = _COLUMNS.split(", ")
    values = dict(zip(columns, _row_values(run)))
    progress = [column for column in columns[1:] if column not in CONTROL_COLUMNS]
    assignments = [f"{column} = ?" for column in progress]
    assignments += [f"{column} = case when {_CONTROLLED} then {column} else ? end" for column in CONTROL_COLUMNS]
    params = [values[column] for column in progress] + [values[column] for column in CONTROL_COLUMNS] + [run.id]
    conn.execute(f"update runs set {', '.join(assignments)} where id = ?", params)
    return get_run(conn, run.id)


def _update(conn: sqlite3.Connection, run: Run, condition: str, params: tuple) -> bool:
    columns = _COLUMNS.split(", ")
    assignments = ", ".join(f"{column} = ?" for column in columns[1:])
    cursor = conn.execute(f"update runs set {assignments} where id = ? and {condition}", (*_row_values(run)[1:], run.id, *params))
    return cursor.rowcount == 1


def get_run(conn: sqlite3.Connection, run_id: str) -> Run | None:
    row = conn.execute(f"select {_COLUMNS} from runs where id = ?", (run_id,)).fetchone()
    return _from_row(row) if row else None


def find_active_run(conn: sqlite3.Connection, repo: str, pr_number: int) -> Run | None:
    placeholders = ", ".join("?" for _ in ACTIVE_STATES)
    row = conn.execute(
        f"select {_COLUMNS} from runs where repo = ? and pr_number = ? and state in ({placeholders}) order by created_at desc",
        (repo, pr_number, *ACTIVE_STATES),
    ).fetchone()
    return _from_row(row) if row else None


def list_runs(conn: sqlite3.Connection) -> list[Run]:
    rows = conn.execute(f"select {_COLUMNS} from runs order by created_at desc").fetchall()
    return [_from_row(row) for row in rows]


def list_pulls(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    """Every repository and pull request number that has had a run."""
    return [(row[0], row[1]) for row in conn.execute("select distinct repo, pr_number from runs order by repo, pr_number")]


def list_runs_of_pull(conn: sqlite3.Connection, repo: str, pr_number: int) -> list[Run]:
    rows = conn.execute(f"select {_COLUMNS} from runs where repo = ? and pr_number = ? order by created_at desc", (repo, pr_number))
    return [_from_row(row) for row in rows]


def _row_values(run: Run) -> tuple:
    return (
        run.id, run.repo, run.pr_number, run.pr_url, run.pr_author, run.head_ref, run.base_ref, run.head_sha,
        run.base_sha, run.merge_base_sha, run.state.value,
        run.pause_reason.value if run.pause_reason else None,
        run.resume_state.value if run.resume_state else None,
        run.outcome.value if run.outcome else None,
        run.pass_no, json.dumps(asdict(run.budgets)), json.dumps(run.versions), run.worktree_path, run.local_branch,
        run.author_session, json.dumps(run.extra), json.dumps({role: asdict(choice) for role, choice in run.agents.items()}),
        run.created_at, run.updated_at,
    )


def _from_row(row: sqlite3.Row) -> Run:
    return Run(
        id=row["id"], repo=row["repo"], pr_number=row["pr_number"], pr_url=row["pr_url"], pr_author=row["pr_author"],
        head_ref=row["head_ref"], base_ref=row["base_ref"], head_sha=row["head_sha"], base_sha=row["base_sha"],
        merge_base_sha=row["merge_base_sha"], state=RunState(row["state"]),
        budgets=Budgets(**json.loads(row["budgets_json"])), versions=json.loads(row["versions_json"]),
        worktree_path=row["worktree_path"], local_branch=row["local_branch"], author_session=row["author_session"],
        pass_no=row["pass_no"],
        pause_reason=PauseReason(row["pause_reason"]) if row["pause_reason"] else None,
        resume_state=RunState(row["resume_state"]) if row["resume_state"] else None,
        outcome=Outcome(row["outcome"]) if row["outcome"] else None,
        created_at=row["created_at"], updated_at=row["updated_at"], extra=json.loads(row["extra_json"]),
        agents={role: AgentChoice(**choice) for role, choice in json.loads(row["agents_json"]).items()},
    )
