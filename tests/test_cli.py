"""The command end to end, on recorded runs and hand-written ones. No network."""

from __future__ import annotations

import base64
import io
import json
import shutil
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from ci_timeline.cache import Cache
from ci_timeline.cli import main
from conftest import OWNER, RECORDED, no_network
from shapes import T0, job_body, run_body

EVALBOARD = f"https://github.com/{OWNER}/evalboard/actions/runs/42821183414"


def run_cli(
    args: list[str], cache: Path, *, transport: httpx.BaseTransport | None = None, **kw: Any
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    # Without a fake GitHub, everything must come from the cache.
    offline = ["--offline"] if transport is None else []
    code = main(
        [*args, "--cache-dir", str(cache), *offline],
        transport=transport or httpx.MockTransport(no_network),
        stdout=out,
        stderr=err,
        token_finder=kw.pop("token_finder", lambda: ("test-token", "GH_TOKEN")),
        **kw,
    )
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    """A copy of the recorded responses, so no test can change the fixtures."""
    target = tmp_path / "cache"
    shutil.copytree(RECORDED, target)
    return target


def test_a_run_url_prints_the_report_and_writes_the_svg(cache: Path, tmp_path: Path) -> None:
    svg = tmp_path / "timeline.svg"
    code, out, err = run_cli([EVALBOARD, "--svg", str(svg)], cache)
    assert code == 0, err
    assert "Total: 1m 50s across 8 jobs" in out
    assert f"Written to {svg}" in out
    assert svg.read_text().startswith("<svg")


def test_repo_and_run_flags_with_json(cache: Path) -> None:
    code, out, _ = run_cli(
        ["--repo", f"{OWNER}/helmdrift", "--run", "39759820144", "--json", "--no-svg"], cache
    )
    assert code == 0
    report = json.loads(out)
    assert report["run"]["outcome"] == "failure"
    assert report["critical_path"]["jobs"][0]["name"] == "cluster"


def test_an_earlier_attempt_from_the_url_or_the_flag(cache: Path) -> None:
    url = f"https://github.com/{OWNER}/mohsinaliwork686-rgb.github.io/actions/runs/44144200898"
    for args in ([f"{url}/attempts/1"], [url, "--attempt", "1"]):
        code, out, _ = run_cli([*args, "--no-svg"], cache)
        assert code == 0
        assert "attempt 1 · cancelled" in out
    code, _, err = run_cli([url, "--attempt", "5", "--no-svg"], cache)
    assert code == 2 and "attempts 1 to 2" in err


def test_the_summary_is_appended(cache: Path, tmp_path: Path) -> None:
    summary = tmp_path / "summary.md"
    summary.write_text("earlier step\n")
    code, _, _ = run_cli([EVALBOARD, "--no-svg", "--summary", str(summary)], cache)
    assert code == 0
    text = summary.read_text()
    assert text.startswith("earlier step\n<!-- ci-timeline -->")


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "give a run URL"),
        (["https://example.com/x"], "not a run URL"),
        (["--repo", "a/b"], "give --run ID or --latest"),
        (["--repo", "../x", "--run", "1"], "not a valid owner name"),
    ],
)
def test_bad_input_is_a_usage_error(cache: Path, args: list[str], message: str) -> None:
    code, _, err = run_cli(args, cache)
    assert code == 2
    assert message in err


def test_a_missing_run_is_a_clear_error_not_a_traceback(cache: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    code, _, err = run_cli(
        ["--repo", "octo/demo", "--run", "5"], cache, transport=httpx.MockTransport(handler)
    )
    assert code == 1
    assert "wasn't found in octo/demo" in err
    assert "Traceback" not in err


def test_comment_needs_a_token(cache: Path) -> None:
    code, _, err = run_cli(
        [EVALBOARD, "--comment", "3", "--no-svg"], cache, token_finder=lambda: (None, "none")
    )
    assert code == 2 and "needs a token" in err


# -- hand-written runs, served from a temporary cache -----------------------------------------


def contents(text: str) -> dict[str, Any]:
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.encodebytes(text.encode()).decode(),
    }


CALLER = """
name: ci
on: [push]
jobs:
  setup:
    runs-on: ubuntu-latest
  tests:
    name: Tests
    needs: setup
    uses: ./.github/workflows/tests.yml
  deploy:
    needs: tests
    runs-on: ubuntu-latest
"""

CALLED = """
on: workflow_call
jobs:
  unit:
    name: unit tests
    strategy:
      matrix:
        python: ["3.12", "3.14"]
    runs-on: ubuntu-latest
  integration:
    needs: unit
    runs-on: ubuntu-latest
"""


