"""Hand-written API objects in the documented shapes, for cases real history doesn't have.

The fields and their types follow GitHub's REST reference for "Get a workflow run" and "List
jobs for a workflow run attempt". Only the fields ci-timeline reads are filled in. Times are
given as seconds after T0 and written the way the API writes them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from ci_timeline.model import Job, Run, parse_jobs

T0 = datetime(2026, 11, 29, 9, 0, 0, tzinfo=UTC)


def at(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    return (T0 + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_body(
    *,
    run_id: int = 1,
    attempt: int = 1,
    status: str = "completed",
    conclusion: str | None = "success",
    started: float = 0,
) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": "ci",
        "path": ".github/workflows/ci.yml",
        "run_number": 7,
        "run_attempt": attempt,
        "event": "push",
        "status": status,
        "conclusion": conclusion,
        "head_sha": "0" * 40,
        "head_branch": "main",
        "display_title": "a hand-written run",
        "html_url": f"https://github.com/octo/demo/actions/runs/{run_id}",
        "created_at": at(0),
        "run_started_at": at(started),
        "referenced_workflows": [],
    }


_ids = iter(range(1000, 10**6))


def job_body(
    name: str,
    started: float | None,
    completed: float | None,
    *,
    created: float | None = None,
    status: str | None = None,
    conclusion: str | None = "success",
    attempt: int = 1,
    steps: list[tuple[str, float | None, float | None]] | None = None,
) -> dict[str, Any]:
    if status is None:
        status = "completed" if completed is not None else "in_progress"
    if status != "completed":
        conclusion = None
    if created is None:
        created = started if started is not None else 0
    if steps is None and started is not None and completed is not None:
        steps = [("Set up job", started, started), ("Run it", started, completed)]
    return {
        "id": next(_ids),
        "run_id": 1,
        "run_attempt": attempt,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "created_at": at(created),
        "started_at": at(started),
        "completed_at": at(completed),
        "labels": ["ubuntu-latest"],
        "html_url": None,
        "steps": [
            {
                "name": step_name,
                "number": number,
                "status": "completed" if step_end is not None else "in_progress",
                "conclusion": "success" if step_end is not None else None,
                "started_at": at(step_start),
                "completed_at": at(step_end),
            }
            for number, (step_name, step_start, step_end) in enumerate(steps or [], start=1)
        ],
    }


def make_run(**kwargs: Any) -> Run:
    return Run.from_api(run_body(**kwargs), "octo", "demo")


def make_jobs(*bodies: dict[str, Any]) -> list[Job]:
    return parse_jobs({"total_count": len(bodies), "jobs": list(bodies)})
