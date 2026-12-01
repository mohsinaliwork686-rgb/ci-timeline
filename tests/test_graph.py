"""The critical path and the savings, on hand-built DAGs in the documented API shapes."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from ci_timeline.graph import Analysis, analyse
from ci_timeline.workflow import JobSpec, Source, build_specs, parse_workflow
from shapes import T0, job_body, make_jobs, make_run

SOURCE = Source("octo", "demo", "0" * 40, ".github/workflows/ci.yml")


def specs_for(jobs_yaml: str) -> list[JobSpec]:
    return build_specs(parse_workflow("jobs:\n" + jobs_yaml), SOURCE).specs


def path_names(result: Analysis) -> list[str]:
    return [step.name for step in result.path]


def saving(result: Analysis, label: str) -> float:
    return next(s.saves for s in result.savings if s.label == label)


def check_invariants(result: Analysis) -> None:
    """Every second of wall time lands on the path; no saving beats the time it removes."""
    assert result.path_run + result.path_wait == pytest.approx(result.wall)
    for item in result.savings:
        assert 0 <= item.saves <= item.run + 1e-9
    assert all(value >= 0 for value in result.slack.values())
    for step in result.path:
        assert result.slack[step.job_id] == pytest.approx(0.0)


def run_of(jobs_yaml: str | None, *bodies: dict[str, Any], **run: Any) -> Analysis:
    specs = specs_for(jobs_yaml) if jobs_yaml is not None else None
    result = analyse(make_run(**run), make_jobs(*bodies), specs, now=run.pop("now", None))
    check_invariants(result)
    return result


LINE = """
  a: {runs-on: x}
  b: {needs: a, runs-on: x}
  c: {needs: [b], runs-on: x}
"""


def test_a_straight_line_is_all_critical() -> None:
    result = run_of(
        LINE,
        job_body("a", 2, 20),
        job_body("b", 23, 80, created=21),
        job_body("c", 82, 100, created=81),
    )
    assert path_names(result) == ["a", "b", "c"]
    assert result.wall == 100
    assert [step.wait for step in result.path] == [2, 3, 2]
    assert result.path_run == 93
    assert result.share == pytest.approx(0.93)
    # Each job is alone on its link, so all of its running time would be saved.
    assert [saving(result, name) for name in "abc"] == [18, 57, 18]


DIAMOND = """
  setup: {runs-on: x}
  build: {needs: setup, runs-on: x}
  lint: {needs: setup, runs-on: x}
  test: {needs: build, runs-on: x}
  deploy: {needs: [test, lint], runs-on: x}
"""


def test_the_roadmap_diamond_lint_saves_nothing_build_saves_minutes() -> None:
    # setup 1m -> build 6m -> test 5m -> deploy 1m, and setup -> lint 1m -> deploy.
    result = run_of(
        DIAMOND,
        job_body("setup", 0, 60),
        job_body("build", 60, 420),
        job_body("lint", 60, 120),
        job_body("test", 420, 720),
        job_body("deploy", 720, 780),
    )
    assert path_names(result) == ["setup", "build", "test", "deploy"]
    assert result.wall == 780
    lint = next(n for n in result.nodes if n.name == "lint")
    assert not result.on_path(lint.id)
    assert result.slack[lint.id] == 600  # it could take 10 more minutes and change nothing
    # Making build 3 minutes faster saves 3 minutes; making it instant saves all 6.
    assert saving(result, "build") == 360
    assert result.best is not None and result.best.label == "build"
    assert all(s.label != "lint" for s in result.savings)


def test_fully_parallel_jobs_the_saving_stops_at_the_next_longest() -> None:
    result = run_of(
        "  a: {runs-on: x}\n  b: {runs-on: x}\n  c: {runs-on: x}\n",
        job_body("a", 1, 50),
        job_body("b", 1, 95),
        job_body("c", 2, 88),
    )
    assert path_names(result) == ["b"]
    (only,) = result.savings
    assert only.saves == 7  # b can lose 7s before c, finishing at 88s, decides the run
    assert only.then == "c"


def test_a_single_job() -> None:
    result = run_of("  only: {runs-on: x}\n", job_body("only", 3, 40))
    assert path_names(result) == ["only"]
    assert result.path[0].wait == 3
    assert result.savings[0].saves == 37
    assert result.savings[0].then is None


def test_ties_are_broken_by_running_time_and_named() -> None:
    result = run_of(
        "  x: {runs-on: x}\n  y: {runs-on: x}\n  join: {needs: [x, y], runs-on: x}\n",
        job_body("x", 10, 60),
        job_body("y", 2, 60),  # same finish, longer running
        job_body("join", 62, 70),
    )
    assert path_names(result) == ["y", "join"]
    assert result.path[0].tied_with == ("x",)
    # Speeding up either tied job alone saves nothing: the other one still finishes at 60s.
    assert saving(result, "y") == 0


def test_ties_without_a_difference_fall_back_to_the_name() -> None:
    result = run_of(
        "  b: {runs-on: x}\n  a: {runs-on: x}\n",
        job_body("b", 0, 30),
        job_body("a", 0, 30),
    )
    assert path_names(result) == ["a"]
    assert result.path[0].tied_with == ("b",)


MATRIX = """
  test:
    strategy: {matrix: {python: ["3.12", "3.13", "3.14"]}}
    runs-on: x
  deploy: {needs: test, runs-on: x}
