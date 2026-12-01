from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from ci_timeline.model import Job, ParseError, Run, parse_jobs, parse_time
from conftest import OWNER, RECORDED
from shapes import job_body, make_jobs, run_body


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-11-10T13:04:24Z", datetime(2026, 11, 10, 13, 4, 24, tzinfo=UTC)),
        ("2026-11-10T18:04:24+05:00", datetime(2026, 11, 10, 13, 4, 24, tzinfo=UTC)),
        ("2026-11-10T08:04:24-05:00", datetime(2026, 11, 10, 13, 4, 24, tzinfo=UTC)),
        ("2026-11-10T13:04:24.250Z", datetime(2026, 11, 10, 13, 4, 24, 250000, tzinfo=UTC)),
        ("2026-11-10T13:04:24", datetime(2026, 11, 10, 13, 4, 24, tzinfo=UTC)),
    ],
)
def test_timestamps_become_aware_utc(text: str, expected: datetime) -> None:
    parsed = parse_time(text)
    assert parsed == expected
    assert parsed is not None and parsed.utcoffset() is not None
    assert parsed.tzinfo == UTC


@pytest.mark.parametrize("value", [None, ""])
def test_a_missing_timestamp_is_none(value: object) -> None:
    assert parse_time(value) is None


@pytest.mark.parametrize("value", ["yesterday", "2026-13-40T00:00:00Z", 1732870000])
def test_a_bad_timestamp_is_a_parse_error(value: object) -> None:
    with pytest.raises(ParseError):
        parse_time(value)


def test_recorded_jobs_parse_with_steps_in_order() -> None:
    path = RECORDED / f"repos/{OWNER}/evalboard/actions/runs/42821183414/attempts/1/jobs.json"
    jobs = parse_jobs(json.loads(path.read_text())["body"])
    assert len(jobs) == 8
    deploy = next(job for job in jobs if job.name == "deploy")
    assert deploy.outcome == "success"
    assert deploy.started_at == datetime(2026, 11, 10, 13, 5, 33, tzinfo=UTC)
    numbers = [step.number for step in deploy.steps]
    assert numbers == sorted(numbers)
    assert deploy.steps[0].name == "Set up job"


def test_a_job_still_running_has_no_completion() -> None:
    (job,) = make_jobs(job_body("build", 5, None))
    assert job.status == "in_progress"
    assert job.completed_at is None
    assert job.outcome == "in_progress"


def test_run_keeps_referenced_workflows_and_attempt() -> None:
    body = run_body(attempt=3)
    body["referenced_workflows"] = [
        {"path": "octo/shared/.github/workflows/test.yml@v1", "sha": "a" * 40, "ref": "v1"},
        {"sha": "ignored without a path"},
    ]
    run = Run.from_api(body, "octo", "demo")
    assert run.run_attempt == 3
    assert run.slug == "octo/demo"
    assert [ref.path for ref in run.referenced_workflows] == [
        "octo/shared/.github/workflows/test.yml@v1"
    ]
    assert run.started == run.run_started_at


def test_run_start_falls_back_to_created_at() -> None:
    body = run_body()
    body["run_started_at"] = None
    run = Run.from_api(body, "octo", "demo")
    assert run.started == run.created_at


@pytest.mark.parametrize(
    "body",
    [{"jobs": "nope"}, [], {"total_count": 1}],
)
def test_a_jobs_response_of_the_wrong_shape_is_refused(body: object) -> None:
    with pytest.raises(ParseError):
        parse_jobs(body)


def test_a_job_without_an_integer_id_is_refused() -> None:
    body = job_body("x", 0, 1)
    body["id"] = "12"
    with pytest.raises(ParseError):
        Job.from_api(body)
