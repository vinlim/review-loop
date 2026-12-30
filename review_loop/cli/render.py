"""Plain-text views of runs and findings; no adapter is constructed to render them."""

from __future__ import annotations

from pathlib import Path

from review_loop.services.cleanup import Cleanup, WorktreeFate
from review_loop.types.run import AgentChoice, PauseReason, Run, RunState

PREPARE_TAIL_LINES = 20
WOULD = {"removed": "would remove", "kept": "would keep", "stopped": "would stop"}


def render_status(runs: list[Run], unattended: set[str] = frozenset(), finishing: set[str] = frozenset()) -> str:
    """`unattended` names the runs in a working state that no coordinator process is driving; `finishing` the paused
    runs whose coordinator still holds the lock, since a pause takes effect only once the running phase ends."""
    if not runs:
        return "no runs"
    lines = [f"{'run':<34} {'pr':<6} {'state':<28} {'pass':<8} updated"]
    for run in runs:
        state = _state(run) + (" (no coordinator)" if run.id in unattended else "")
        state += " (coordinator still finishing its phase)" if run.id in finishing else ""
        lines.append(f"{run.id:<34} #{run.pr_number:<5} {state:<28} {'pass ' + str(run.pass_no):<8} {run.updated_at}")
    return "\n".join(lines)


def render_show(run: Run, findings: list, configured: dict[str, AgentChoice] | None = None, unattended: bool = False,
                finishing: bool = False) -> str:
    """`configured` is what the repository's config says now; it is printed only when it differs from what the run recorded."""
    state = _state(run) + (" (no coordinator; resume continues from this phase)" if unattended else "")
    state += " (coordinator still finishing its phase; resume after it exits)" if finishing else ""
    fate = ": ".join(filter(None, _worktree_fate(run)))
    lines = [
        f"run {run.id}: {run.pr_url}",
        f"state: {state}" + (f", outcome {run.outcome.value}" if run.outcome else ""),
        f"branch: {run.head_ref} at {run.head_sha}",
        f"base: {run.base_ref} at {run.base_sha} (merge base {run.merge_base_sha})",
        f"budgets: passes {run.pass_no}/{run.budgets.max_review_passes}, fix attempts {run.budgets.max_fix_attempts} per assessment, "
        f"alignment exchanges {run.budgets.max_alignment_exchanges}",
        "versions: " + (", ".join(f"{name} {version}" for name, version in sorted(run.versions.items())) or "none recorded"),
        f"agents: {_agents(run.agents)}",
        *([f"agents in config now: {_agents(configured)}"] if configured and configured != run.agents else []),
        f"worktree: {run.worktree_path or 'not prepared'}" + (f" ({fate})" if fate else ""),
        *_prepare_failure_lines(run),
        *_coordinator_failure_lines(run),
        *_preflight_failure_lines(run),
        *_checks_failure_lines(run),
        *(f"discarded unverified fix: {path}" for path in run.extra.get("discarded_fix_patches", [])),
        "",
    ]
    if not findings:
        lines.append("no findings yet")
    for finding in findings:
        lines.append(f"{finding.id} [{finding.severity}] {finding.state}: {finding.title} ({finding.file}:{finding.line})")
    return "\n".join(lines)


def worktree_line(run: Run) -> str:
    """Where a finished run's worktree went; "" for a run that had none and for one not cleaned up yet."""
    status, detail = _worktree_fate(run)
    return f"worktree {status}: {run.worktree_path}" + (f" ({detail})" if detail else "") if status else ""


def _worktree_fate(run: Run) -> tuple[str, str]:
    """One that was kept can go later, by a person's hand or with a newer run of the pull request."""
    cleanup = run.extra.get("worktree_cleanup") or {"status": "", "detail": ""}
    if cleanup["status"] == WorktreeFate.KEPT and not Path(run.worktree_path).exists():
        return "gone", f"it was kept when the run ended: {cleanup['detail']}"
    return cleanup["status"], cleanup["detail"]


def sweep_lines(result: Cleanup, dry_run: bool) -> list[str]:
    lines = [f"{_verb('stopped', dry_run)} {result.stopped_run}: its pull request is closed"] if result.stopped_run else []
    if result.worktree != WorktreeFate.NONE:
        lines.append(f"{_verb(result.worktree.value, dry_run)} {result.path}" + (f" ({result.detail})" if result.detail else ""))
    elif result.detail:
        lines.append(f"no worktree at {result.path}, but {result.detail}")
    return lines


def sweep_total(results: list[Cleanup], dry_run: bool) -> str:
    if not results:
        return "nothing to clean up"
    fates = [result.worktree for result in results]
    transcripts = sum(result.transcripts.count for result in results)
    size = f" ({_size(sum(result.transcripts.bytes for result in results))})" if transcripts else ""
    return (f"{_verb('removed', dry_run)} {_count(fates.count(WorktreeFate.REMOVED), 'worktree')} and {_count(transcripts, 'transcript')}{size}; "
            f"{_verb('kept', dry_run)} {_count(fates.count(WorktreeFate.KEPT), 'worktree')}")


def _verb(done: str, dry_run: bool) -> str:
    return WOULD[done] if dry_run else done


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _size(count: int) -> str:
    if count < 1000:
        return f"{count} bytes"
    size = float(count)
    for unit in ("KB", "MB", "GB"):
        size /= 1000
        if size < 1000:
            break
    return f"{size:.1f} {unit}"


def _agents(choices: dict[str, AgentChoice]) -> str:
    if not choices:
        return "not recorded"
    return "; ".join(f"{role} {choice.agent} model {choice.model or 'CLI default'} effort {choice.effort or 'CLI default'}"
                     for role, choice in choices.items())


def _prepare_failure_lines(run: Run) -> list[str]:
    if run.pause_reason != PauseReason.PREPARE_FAILED or not run.extra.get("prepare_failure"):
        return []
    tail = run.extra["prepare_failure"].rstrip().splitlines()[-PREPARE_TAIL_LINES:]
    return [f"prepare log: {run.extra.get('prepare_log', '')}", *("  " + line for line in tail)]


def _coordinator_failure_lines(run: Run) -> list[str]:
    if run.pause_reason != PauseReason.COORDINATOR_FAILED or not run.extra.get("coordinator_failure"):
        return []
    tail = run.extra["coordinator_failure"].rstrip().splitlines()[-PREPARE_TAIL_LINES:]
    return ["coordinator failure (resume retries the phase):", *("  " + line for line in tail)]


def _preflight_failure_lines(run: Run) -> list[str]:
    if run.pause_reason != PauseReason.AGENT_UNAVAILABLE or not run.extra.get("preflight_failure"):
        return []
    return [f"preflight: {run.extra['preflight_failure']}"]


def _checks_failure_lines(run: Run) -> list[str]:
    """The failing lines of the last verification and the author's own report from the fix it checked, which is where an
    author says a failure was already on the base branch."""
    import json

    failure = run.extra.get("checks_failure")
    if run.pause_reason != PauseReason.CHECKS_FAILED or not failure:
        return []
    lines = [f"verification log: {failure['log']}", *("  " + line for line in failure["excerpt"])]
    report = json.loads(run.extra.get(f"fix_pass_{run.pass_no}", "{}") or "{}")
    if report.get("tests_run"):
        lines.append("author's last fix report:")
        lines += [f"  {entry['command']}: {str(entry['result'])[:400]}" for entry in report["tests_run"]]
    return lines


def _state(run: Run) -> str:
    if run.state == RunState.PAUSED and run.pause_reason:
        return f"paused ({run.pause_reason.value})"
    return run.state.value