"""


def test_matrix_legs_one_leg_saves_little_all_legs_save_more() -> None:
    result = run_of(
        MATRIX,
        job_body("test (3.12)", 2, 60),
        job_body("test (3.13)", 2, 90),
        job_body("test (3.14)", 2, 80),
        job_body("deploy", 93, 120, created=91),
    )
    assert path_names(result) == ["test (3.13)", "deploy"]
    leg = next(s for s in result.savings if s.label == "test (3.13)")
    assert leg.saves == 10
    assert leg.then == "test (3.14)"
    group = next(s for s in result.savings if s.label == "test (all 3 jobs)")
    assert group.saves == 88  # every leg instant: deploy starts after its 3s wait
    deploy = next(n for n in result.nodes if n.name == "deploy")
    assert len(deploy.preds) == 3


def test_a_skipped_job_takes_no_time_and_a_failed_one_keeps_its_time() -> None:
    result = run_of(
        "  build: {runs-on: x}\n  lint: {runs-on: x}\n  deploy: {needs: build, runs-on: x}\n",
        job_body("build", 1, 75, conclusion="failure"),
        job_body("lint", 1, 30),
        job_body("deploy", 76, 76, conclusion="skipped", steps=[]),
        conclusion="failure",
    )
    states = {n.name: n.state for n in result.nodes}
    assert states == {"build": "failure", "lint": "success", "deploy": "skipped"}
    assert path_names(result) == ["build", "deploy"]
    assert result.path[1].run == 0
    assert saving(result, "build") == 46  # from 76s down to lint, which finishes at 30s
    assert all(s.label != "deploy" for s in result.savings)


def test_a_skipped_job_without_start_or_finish_times() -> None:
    result = run_of(
        "  build: {runs-on: x}\n  deploy: {needs: build, runs-on: x}\n",
        job_body("build", 0, 40),
        job_body("deploy", None, None, created=41, status="completed", conclusion="skipped"),
    )
    deploy = next(n for n in result.nodes if n.name == "deploy")
    assert deploy.start == deploy.end == 41
    assert deploy.run_time == 0


def test_a_rerun_attempt_starts_the_clock_again_and_skips_carried_over_jobs() -> None:
    # Attempt 2 re-ran only the failed test job; build was carried over from attempt 1.
    run_start = 600
    result = run_of(
        "  build: {runs-on: x}\n  test: {needs: build, runs-on: x}\n",
        job_body("build", 1, 50, attempt=1),
        job_body("test", run_start + 4, run_start + 64, created=run_start + 1, attempt=2),
        attempt=2,
        started=run_start,
    )
    assert result.origin == T0 + timedelta(seconds=run_start)
    assert path_names(result) == ["test"]
    assert result.wall == 64
    build = next(n for n in result.nodes if n.name == "build")
    assert build.carried and build.state == "carried over"


def test_a_job_still_running_ends_now_and_one_not_started_has_no_bar() -> None:
    now = T0 + timedelta(seconds=300)
    result = analyse(
        make_run(status="in_progress", conclusion=None),
        make_jobs(
            job_body("build", 2, 100),
            job_body("test", 103, None, created=101, steps=[("Set up job", 103, 104)]),
            job_body("deploy", None, None, created=0, status="queued"),
        ),
        specs_for(
            "  build: {runs-on: x}\n  test: {needs: build, runs-on: x}\n"
            "  deploy: {needs: test, runs-on: x}\n"
        ),
        now=now,
    )
    check_invariants(result)
    test = next(n for n in result.nodes if n.name == "test")
    deploy = next(n for n in result.nodes if n.name == "deploy")
    assert test.running and test.end == 300 and test.state == "running"
    assert deploy.start is None and deploy.end is None and deploy.state == "queued"
    assert result.in_progress
    assert path_names(result) == ["build", "test"]
    assert result.wall == 300


def test_a_running_job_without_now_ends_at_its_last_finished_step() -> None:
    result = analyse(
        make_run(status="in_progress", conclusion=None),
        make_jobs(job_body("build", 2, None, steps=[("one", 2, 9), ("two", 9, None)])),
        specs_for("  build: {runs-on: x}\n"),
    )
    assert result.nodes[0].end == 9


def test_a_job_that_finished_before_it_started_is_clamped_to_zero() -> None:
    # A real cancelled job did this: started 18:14:54, completed 18:14:53.
    result = run_of(
        "  test: {runs-on: x}\n  deploy: {needs: test, runs-on: x}\n",
        job_body("test", 2, 500, conclusion="cancelled"),
        job_body("deploy", 501, 500, created=501, conclusion="cancelled", steps=[]),
        conclusion="cancelled",
    )
    deploy = next(n for n in result.nodes if n.name == "deploy")
    assert deploy.run_time == 0
    assert result.wall == 501


def test_steps_without_times_are_left_out_of_the_sinks() -> None:
    result = run_of(
        "  build: {runs-on: x}\n",
        job_body(
            "build", 0, 60, steps=[("checkout", 0, 5), ("never ran", None, None), ("make", 5, 60)]
        ),
    )
    assert [(s.step, s.duration) for s in result.steps] == [("make", 55), ("checkout", 5)]


def test_timezones_do_not_change_the_answer() -> None:
    plain = job_body("a", 0, 30)
    shifted = dict(plain)
    for key in ("created_at", "started_at", "completed_at"):
        value = plain[key]
        hour = int(value[11:13]) + 5
        shifted[key] = f"{value[:11]}{hour:02d}{value[13:19]}+05:00"
    left = run_of("  a: {runs-on: x}\n", plain)
    right = run_of("  a: {runs-on: x}\n", shifted)
    assert left.wall == right.wall == 30


def test_without_a_workflow_file_dependencies_are_inferred_from_timestamps() -> None:
    result = run_of(
        None,
        job_body("check", 1, 60),
        job_body("e2e", 1, 40),
        job_body("deploy", 65, 90, created=61),
    )
    assert result.dag == "inferred"
    deploy = next(n for n in result.nodes if n.name == "deploy")
    check = next(n for n in result.nodes if n.name == "check")
    assert deploy.preds == (check.id,)
    assert path_names(result) == ["check", "deploy"]


def test_jobs_that_match_nothing_are_independent_and_reported() -> None:
    result = run_of("  a: {runs-on: x}\n", job_body("a", 0, 10), job_body("mystery", 0, 20))
    assert any("mystery" in warning for warning in result.warnings)
    assert path_names(result) == ["mystery"]


def test_a_job_that_started_before_its_dependency_finished_is_flagged() -> None:
    result = analyse(
        make_run(),
        make_jobs(job_body("a", 0, 50), job_body("b", 10, 60)),
        specs_for("  a: {runs-on: x}\n  b: {needs: a, runs-on: x}\n"),
    )
    assert any("graph may be wrong" in warning for warning in result.warnings)


def test_display_order_keeps_matrix_legs_together() -> None:
    result = run_of(
        MATRIX + "  lint: {runs-on: x}\n",
        job_body("test (3.12)", 5, 60),
        job_body("lint", 3, 20),
        job_body("test (3.13)", 9, 70),
        job_body("deploy", 72, 80, created=71),
    )
    assert [n.name for n in result.nodes] == ["lint", "test (3.12)", "test (3.13)", "deploy"]
