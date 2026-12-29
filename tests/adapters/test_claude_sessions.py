import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from review_loop.adapters.claude_sessions import find_author_session
from review_loop.services.workspace import local_branch


def session_file(projects, project, session_id, branch_lines, mtime, cwd="/Users/x/webapp"):
    directory = projects / project
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session_id}.jsonl"
    lines = [json.dumps({"type": "queue-operation", "sessionId": session_id})]
    lines += [json.dumps({"type": "user", "sessionId": session_id, "gitBranch": branch, "cwd": cwd}, ensure_ascii=False) for branch in branch_lines]
    path.write_text("\n".join(lines) + "\n")
    os.utime(path, (mtime, mtime))
    return path


def checkout_with_worktrees(checkout, *worktrees):
    """A real repository, so the test follows how git records its worktrees. Each worktree is a (path, branch) pair."""
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=checkout, check=True)
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base"], cwd=checkout, check=True)
    for path, branch in worktrees:
        subprocess.run(["git", "worktree", "add", "-q", "-b", branch, str(path)], cwd=checkout, check=True)
    return str(checkout)


def project_name(path):
    return "".join(character if character.isascii() and character.isalnum() else "-" for character in str(path))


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


def test_a_matching_session_filed_under_another_project_is_not_searched_for(tmp_path):
    session_file(tmp_path, "-Users-x-api", "s1", ["claude/feature"], time.time(), cwd="/Users/x/webapp")

    assert find_author_session(tmp_path, "claude/feature", local_path="/Users/x/webapp") == ""


@pytest.mark.parametrize("worktree", ["webapp-feature", "trees/feature"])
def test_a_session_in_a_worktree_outside_the_checkout_is_a_candidate(tmp_path, worktree):
    projects = tmp_path / "projects"
    checkout = checkout_with_worktrees(tmp_path / "webapp", (tmp_path / worktree, "claude/feature"))
    session_file(projects, project_name(tmp_path / worktree), "s1", ["claude/feature"], time.time(), cwd=str(tmp_path / worktree / "src"))

    assert find_author_session(projects, "claude/feature", local_path=checkout) == "s1"


def test_a_worktree_git_records_by_relative_path_is_a_candidate(tmp_path):
    projects, record = tmp_path / "projects", tmp_path / "webapp" / ".git" / "worktrees" / "feature"
    record.mkdir(parents=True)
    (record / "HEAD").write_text("ref: refs/heads/claude/feature\n")
    (record / "gitdir").write_text("../../../../webapp-feature/.git\n")
    session_file(projects, project_name(tmp_path / "webapp-feature"), "s1", ["claude/feature"], time.time(), cwd=str(tmp_path / "webapp-feature"))

    assert find_author_session(projects, "claude/feature", local_path=str(tmp_path / "webapp")) == "s1"


def test_a_worktree_removed_during_the_search_is_skipped(tmp_path):
    projects, record = tmp_path / "projects", tmp_path / "webapp" / ".git" / "worktrees" / "gone"
    record.mkdir(parents=True)
    (record / "gitdir").write_text(f"{tmp_path}/gone/.git\n")
    session_file(projects, project_name(tmp_path / "webapp"), "s1", ["claude/feature"], time.time(), cwd=str(tmp_path / "webapp"))

    assert find_author_session(projects, "claude/feature", local_path=str(tmp_path / "webapp")) == "s1"


def test_a_worktree_path_that_is_not_valid_text_does_not_stop_the_search(tmp_path):
    projects, record = tmp_path / "projects", tmp_path / "webapp" / ".git" / "worktrees" / "odd"
    record.mkdir(parents=True)
    (record / "HEAD").write_bytes(b"ref: refs/heads/caf\xe9\n")
    (record / "gitdir").write_bytes(b"/Users/x/caf\xe9/.git\n")
    session_file(projects, project_name(tmp_path / "webapp"), "s1", ["claude/feature"], time.time(), cwd=str(tmp_path / "webapp"))

    assert find_author_session(projects, "claude/feature", local_path=str(tmp_path / "webapp")) == "s1"


def test_the_loops_own_worktrees_are_never_searched(tmp_path, monkeypatch):
    projects, loop_worktree = tmp_path / "projects", tmp_path / "loop" / "webapp-7"
    checkout = checkout_with_worktrees(tmp_path / "webapp", (loop_worktree, local_branch(7)))
    session_file(projects, project_name(loop_worktree), "loop-agent", [local_branch(7)], time.time(), cwd=str(loop_worktree))
    opened = record_opens(monkeypatch)

    assert find_author_session(projects, "claude/feature", local_path=checkout) == ""
    assert "loop-agent" not in opened