def test_a_run_with_a_reusable_workflow(tmp_path: Path) -> None:
    cache = Cache(tmp_path)
    sha = "0" * 40
    base = "/repos/octo/demo"
    cache.put(f"{base}/actions/runs/1", run_body())
    cache.put(
        f"{base}/actions/runs/1/attempts/1/jobs",
        {
            "total_count": 5,
            "jobs": [
                job_body("setup", 2, 20),
                job_body("Tests / unit tests (3.12)", 23, 80, created=21),
                job_body("Tests / unit tests (3.14)", 23, 95, created=21),
                job_body("Tests / integration", 98, 150, created=96),
                job_body("deploy", 153, 170, created=151),
            ],
        },
    )
    cache.put(f"{base}/contents/.github/workflows/ci.yml", contents(CALLER), {"ref": sha})
    cache.put(f"{base}/contents/.github/workflows/tests.yml", contents(CALLED), {"ref": sha})
    code, out, err = run_cli(["--repo", "octo/demo", "--run", "1", "--json", "--no-svg"], tmp_path)
    assert code == 0, err
    report = json.loads(out)
    assert report["dependencies"] == "workflow"
    assert report["warnings"] == []
    assert [j["name"] for j in report["critical_path"]["jobs"]] == [
        "setup",
        "Tests / unit tests (3.14)",
        "Tests / integration",
        "deploy",
    ]
    by_name = {j["name"]: j for j in report["jobs"]}
    assert by_name["Tests / integration"]["workflow_job"] == "tests/integration"
    assert len(by_name["deploy"]["needs"]) == 3


def test_a_run_still_in_progress_is_not_cached_and_says_so(tmp_path: Path) -> None:
    sha = "0" * 40
    routes = {
        "/repos/octo/demo/actions/runs/2": run_body(
            run_id=2, status="in_progress", conclusion=None
        ),
        "/repos/octo/demo/actions/runs/2/attempts/1/jobs": {
            "total_count": 2,
            "jobs": [job_body("build", 2, 40), job_body("test", 43, None, created=41)],
        },
        "/repos/octo/demo/contents/.github/workflows/ci.yml": contents(
            "jobs:\n  build: {runs-on: x}\n  test: {needs: build, runs-on: x}\n"
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params.get("ref", sha) == sha
        return httpx.Response(200, json=routes[request.url.path])

    code, out, err = run_cli(
        ["--repo", "octo/demo", "--run", "2", "--no-svg"],
        tmp_path,
        transport=httpx.MockTransport(handler),
        now=T0 + timedelta(seconds=100),
    )
    assert code == 0, err
    assert "Total: 1m 40s so far (still running) across 2 jobs" in out
    cached = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*.json"))
    # Only the workflow file at a full SHA is kept; the running run and its jobs are not.
    assert cached == [f"repos/octo/demo/contents/.github/workflows/ci.yml@ref={sha}.json"]


def test_latest_picks_the_newest_completed_run(tmp_path: Path) -> None:
    seen: list[str] = []
    routes = {
        "/repos/octo/demo/actions/workflows/ci.yml/runs": {
            "total_count": 1,
            "workflow_runs": [run_body(run_id=3)],
        },
        "/repos/octo/demo/actions/runs/3": run_body(run_id=3),
        "/repos/octo/demo/actions/runs/3/attempts/1/jobs": {
            "total_count": 1,
            "jobs": [job_body("build", 1, 30)],
        },
        "/repos/octo/demo/contents/.github/workflows/ci.yml": contents(
            "jobs:\n  build: {runs-on: x}\n"
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=routes[request.url.path])

    code, out, _ = run_cli(
        ["--repo", "octo/demo", "--latest", "--workflow", "ci.yml", "--branch", "main", "--no-svg"],
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    assert code == 0
    assert "status=completed" in seen[0] and "branch=main" in seen[0]
    assert "Total: 30s across 1 job\n" in out


def test_online_the_run_itself_is_fetched_again_because_a_rerun_changes_it(tmp_path: Path) -> None:
    cache = Cache(tmp_path)
    cache.put("/repos/octo/demo/actions/runs/4", run_body(run_id=4, attempt=1))
    sha = "0" * 40
    cache.put(
        "/repos/octo/demo/contents/.github/workflows/ci.yml",
        contents("jobs:\n  build: {runs-on: x}\n"),
        {"ref": sha},
    )
    seen: list[str] = []
    routes = {
        "/repos/octo/demo/actions/runs/4": run_body(run_id=4, attempt=2, started=600),
        "/repos/octo/demo/actions/runs/4/attempts/2/jobs": {
            "total_count": 1,
            "jobs": [job_body("build", 603, 650, attempt=2)],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=routes[request.url.path])

    code, out, _ = run_cli(
        ["--repo", "octo/demo", "--run", "4", "--no-svg"],
        tmp_path,
        transport=httpx.MockTransport(handler),
    )
    assert code == 0
    assert "attempt 2" in out and "Total: 50s" in out
    assert seen == [
        "/repos/octo/demo/actions/runs/4",
        "/repos/octo/demo/actions/runs/4/attempts/2/jobs",
    ]


def test_offline_a_missing_response_is_a_clear_error(tmp_path: Path) -> None:
    code, _, err = run_cli(["--repo", "octo/demo", "--run", "9", "--no-svg"], tmp_path)
    assert code == 1
    assert "offline, and /repos/octo/demo/actions/runs/9 isn't in the cache" in err
