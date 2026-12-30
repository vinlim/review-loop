from review_loop.types.protocols import Transcripts


class FakeTranscripts:
    """The sessions that ran in each directory; every transcript is ten bytes."""

    def __init__(self, sessions: dict[str, set[str]] | None = None):
        self.sessions = sessions or {}
        self.failure: OSError | None = None

    def measure(self, cwd, session_ids) -> Transcripts:
        found = self.sessions.get(cwd, set()) & set(session_ids)
        return Transcripts(count=len(found), bytes=10 * len(found))

    def remove(self, cwd, session_ids) -> Transcripts:
        if self.failure:
            raise self.failure
        total = self.measure(cwd, session_ids)
        self.sessions[cwd] = self.sessions.get(cwd, set()) - set(session_ids)
        return total
