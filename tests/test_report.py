from __future__ import annotations

import json

from ci_timeline.fetch import GitHub
from ci_timeline.graph import analyse
from ci_timeline.report import headline, json_report, text_report
from shapes import job_body, make_jobs, make_run
from test_recorded import analysed


def test_the_text_report_names_the_path_the_savings_and_the_slack(recorded: GitHub) -> None:
    text = text_report(analysed(recorded, "evalboard", 42821183414), "timeline.svg")
    assert "Total: 1m 50s across 8 jobs" in text
    assert "Critical path (1m 43s running of the 1m 50s, plus 7s waiting):" in text
    assert "check (windows-latest, 20)      1m 02s   56% of total   after 2s waiting" in text
    assert "then check (windows-latest, 22) decides the run" in text
    assert "e2e                                56s  5s of slack, not blocking" in text
    assert text.endswith("Written to timeline.svg\n")


def test_a_tie_is_said_plainly(recorded: GitHub) -> None:
    result = analysed(recorded, "grounded", 45959613895)
    assert "tied with test (3.14)" in text_report(result)
    # The best single change is all three legs together, not either tied leg alone.
    assert headline(result).startswith("Worth speeding up: test (all 3 jobs)")


def test_a_failed_job_on_the_path_is_marked(recorded: GitHub) -> None:
    result = analysed(recorded, "mohsinaliwork686-rgb.github.io", 44144200898, 1)
    text = text_report(result)
    assert "cancelled" in text


def test_nothing_finished_yet() -> None:
    result = analyse(
        make_run(status="queued", conclusion=None),
        make_jobs(job_body("build", None, None, status="queued")),
        None,
    )
    assert "No job has finished yet." in text_report(result)


def test_an_inferred_graph_is_noted() -> None:
    result = analyse(
        make_run(), make_jobs(job_body("a", 1, 30), job_body("b", 33, 40, created=31)), None
    )
    assert "dependencies were inferred" in text_report(result)


def test_json_report_is_complete_and_serialisable(recorded: GitHub) -> None:
    report = json_report(analysed(recorded, "evalboard", 42821183414))
    again = json.loads(json.dumps(report))
    assert again["wall_seconds"] == 110
    assert again["critical_path"]["running_seconds"] == 103
    assert [j["name"] for j in again["critical_path"]["jobs"]] == [
        "check (windows-latest, 20)",
        "deploy",
    ]
    assert again["savings"][0] == {
        "label": "deploy",
        "job_ids": [again["critical_path"]["jobs"][1]["id"]],
        "running_seconds": 41,
        "saves_seconds": 41,
        "then": None,
    }
    deploy = next(j for j in again["jobs"] if j["name"] == "deploy")
    assert len(deploy["needs"]) == 7
    assert again["run"]["started_at"] == "2026-11-10T13:04:24Z"


def test_a_run_that_was_mostly_waiting_says_so() -> None:
    # A macOS job that queued five minutes for a runner, then ran for one.
    result = analyse(
        make_run(),
        make_jobs(job_body("linux", 2, 90), job_body("macos", 304, 365, created=1)),
        None,
    )
    assert headline(result).startswith("Most of this run was waiting to start: 5m 04s of 6m 05s")
    assert "no other job takes over" not in text_report(result)
