from review_loop.repositories import phases as phases_repo
from review_loop.repositories import runs as runs_repo
from review_loop.repositories.db import connect, migrate
from review_loop.types.run import Budgets, Run, RunState


def test_the_sessions_of_a_pull_request_are_those_recorded_by_any_of_its_runs():
    conn = connect(":memory:")
    migrate(conn)

    def attempt(run_id, pr_number, session_id):
        if runs_repo.get_run(conn, run_id) is None:
            runs_repo.create_run(conn, Run(id=run_id, repo="webapp", pr_number=pr_number, pr_url="u", pr_author="vinlim", head_ref="claude/x",
                                           base_ref="main", head_sha="h" * 40, base_sha="b" * 40, merge_base_sha="m" * 40,
                                           state=RunState.COMPLETE, budgets=Budgets(7, 2, 1), versions={}, created_at="t", updated_at="t"))
        attempt_id = phases_repo.record_attempt(conn, run_id, "fix", 1, 1, "t")
        phases_repo.finish_attempt(conn, attempt_id, "ok" if session_id else "failed", "t", session_id)

    attempt("first", 1004, "sess-a")
    attempt("second", 1004, "sess-b")
    attempt("second", 1004, "")  # killed before it reported a session
    attempt("other", 1005, "sess-c")

    assert phases_repo.session_ids(conn, "webapp", 1004) == {"sess-a", "sess-b"}
    assert phases_repo.session_ids(conn, "api", 1004) == set()
