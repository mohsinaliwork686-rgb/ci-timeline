"""The analysis on real runs, from recorded responses. The numbers are checked by hand
against the timestamps in tests/fixtures/api."""

from __future__ import annotations

import pytest

from ci_timeline.fetch import GitHub
from ci_timeline.graph import Analysis, analyse
from ci_timeline.workflow import Source, build_specs, parse_workflow
from conftest import OWNER


def analysed(github: GitHub, repo: str, run_id: int, attempt: int | None = None) -> Analysis:
    run = github.run(OWNER, repo, run_id, attempt)
    jobs = github.jobs(OWNER, repo, run.id, run.run_attempt)
    text = github.file_at(OWNER, repo, run.path, run.head_sha)
    assert text is not None
    source = Source(OWNER, repo, run.head_sha, run.path)
    specs = build_specs(parse_workflow(text), source).specs
    result = analyse(run, jobs, specs)
    assert result.path_run + result.path_wait == pytest.approx(result.wall)
    assert result.warnings == ()
    return result


def test_evalboard_matrix_then_deploy(recorded: GitHub) -> None:
    # check (3 systems x 2 node versions) and e2e, then deploy: needs [check, e2e].
    result = analysed(recorded, "evalboard", 42821183414)
    assert result.wall == 110
    assert [(s.name, s.wait, s.run) for s in result.path] == [
        ("check (windows-latest, 20)", 2, 62),
        ("deploy", 5, 41),
    ]
    assert result.share == pytest.approx(103 / 110)
    savings = {s.label: (s.saves, s.then) for s in result.savings}
    # The slowest leg can only lose 2s before its sibling decides the run.
    assert savings["check (windows-latest, 20)"] == (2, "check (windows-latest, 22)")
    assert savings["deploy"] == (41, None)
    # All six legs instant: e2e, off the path until now, takes over.
    assert savings["check (all 6 jobs)"] == (5, "e2e")
    e2e = next(n for n in result.nodes if n.name == "e2e")
    assert result.slack[e2e.id] == 5
    assert result.best is not None and result.best.label == "deploy"


def test_a_cancelled_attempt_then_its_rerun(recorded: GitHub) -> None:
    first = analysed(recorded, "mohsinaliwork686-rgb.github.io", 44144200898, 1)
    assert first.run.outcome == "cancelled"
    deploy = next(n for n in first.nodes if n.name == "deploy")
    assert deploy.run_time == 0  # it reports finishing a second before it started
    assert [s.name for s in first.path] == ["test", "deploy"]

    second = analysed(recorded, "mohsinaliwork686-rgb.github.io", 44144200898)
    assert second.run.run_attempt == 2
    assert second.wall == 124  # from the second attempt's own start, not the first's
    assert [(s.name, s.wait, s.run) for s in second.path] == [
        ("test", 5, 102),
        ("deploy", 5, 12),
    ]


def test_a_failed_run_with_everything_in_parallel(recorded: GitHub) -> None:
    result = analysed(recorded, "helmdrift", 39759820144)
    assert result.run.outcome == "failure"
    assert len(result.nodes) == 14
    lint = next(n for n in result.nodes if n.name == "lint")
    assert lint.state == "failure"
    assert [s.name for s in result.path] == ["cluster"]
    (only,) = [s for s in result.savings if s.label == "cluster"]
    # The kind cluster job decides the run, by 2s over the slowest Windows test.
    assert (only.saves, only.then) == (2, "test (windows-latest, 3.14)")


def test_a_real_tie_where_no_single_job_is_worth_speeding_up(recorded: GitHub) -> None:
    # Five parallel jobs. Two matrix legs finish in the same second, so either one alone
    # could be instant and the run would take exactly as long.
    result = analysed(recorded, "grounded", 45959613895)
    assert result.wall == 45
    (step,) = result.path
    assert (step.name, step.tied_with) == ("test (3.12)", ("test (3.14)",))
    savings = {s.label: (s.saves, s.then) for s in result.savings}
    assert savings["test (3.12)"] == (0, "test (3.14)")
    # All three legs together save 3s, then lint, at 42s, decides the run.
    assert savings["test (all 3 jobs)"] == (3, "lint")


@pytest.mark.parametrize(("attempt", "wait", "run"), [(2, 6, 31), (3, 7, 32)])
def test_rerun_failed_jobs_carries_the_others_over_with_their_old_times(
    recorded: GitHub, attempt: int, wait: int, run: int
) -> None:
    # Only deploy was re-run. GitHub lists the other seven jobs in the new attempt with the
    # new attempt number and a new created_at, but their start and finish from attempt 1.
    result = analysed(recorded, "evalboard", 46249612290, attempt)
    carried = [n.name for n in result.nodes if n.carried]
    assert len(carried) == 7 and "deploy" not in carried
    assert all(n.job.run_attempt == attempt for n in result.nodes)
    assert [(s.name, s.wait, s.run) for s in result.path] == [("deploy", wait, run)]
    assert result.wall == wait + run


def test_the_first_attempt_of_that_run_queued_for_runners(recorded: GitHub) -> None:
    # Pushed to eleven repositories within a minute: the jobs queued for runners first.
    result = analysed(recorded, "evalboard", 46249612290, 1)
    assert result.wall == 182
    assert result.path_wait == 71 and result.path_run == 111
