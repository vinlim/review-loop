import json
import os
import time
from pathlib import Path

from review_loop.adapters.claude_sessions import find_author_session


def session_file(projects, project, session_id, branch_lines, mtime, cwd="/x"):
    directory = projects / project
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session_id}.jsonl"
    lines = [json.dumps({"type": "queue-operation", "sessionId": session_id})]
    lines += [json.dumps({"type": "user", "sessionId": session_id, "gitBranch": branch, "cwd": cwd}, ensure_ascii=False) for branch in branch_lines]
    path.write_text("\n".join(lines) + "\n")
    os.utime(path, (mtime, mtime))
    return path


def record_opens(monkeypatch):
    """The ids of the transcripts opened from here on, in order."""
    opened, real_open = [], Path.open

    def recording_open(path, *args, **kwargs):
        opened.append(path.stem)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", recording_open)
    return opened


def test_auto_picks_the_newest_session_that_worked_on_the_head_branch_across_project_dirs(tmp_path):
    now = time.time()
    session_file(tmp_path, "-Users-x-webapp", "old-session", ["claude/feature"], now - 3600)
    session_file(tmp_path, "-Users-x-webapp--claude-worktrees-a", "new-session", ["main", "claude/feature"], now - 60)
    session_file(tmp_path, "-Users-x-webapp--claude-worktrees-b", "other-branch", ["claude/other"], now)

    assert find_author_session(tmp_path, "claude/feature") == "new-session"


def test_auto_falls_back_to_empty_when_no_session_mentions_the_branch(tmp_path):
    session_file(tmp_path, "-Users-x-webapp", "s1", ["main"], time.time())

    assert find_author_session(tmp_path, "claude/feature") == ""


def test_a_branch_name_that_is_a_prefix_of_another_does_not_match(tmp_path):
    session_file(tmp_path, "-Users-x-webapp", "s1", ["claude/feature-2"], time.time())

    assert find_author_session(tmp_path, "claude/feature") == ""


def test_only_sessions_that_worked_inside_the_registered_checkout_are_candidates(tmp_path):
    now = time.time()
    session_file(tmp_path, "-Users-x-webapp--claude-worktrees-w1", "ours", ["fix/tests"], now - 60, cwd="/Users/x/webapp/.claude/worktrees/w1")
    session_file(tmp_path, "-Users-x-other", "other-repo", ["fix/tests"], now, cwd="/Users/x/other")

    assert find_author_session(tmp_path, "fix/tests", local_path="/Users/x/webapp") == "ours"


def test_a_checkout_whose_name_starts_with_the_registered_one_is_not_a_candidate(tmp_path):
    now = time.time()
    session_file(tmp_path, "-Users-x-webapp", "ours", ["fix/tests"], now - 60, cwd="/Users/x/webapp")
    session_file(tmp_path, "-Users-x-webapp-two", "webapp-two", ["fix/tests"], now, cwd="/Users/x/webapp-two")

    assert find_author_session(tmp_path, "fix/tests", local_path="/Users/x/webapp") == "ours"


def test_the_checkouts_project_directory_is_its_path_with_symbols_turned_into_dashes(tmp_path):
    checkout = "/Users/x/.local/share/web app"
    session_file(tmp_path, "-Users-x--local-share-web-app", "s1", ["claude/feature"], time.time(), cwd=checkout)

    assert find_author_session(tmp_path, "claude/feature", local_path=checkout) == "s1"


def test_a_transcript_outside_the_checkouts_project_directories_is_never_opened(tmp_path, monkeypatch):
    now = time.time()
    session_file(tmp_path, "-Users-x-webapp--claude-worktrees-w1", "desktop", ["claude/feature"], now - 60, cwd="/Users/x/webapp/.claude/worktrees/w1")
    session_file(tmp_path, "-Users-x--review-loop-worktrees-webapp-7", "loop-agent", ["review-loop/pr-7"], now, cwd="/Users/x/.review-loop/worktrees/webapp-7")
    opened = record_opens(monkeypatch)

    assert find_author_session(tmp_path, "claude/feature", local_path="/Users/x/webapp") == "desktop"
    assert opened == ["desktop"]


def test_the_search_stops_at_the_newest_match(tmp_path, monkeypatch):
    now = time.time()
    session_file(tmp_path, "-Users-x-webapp", "older-match", ["claude/feature"], now - 3600)
    session_file(tmp_path, "-Users-x-webapp--claude-worktrees-a", "newest-match", ["claude/feature"], now - 60)
    session_file(tmp_path, "-Users-x-webapp--claude-worktrees-b", "other-branch", ["claude/other"], now)
    opened = record_opens(monkeypatch)

    assert find_author_session(tmp_path, "claude/feature") == "newest-match"
    assert opened == ["other-branch", "newest-match"]


def test_a_transcript_deleted_during_the_search_is_skipped(tmp_path):
    match = session_file(tmp_path, "-Users-x-webapp", "s1", ["claude/feature"], time.time())
    match.with_name("deleted.jsonl").symlink_to(tmp_path / "gone")  # listed by the glob, missing when read

    assert find_author_session(tmp_path, "claude/feature") == "s1"


def test_only_lines_that_hold_the_branch_name_are_parsed(tmp_path, monkeypatch):
    session_file(tmp_path, "-Users-x-webapp", "s1", ["main", "claude/feature-2", "claude/feature"], time.time())
    parsed, real_loads = [], json.loads
    monkeypatch.setattr(json, "loads", lambda line: parsed.append(line) or real_loads(line))

    assert find_author_session(tmp_path, "claude/feature") == "s1"
    assert [real_loads(line)["gitBranch"] for line in parsed] == ["claude/feature"]


def test_a_branch_name_that_json_escapes_is_still_found(tmp_path):
    session_file(tmp_path, "-Users-x-webapp", "s1", ['fix/"quoted"-naïve'], time.time())

    assert find_author_session(tmp_path, 'fix/"quoted"-naïve') == "s1"


def test_a_line_that_holds_the_branch_name_in_another_field_is_not_a_match(tmp_path):
    path = session_file(tmp_path, "-Users-x-webapp", "s1", [], time.time())
    path.write_text(json.dumps({"type": "user", "gitBranch": "main", "cwd": "/x", "toolUseResult": {"headRefName": "claude/feature"}}) + "\n")

    assert find_author_session(tmp_path, "claude/feature") == ""
