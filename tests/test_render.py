from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from datetime import timedelta
from pathlib import Path

import pytest

from ci_timeline.fetch import GitHub
from ci_timeline.graph import Analysis, analyse
from ci_timeline.render import (
    fits,
    format_duration,
    percent,
    render_svg,
    tick_step,
    truncate,
)
from shapes import T0, job_body, make_jobs, make_run
from test_recorded import analysed

SNAPSHOTS = Path(__file__).parent / "snapshots"
SVG = "{http://www.w3.org/2000/svg}"


def parse(svg: str) -> ET.Element:
    root = ET.fromstring(svg)
    assert root.tag == f"{SVG}svg"
    assert root.get("viewBox") == f"0 0 {root.get('width')} {root.get('height')}"
    return root


def snapshot(name: str, actual: str) -> None:
    """Compare with the stored file; UPDATE_SNAPSHOTS=1 rewrites it."""
    path = SNAPSHOTS / name
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8")
    assert path.exists(), f"no snapshot {name}; run with UPDATE_SNAPSHOTS=1 to write it"
    assert actual == path.read_text(encoding="utf-8"), f"{name} changed; see UPDATE_SNAPSHOTS"


def test_a_real_run_renders_as_valid_svg_and_matches_its_snapshot(recorded: GitHub) -> None:
    result = analysed(recorded, "evalboard", 42821183414)
    svg = render_svg(result)
    root = parse(svg)
    texts = ["".join(t.itertext()) for t in root.iter(f"{SVG}text")]
    assert "check (windows-latest, 20)" in texts
    assert "deploy" in texts
    assert "Run npm ci" in texts  # the longest step on a critical job, labelled inside its bar
    assert sum(1 for g in root.iter(f"{SVG}g")) == 8  # one group per job
    snapshot("evalboard-42821183414.svg", svg)


def test_rendering_is_deterministic(recorded: GitHub) -> None:
    first = render_svg(analysed(recorded, "helmdrift", 39759820144), "dark")
    second = render_svg(analysed(recorded, "helmdrift", 39759820144), "dark")
    assert first == second
    snapshot("helmdrift-39759820144-dark.svg", first)


def test_a_failed_job_gets_a_mark_and_a_word(recorded: GitHub) -> None:
    svg = render_svg(analysed(recorded, "helmdrift", 39759820144))
    assert "✕" in svg and "failed" in svg


@pytest.mark.parametrize("theme", ["light", "dark", "auto"])
def test_themes(recorded: GitHub, theme: str) -> None:
    svg = render_svg(analysed(recorded, "grounded", 45959613895), theme)
    parse(svg)
    assert ("prefers-color-scheme" in svg) == (theme == "auto")
    assert (".bg{fill:#191919}" in svg) == (theme != "light")  # auto carries both
    assert (".bg{fill:#ffffff}" in svg) == (theme != "dark")


def test_an_unknown_theme_is_refused(recorded: GitHub) -> None:
    with pytest.raises(ValueError):
        render_svg(analysed(recorded, "grounded", 45959613895), "sepia")


def hostile() -> Analysis:
    name = "<script>alert('x')</script> & \"quotes\""
    return analyse(
        make_run(),
        make_jobs(job_body(name, 0, 30, steps=[("<b>step</b> & more", 0, 30)])),
        None,
    )


def test_names_from_the_api_are_escaped() -> None:
    svg = render_svg(hostile())
    root = parse(svg)
    assert "<script>" not in svg and "<b>" not in svg
    assert any("<script>" in "".join(t.itertext()) for t in root.iter(f"{SVG}text"))


def test_a_run_still_going_and_a_queued_job() -> None:
    result = analyse(
        make_run(status="in_progress", conclusion=None),
        make_jobs(job_body("build", 1, None), job_body("deploy", None, None, status="queued")),
        None,
        now=T0 + timedelta(seconds=90),
    )
    svg = render_svg(result)
    parse(svg)
    assert "so far" in svg and "queued" in svg


def test_a_run_with_no_jobs_still_renders() -> None:
    svg = render_svg(analyse(make_run(), [], None))
    parse(svg)
    assert "No jobs in this run." in svg


def test_long_names_are_truncated_not_overflowing() -> None:
    long_name = "a matrix job with a very long display name " * 4
    result = analyse(make_run(), make_jobs(job_body(long_name, 0, 10)), None)
    svg = render_svg(result)
    assert "…" in svg
    assert long_name.strip() in svg  # still whole in the hover title


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0s"), (0.4, "0s"), (59, "59s"), (61, "1m 01s"), (600, "10m 00s"), (3723, "1h 02m 03s")],
)
def test_format_duration(seconds: float, text: str) -> None:
    assert format_duration(seconds) == text


def test_ticks_stay_few_and_round() -> None:
    assert tick_step(110) == 15
    assert tick_step(45) == 10
    assert tick_step(40 * 60) == 300
    assert tick_step(5) == 1


def test_percent_never_claims_all_or_nothing_falsely() -> None:
    assert percent(39 * 60 + 56, 40 * 60 + 3) == "99%"
    assert percent(40, 40) == "100%"
    assert percent(4, 2403) == "<1%"
    assert percent(0, 10) == "0%"
    assert percent(1, 0) == "-"


def test_label_fitting() -> None:
    assert fits("npm ci", 100, 11)
    assert not fits("Make sure Chrome is present", 60, 11)
    assert truncate("short", 100, 12) == "short"
    assert truncate("a much longer label than fits", 60, 12).endswith("…")
