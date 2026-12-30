"""Only the sessions named are removed, and only from the folder Claude Code keeps for that one directory."""

import pytest

from review_loop.adapters.claude_transcripts import ClaudeTranscripts
from review_loop.types.protocols import Transcripts

WORKTREE = "/Users/dev/.review-loop/worktrees/webapp-1004"
FOLDER = "-Users-dev--review-loop-worktrees-webapp-1004"


@pytest.fixture
def projects(tmp_path):
    folder = tmp_path / FOLDER
    (folder / "sess-fix" / "subagents").mkdir(parents=True)
    (folder / "sess-fix" / "subagents" / "agent-1.jsonl").write_text("12345")
    (folder / "sess-assess.jsonl").write_text("1234567890")
    (folder / "sess-fix.jsonl").write_text("12345")
    (folder / "opened-by-hand.jsonl").write_text("mine")
    return tmp_path


def test_the_named_sessions_go_with_what_their_subagents_wrote(projects):
    removed = ClaudeTranscripts(projects).remove(WORKTREE, {"sess-assess", "sess-fix"})

    assert removed == Transcripts(count=2, bytes=20)
    assert sorted(entry.name for entry in (projects / FOLDER).iterdir()) == ["opened-by-hand.jsonl"]


def test_a_named_session_in_another_directorys_folder_stays(projects):
    elsewhere = projects / "-Users-dev-webapp"
    elsewhere.mkdir()
    (elsewhere / "sess-fix.jsonl").write_text("the developer's own checkout")

    ClaudeTranscripts(projects).remove(WORKTREE, {"sess-assess", "sess-fix"})

    assert (elsewhere / "sess-fix.jsonl").exists()


def test_measuring_reports_the_same_total_and_removes_nothing(projects):
    before = sorted(projects.rglob("*"))

    assert ClaudeTranscripts(projects).measure(WORKTREE, {"sess-assess", "sess-fix"}) == Transcripts(count=2, bytes=20)

    assert sorted(projects.rglob("*")) == before


def test_the_folder_goes_with_its_last_session(projects):
    ClaudeTranscripts(projects).remove(WORKTREE, {"sess-assess", "sess-fix", "opened-by-hand"})

    assert not (projects / FOLDER).exists()


def test_a_directory_no_claude_session_ran_in_has_nothing_to_remove(tmp_path):
    assert ClaudeTranscripts(tmp_path / "no-such-folder").remove(WORKTREE, {"sess-fix"}) == Transcripts(count=0, bytes=0)


def test_a_worktree_root_reached_through_a_symlink_is_looked_up_where_claude_saw_it(tmp_path):
    """Claude Code names the folder after the working directory the system reports, with symlinks resolved."""
    real = tmp_path.resolve() / "disk"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    folder = tmp_path / "projects" / "".join(c if c.isalnum() else "-" for c in str(real / "webapp-1004"))
    folder.mkdir(parents=True)
    (folder / "sess-fix.jsonl").write_text("x")

    assert ClaudeTranscripts(tmp_path / "projects").remove(str(tmp_path / "link" / "webapp-1004"), {"sess-fix"}).count == 1


def test_a_path_with_an_emoji_is_looked_up_under_the_name_claude_gives_it(tmp_path):
    folder = tmp_path / "-Users-dev----worktrees-webapp-1004"
    folder.mkdir()
    (folder / "sess-fix.jsonl").write_text("x")

    assert ClaudeTranscripts(tmp_path).measure("/Users/dev/🚀/worktrees/webapp-1004", {"sess-fix"}).count == 1
