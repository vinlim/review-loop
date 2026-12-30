"""The transcripts Claude Code keeps of the sessions that ran in one directory: a folder named after that directory, with
<session id>.jsonl for each session and a folder <session id> beside it when the session had subagents."""

from __future__ import annotations

import os
import shutil
from collections.abc import Collection
from pathlib import Path

from review_loop.adapters.claude_sessions import project_name
from review_loop.types.protocols import Transcripts


class ClaudeTranscripts:
    """Files are matched by session id. `claude purge <worktree>` would be shorter, but it also takes sessions the loop never
    started and, while the worktree exists, the main checkout's own entry in ~/.claude.json."""

    def __init__(self, projects_dir: Path):
        self.projects_dir = Path(projects_dir)

    def measure(self, cwd: str, session_ids: Collection[str]) -> Transcripts:
        return _total(self._entries(cwd, session_ids))

    def remove(self, cwd: str, session_ids: Collection[str]) -> Transcripts:
        entries = self._entries(cwd, session_ids)
        total = _total(entries)
        for entry in entries:
            shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
        folder = self._folder(cwd)
        if entries and not any(folder.iterdir()):
            folder.rmdir()
        return total

    def _folder(self, cwd: str) -> Path:
        return self.projects_dir / project_name(os.path.realpath(cwd))

    def _entries(self, cwd: str, session_ids: Collection[str]) -> list[Path]:
        """Picked from what the folder lists, so an id can never name a path outside it."""
        folder = self._folder(cwd)
        if not folder.is_dir():
            return []
        return [entry for entry in folder.iterdir() if entry.name.removesuffix(".jsonl") in session_ids]


def _total(entries: list[Path]) -> Transcripts:
    files = [file for entry in entries for file in ([entry] if entry.is_file() else entry.rglob("*")) if file.is_file()]
    return Transcripts(count=sum(entry.suffix == ".jsonl" for entry in entries), bytes=sum(file.stat().st_size for file in files))
