import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from review_loop.repositories.db import MIGRATIONS, connect, migrate

EXPECTED_TABLES = {
    "schema_version", "runs", "phase_attempts", "findings", "finding_events",
    "alignment_decisions", "inbox_items", "outbox", "verification_results",
}


def table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("select name from sqlite_master where type = 'table'").fetchall()
    return {row[0] for row in rows}


def test_migrations_create_the_schema_on_an_empty_database_and_are_idempotent():
    conn = connect(":memory:")

    migrate(conn)
    migrate(conn)

    assert EXPECTED_TABLES <= table_names(conn)
    version = conn.execute("select max(version) from schema_version").fetchone()[0]
    assert version == len(MIGRATIONS)


def applied_versions(conn: sqlite3.Connection) -> list[int]:
    return [row[0] for row in conn.execute("select version from schema_version order by version")]


def test_a_migration_another_process_applied_after_the_version_check_is_not_applied_again(tmp_path):
    path = str(tmp_path / "state.db")

    class OvertakenConnection(sqlite3.Connection):
        overtaken = False

        def execute(self, sql, *args):
            if sql.startswith("begin") and not self.overtaken:
                self.overtaken = True
                migrate(connect(path))
            return super().execute(sql, *args)

    conn = sqlite3.connect(path, isolation_level=None, factory=OvertakenConnection)

    migrate(conn)

    assert conn.overtaken and not conn.in_transaction
    assert applied_versions(conn) == list(range(1, len(MIGRATIONS) + 1))


def test_many_connections_can_open_one_new_database_at_once(tmp_path):
    openers = 8

    def open_database(path: str, barrier: Barrier) -> list[int]:
        conn = connect(path)
        try:
            barrier.wait(timeout=30)
            migrate(conn)
            return applied_versions(conn)
        finally:
            conn.close()

    with ThreadPoolExecutor(openers) as pool:
        for attempt in range(5):
            barrier = Barrier(openers)
            opened = [pool.submit(open_database, str(tmp_path / f"{attempt}.db"), barrier) for _ in range(openers)]

            assert [each.result() for each in opened] == [list(range(1, len(MIGRATIONS) + 1))] * openers


def test_an_up_to_date_database_opens_while_another_process_is_writing(tmp_path):
    path = str(tmp_path / "state.db")
    writer = connect(path)
    migrate(writer)
    writer.execute("begin immediate")
    reader = connect(path)
    reader.execute("pragma busy_timeout = 0")

    migrate(reader)

    assert applied_versions(reader) == list(range(1, len(MIGRATIONS) + 1))
