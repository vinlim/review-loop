"""Find the desktop session that authored a branch: session files record gitBranch on each line."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path


def find_author_session(projects_dir: Path, head_branch: str, local_path: str = "") -> str:
    """The newest session that worked on the branch. Transcripts add up to gigabytes, so the search stops at the first match."""
    checkout = local_path.rstrip("/")
    roots = [checkout, *_outside_worktrees(checkout)] if checkout else []
    for path in sorted(_transcripts(Path(projects_dir), roots), key=_modified_at, reverse=True):
        if _mentions_branch(path, head_branch, roots):
            return path.stem
    return ""


def _outside_worktrees(checkout: str) -> list[str]:
    """The worktrees git records for the checkout, except the loop's own: thousands of transcripts, none on a PR's branch.
    A worktree inside the checkout is covered by the checkout's path. One that git has forgotten is not found."""
    worktrees = []
    for link in Path(checkout, ".git", "worktrees").glob("*/gitdir"):
        try:
            head, git_file = link.with_name("HEAD").read_bytes(), os.fsdecode(link.read_bytes()).strip()
        except OSError:
            continue
        worktree = os.path.dirname(os.path.normpath(link.parent / git_file))
        if not head.startswith(b"ref: refs/heads/review-loop/") and not worktree.startswith(f"{checkout}/"):
            worktrees.append(worktree)
    return worktrees


def _transcripts(projects_dir: Path, roots: list[str]) -> list[Path]:
    """Claude Code keeps a session in the project directory it was started in, or last moved to with /cd. A session that
    wrote the branch here but is kept under another project is therefore missed, and an older one here may be returned.
    A worktree inside a root starts with the root's name; so can an unrelated checkout, which the cwd check rules out."""
    if not roots:
        return list(projects_dir.glob("*/*.jsonl"))
    names = [_project_name(root) for root in roots]
    if own_name := os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME"):  # Claude Code can be told to use this name instead
        names.append(own_name)
    # A case-insensitive volume keeps a directory's first spelling after the folder is renamed, so case is ignored.
    starts = tuple(f"{name}-".lower() for name in names)
    return [path for directory in projects_dir.glob("*") if f"{directory.name}-".lower().startswith(starts) for path in directory.glob("*.jsonl")]


def _project_name(path: str) -> str:
    """Claude Code's rule: every UTF-16 unit that is not a letter or digit becomes a dash. A name over 200 long is cut there and gets a hash."""
    return re.sub(r"[^A-Za-z0-9]", lambda character: "--" if character[0] > "\uffff" else "-", path)[:200]


def _modified_at(path: Path) -> float:
    """A transcript deleted since it was listed sorts last; opening it then fails and it is skipped."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _mentions_branch(path: Path, head_branch: str, roots: list[str]) -> bool:
    """Parsing is most of the cost, so only lines that hold the branch name are parsed. Writers differ on whether
    they escape non-ASCII letters, so both spellings count. With roots, the line must also have worked inside one of them."""
    spellings = {json.dumps(head_branch), json.dumps(head_branch, ensure_ascii=False)}
    inside = tuple(f"{root}/" for root in roots)
    try:
        with path.open() as handle:
            for line in handle:
                if not any(spelling in line for spelling in spellings):
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if record.get("gitBranch") != head_branch:
                    continue
                if not roots or f"{record.get('cwd', '')}/".startswith(inside):
                    return True
    except OSError:
        return False
    return False