def test_the_checkouts_project_directory_is_its_path_with_symbols_turned_into_dashes(tmp_path):
    checkout = "/Users/x/.local/share/web app"
    session_file(tmp_path, "-Users-x--local-share-web-app", "s1", ["claude/feature"], time.time(), cwd=checkout)

    assert find_author_session(tmp_path, "claude/feature", local_path=checkout) == "s1"


def test_a_character_outside_the_basic_plane_becomes_two_dashes(tmp_path):
    checkout = "/Users/x/\U0001f680/webapp"
    session_file(tmp_path, "-Users-x----webapp", "s1", ["claude/feature"], time.time(), cwd=checkout)

    assert find_author_session(tmp_path, "claude/feature", local_path=checkout) == "s1"


@pytest.mark.parametrize("length", [201, 300])
def test_a_directory_name_over_200_characters_is_cut_and_ends_in_a_hash(tmp_path, length):
    checkout = "/Users/x/".ljust(length, "a")
    session_file(tmp_path, f"{project_name(checkout)[:200]}-1k2j3h", "s1", ["claude/feature"], time.time(), cwd=checkout)

    assert find_author_session(tmp_path, "claude/feature", local_path=checkout) == "s1"


def test_a_project_directory_that_differs_only_by_letter_case_is_searched(tmp_path):
    """A case-insensitive volume keeps a directory's first spelling after the folder it was named after is renamed."""
    worktree = "/Users/x/Projects/webapp/.claude/worktrees/w1"
    session_file(tmp_path, "-Users-x-projects-webapp--claude-worktrees-w1", "s1", ["claude/feature"], time.time(), cwd=worktree)

    assert find_author_session(tmp_path, "claude/feature", local_path="/Users/x/Projects/webapp") == "s1"


def test_the_directory_named_by_claude_codes_own_setting_is_searched(tmp_path, monkeypatch):
    session_file(tmp_path, "work", "s1", ["claude/feature"], time.time())

    assert find_author_session(tmp_path, "claude/feature", local_path="/Users/x/webapp") == ""
    monkeypatch.setenv("CLAUDE_CODE_PROJECT_DIR_NAME", "work")
    assert find_author_session(tmp_path, "claude/feature", local_path="/Users/x/webapp") == "s1"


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

    assert find_author_session(tmp_path, "claude/feature", local_path="/Users/x/webapp") == "newest-match"
    assert opened == ["other-branch", "newest-match"]


def test_a_transcript_deleted_during_the_search_is_skipped(tmp_path):
    match = session_file(tmp_path, "-Users-x-webapp", "s1", ["claude/feature"], time.time())
    match.with_name("deleted.jsonl").symlink_to(tmp_path / "gone")  # listed, but has no modification time and cannot be opened

    assert find_author_session(tmp_path, "claude/feature") == "s1"
    assert find_author_session(tmp_path, "claude/other") == ""


def test_only_lines_that_hold_the_branch_name_are_parsed(tmp_path, monkeypatch):
    session_file(tmp_path, "-Users-x-webapp", "s1", ["main", "claude/feature-2", "claude/feature"], time.time())
    parsed, real_loads = [], json.loads
    monkeypatch.setattr(json, "loads", lambda line: parsed.append(line) or real_loads(line))

    assert find_author_session(tmp_path, "claude/feature") == "s1"
    assert [real_loads(line)["gitBranch"] for line in parsed] == ["claude/feature"]


def test_a_branch_name_that_json_escapes_is_still_found(tmp_path):
    session_file(tmp_path, "-Users-x-webapp", "s1", ['fix/"quoted"-naïve'], time.time())

    assert find_author_session(tmp_path, 'fix/"quoted"-naïve') == "s1"


def test_a_branch_name_stored_with_unicode_escapes_is_still_found(tmp_path):
    path = session_file(tmp_path, "-Users-x-webapp", "s1", [], time.time())
    path.write_text(json.dumps({"type": "user", "gitBranch": "fix/naïve", "cwd": "/Users/x/webapp"}, ensure_ascii=True) + "\n")

    assert find_author_session(tmp_path, "fix/naïve") == "s1"


def test_a_half_written_line_that_holds_the_branch_name_is_skipped(tmp_path):
    path = session_file(tmp_path, "-Users-x-webapp", "s1", ["claude/feature"], time.time())
    path.write_text('{"type": "user", "gitBranch": "claude/feature", "cw\n' + path.read_text())

    assert find_author_session(tmp_path, "claude/feature") == "s1"


def test_a_line_that_holds_the_branch_name_in_another_field_is_not_a_match(tmp_path):
    path = session_file(tmp_path, "-Users-x-webapp", "s1", [], time.time())
    path.write_text(json.dumps({"type": "user", "gitBranch": "main", "cwd": "/x", "toolUseResult": {"headRefName": "claude/feature"}}) + "\n")

    assert find_author_session(tmp_path, "claude/feature") == ""
