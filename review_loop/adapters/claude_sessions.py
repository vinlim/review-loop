"""Find the desktop session that authored a branch: session files record gitBranch on each line."""

from __future__ import annotations

import json
import re
from pathlib import Path


def find_author_session(projects_dir: Path, head_branch: str, local_path: str = "") -> str:
    """The newest session that worked on the branch. Transcripts add up to gigabytes, so the search stops at the first match."""
    checkout = local_path.rstrip("/")
    for path in sorted(_transcripts(Path(projects_dir), checkout), key=_modified_at, reverse=True):
        if _mentions_branch(path, head_branch, checkout):
            return path.stem
    return ""


def _transcripts(projects_dir: Path, checkout: str) -> list[Path]:
    """Claude Code names a project directory after its path, with every non-alphanumeric character turned into a dash.
    A worktree inside the checkout starts with the checkout's name; so can another checkout, which the cwd check rules out."""
    if not checkout:
        return list(projects_dir.glob("*/*.jsonl"))
    name = re.sub(r"[^A-Za-z0-9]", "-", checkout)
    return [*projects_dir.glob(f"{name}/*.jsonl"), *projects_dir.glob(f"{name}-*/*.jsonl")]


def _modified_at(path: Path) -> float:
    """A transcript deleted since it was listed sorts last; opening it then fails and it is skipped."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _mentions_branch(path: Path, head_branch: str, checkout: str) -> bool:
    """Parsing is most of the cost, so only lines that hold the branch name, spelled as JSON spells it, are parsed.
    With a checkout, the line must also have worked inside it or one of its worktrees."""
    quoted_branch = json.dumps(head_branch, ensure_ascii=False)
    try:
        with path.open() as handle:
            for line in handle:
                if quoted_branch not in line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if record.get("gitBranch") != head_branch:
                    continue
                if not checkout or f"{record.get('cwd', '')}/".startswith(f"{checkout}/"):
                    return True
    except OSError:
        return False
    return False
