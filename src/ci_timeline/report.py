"""The analysis as text for a terminal, and as JSON for anything else."""

from __future__ import annotations

from typing import Any

from ci_timeline import __version__
from ci_timeline.graph import Analysis, Saving
from ci_timeline.render import count, format_duration, percent

NAME_MAX = 44


def _clip(name: str, width: int = NAME_MAX) -> str:
    return name if len(name) <= width else name[: width - 1] + "…"


def _then(saving: Saving, *, full: bool) -> str:
    if saving.then:
        return f"then {saving.then} decides the run"
    return "all of it" if full else "no other job takes over"


def headline(analysis: Analysis) -> str:
    """One sentence on what is worth making faster."""
    best = analysis.best
    if analysis.path_wait > analysis.path_run:
        return (
            f"Most of this run was waiting to start: {format_duration(analysis.path_wait)} of "
            f"{format_duration(analysis.wall)} on the critical path. Faster jobs won't fix that; "
            "look at runner availability."
        )
    if best is None or best.saves <= 0:
        if analysis.path and analysis.path[-1].tied_with:
            return (
                "No single job is worth speeding up on its own: "
                f"{analysis.path[-1].name} is tied with {', '.join(analysis.path[-1].tied_with)}."
            )
        return "No single job is worth speeding up on its own."
    return (
        f"Worth speeding up: {best.label}, which would end the run up to "
        f"{format_duration(best.saves)} sooner. Anything off the critical path saves nothing."
    )


def text_report(analysis: Analysis, svg_path: str | None = None) -> str:
    run = analysis.run
    jobs = [n for n in analysis.nodes if not n.carried]
    lines = [
        f"{run.slug} · {run.name} #{run.run_number} · attempt {run.run_attempt} · {run.outcome}"
    ]
    if run.html_url:
        lines.append(run.html_url)
    lines.append("")
    so_far = " so far (still running)" if analysis.in_progress else ""
    lines.append(
        f"Total: {format_duration(analysis.wall)}{so_far} across {count(len(jobs), 'job')}"
    )
    if not analysis.path:
        lines.append("No job has finished yet.")
        return "\n".join(lines) + "\n"

    lines.append("")
    lines.append(
        f"Critical path ({format_duration(analysis.path_run)} running of the "
        f"{format_duration(analysis.wall)}, plus {format_duration(analysis.path_wait)} waiting):"
    )
    width = min(max(len(step.name) for step in analysis.path), NAME_MAX)
    for step in analysis.path:
        node = analysis.node(step.job_id)
        notes = []
        if step.wait >= 1:
            notes.append(f"after {format_duration(step.wait)} waiting")
        if node.state not in ("success", "running"):
            notes.append(node.state)
        if step.tied_with:
            notes.append(f"tied with {', '.join(step.tied_with)}")
        tail = f"   {'; '.join(notes)}" if notes else ""
        lines.append(
            f"  {_clip(step.name, width):<{width}}  {format_duration(step.run):>10}  "
            f"{percent(step.run, analysis.wall):>4} of total{tail}"
        )

    lines.append("")
    lines.append(headline(analysis))

    if analysis.savings:
        lines.append("")
        lines.append("If it took no time, the run would end sooner by at most:")
        ranked = sorted(analysis.savings, key=lambda s: (-s.saves, s.label))
        width = min(max(len(s.label) for s in ranked), NAME_MAX)
        for saving in ranked:
            full = saving.saves >= saving.run - 1e-9
            lines.append(
                f"  {_clip(saving.label, width):<{width}}  {format_duration(saving.saves):>10}  "
                f"{_then(saving, full=full)}".rstrip()
            )

    if analysis.steps:
        lines.append("")
        lines.append("Biggest steps on the critical path:")
        top = analysis.steps[:5]
        width = min(max(len(s.step) for s in top), NAME_MAX)
        for sink in top:
            lines.append(
                f"  {_clip(sink.step, width):<{width}}  {format_duration(sink.duration):>10}  "
                f"in {sink.job}, saves up to {format_duration(sink.saves)}"
            )

    off = [n for n in jobs if not analysis.on_path(n.id) and n.run_time > 0]
    off.sort(key=lambda n: (-n.run_time, n.name))
    if off:
        lines.append("")
        lines.append("Biggest jobs off the critical path:")
        top_off = off[:5]
        width = min(max(len(n.name) for n in top_off), NAME_MAX)
        for node in top_off:
            slack = analysis.slack.get(node.id, 0.0)
            lines.append(
                f"  {_clip(node.name, width):<{width}}  {format_duration(node.run_time):>10}  "
                f"{format_duration(slack)} of slack, not blocking"
            )

    notes = list(analysis.warnings)
    if analysis.dag == "inferred":
        notes.insert(0, "the workflow file couldn't be read, so dependencies were inferred")
    if notes:
        lines.append("")
        lines.extend(f"Note: {note}" for note in notes)
    if svg_path:
        lines.append("")
        lines.append(f"Written to {svg_path}")
    return "\n".join(lines) + "\n"


def _round(value: float) -> float:
    return round(value, 3)


def json_report(analysis: Analysis) -> dict[str, Any]:
    run = analysis.run
    return {
        "tool": f"ci-timeline {__version__}",
        "run": {
            "repository": run.slug,
            "id": run.id,
            "workflow": run.name,
            "path": run.path,
            "number": run.run_number,
            "attempt": run.run_attempt,
            "outcome": run.outcome,
            "head_sha": run.head_sha,
            "url": run.html_url,
            "started_at": analysis.origin.isoformat().replace("+00:00", "Z"),
        },
        "wall_seconds": _round(analysis.wall),
        "in_progress": analysis.in_progress,
        "dependencies": analysis.dag,
        "critical_path": {
            "running_seconds": _round(analysis.path_run),
            "waiting_seconds": _round(analysis.path_wait),
            "share_of_wall": round(analysis.share, 4),
            "jobs": [
                {
                    "name": step.name,
                    "id": step.job_id,
                    "waiting_seconds": _round(step.wait),
                    "running_seconds": _round(step.run),
                    "tied_with": list(step.tied_with),
                }
                for step in analysis.path
            ],
        },
        "savings": [
            {
                "label": s.label,
                "job_ids": list(s.job_ids),
                "running_seconds": _round(s.run),
                "saves_seconds": _round(s.saves),
                "then": s.then,
            }
            for s in sorted(analysis.savings, key=lambda s: (-s.saves, s.label))
        ],
        "jobs": [
            {
                "name": n.name,
                "id": n.id,
                "workflow_job": n.spec,
                "state": n.state,
                "start_seconds": None if n.start is None else _round(n.start),
                "end_seconds": None if n.end is None else _round(n.end),
                "running_seconds": _round(n.run_time),
                "slack_seconds": (_round(analysis.slack[n.id]) if n.id in analysis.slack else None),
                "on_critical_path": analysis.on_path(n.id),
                "needs": list(n.preds),
            }
            for n in analysis.nodes
        ],
        "warnings": list(analysis.warnings),
    }
