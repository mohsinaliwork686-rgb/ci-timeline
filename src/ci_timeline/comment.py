"""The report as a pull request comment: one comment per pull request, edited on each run.

The comment carries a hidden marker. Posting looks for an earlier comment with the marker and
edits it, so a busy pull request gets one comment that stays current, not one per push.
The API can't attach an image to a comment, so the comment is text.
"""

from __future__ import annotations

from typing import Any, Literal

from ci_timeline import __version__
from ci_timeline.fetch import GitHub
from ci_timeline.graph import Analysis
from ci_timeline.render import count, format_duration, percent
from ci_timeline.report import headline

MARKER = "<!-- ci-timeline -->"


def _cell(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def markdown(analysis: Analysis) -> str:
    run = analysis.run
    lines = [MARKER, f"### ci-timeline: {_cell(run.name)} #{run.run_number}", ""]
    jobs = len([n for n in analysis.nodes if not n.carried])
    if not analysis.path:
        lines.append(f"{count(jobs, 'job')}, none finished yet.")
    else:
        so_far = " so far" if analysis.in_progress else ""
        share = percent(analysis.path_run, analysis.wall)
        lines.append(
            f"**{format_duration(analysis.wall)}**{so_far} across {count(jobs, 'job')}. "
            f"The critical path is **{format_duration(analysis.path_run)}** of running "
            f"({share}) and {format_duration(analysis.path_wait)} of waiting."
        )
        lines.append("")
        saves = {s.job_ids[0]: s for s in analysis.savings if len(s.job_ids) == 1}
        lines.append("| Critical path | Waited | Ran | Share | Faster would save at most |")
        lines.append("|---|--:|--:|--:|---|")
        for step in analysis.path:
            saving = saves.get(step.job_id)
            if saving is None:
                cell = "-"
            elif saving.then:
                cell = f"{format_duration(saving.saves)}, then {_cell(saving.then)}"
            else:
                cell = format_duration(saving.saves)
            share = percent(step.run, analysis.wall)
            lines.append(
                f"| {_cell(step.name)} | {format_duration(step.wait)} | "
                f"{format_duration(step.run)} | {share} | {cell} |"
            )
        lines.append("")
        lines.append(_cell(headline(analysis)))
        groups = [s for s in analysis.savings if len(s.job_ids) > 1]
        for group in groups:
            then = f", then {_cell(group.then)} decides the run" if group.then else ""
            lines.append(
                f"All jobs of {_cell(group.label.split(' (all')[0])} together: up to "
                f"{format_duration(group.saves)}{then}."
            )
    link = f"[run]({run.html_url}) · " if run.html_url else ""
    lines.append("")
    lines.append(f"<sub>{link}ci-timeline {__version__}</sub>")
    return "\n".join(lines) + "\n"


def upsert_comment(
    github: GitHub, owner: str, repo: str, number: int, body: str
) -> tuple[Literal["created", "updated"], dict[str, Any]]:
    """Edit the latest comment carrying the marker, or create one if there is none."""
    ours = [c for c in github.issue_comments(owner, repo, number) if MARKER in str(c.get("body"))]
    if ours:
        latest = max(ours, key=lambda c: int(c.get("id", 0)))
        return "updated", github.update_comment(owner, repo, int(latest["id"]), body)
    return "created", github.create_comment(owner, repo, number, body)
