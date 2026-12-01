"""The client against httpx.MockTransport, and against the recorded responses. No network."""

from __future__ import annotations

import base64
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from ci_timeline.cache import Cache
from ci_timeline.fetch import (
    API_VERSION,
    GitHub,
    GitHubError,
    NotFound,
    RateLimited,
    check_name,
    decode_content,
    find_token,
)
from conftest import OWNER, no_network
from shapes import job_body, run_body

Handler = Callable[[httpx.Request], httpx.Response]


class Clock:
    """A fake clock and sleep: sleeping moves the clock, and is recorded."""

    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now
        self.slept: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def client(
    handler: Handler,
    *,
    clock: Clock | None = None,
    cache: Cache | None = None,
    token: str | None = "test-token",
    max_wait: float = 60.0,
    log: list[str] | None = None,
) -> GitHub:
    clock = clock or Clock()
    return GitHub(
        token,
        cache=cache,
        transport=httpx.MockTransport(handler),
        sleep=clock.sleep,
        clock=clock.time,
        max_wait=max_wait,
        log=(log.append if log is not None else None),
    )


def page(jobs: list[dict[str, Any]], next_page: int | None, total: int) -> httpx.Response:
    headers = {"x-ratelimit-remaining": "4999"}
    if next_page is not None:
        headers["link"] = (
            f"<https://api.github.com/repositories/9/actions/runs/1/attempts/1/jobs?per_page=100"
            f'&page={next_page}>; rel="next", <https://api.github.com/repositories/9/actions/'
            f'runs/1/attempts/1/jobs?per_page=100&page=3>; rel="last"'
        )
    return httpx.Response(200, json={"total_count": total, "jobs": jobs}, headers=headers)


# -- requests ---------------------------------------------------------------------------------


def test_requests_carry_the_documented_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=run_body(status="in_progress", conclusion=None))

    with client(handler) as github:
        github.run("octo", "demo", 1)
    (request,) = seen
    assert request.headers["authorization"] == "Bearer test-token"
    assert request.headers["accept"] == "application/vnd.github+json"
    assert request.headers["x-github-api-version"] == API_VERSION
    assert request.headers["user-agent"].startswith("ci-timeline/")
    assert request.url.params["exclude_pull_requests"] == "true"


def test_without_a_token_no_authorization_header_is_sent() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=run_body())

    with client(handler, token=None) as github:
        github.run("octo", "demo", 1)
    assert "authorization" not in seen[0].headers


# -- paging -----------------------------------------------------------------------------------


def test_paging_follows_the_link_header_and_assembles_every_page() -> None:
    pages = {
        None: page([job_body(f"job {i}", 0, 1) for i in range(100)], 2, 230),
        "2": page([job_body(f"job {i}", 0, 1) for i in range(100, 200)], 3, 230),
        "3": page([job_body(f"job {i}", 0, 1) for i in range(200, 230)], None, 230),
    }
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return pages[request.url.params.get("page")]

    with client(handler) as github:
        jobs = github.jobs("octo", "demo", 1, 1)
    assert [job.name for job in jobs] == [f"job {i}" for i in range(230)]
    assert seen[0].path == "/repos/octo/demo/actions/runs/1/attempts/1/jobs"
    assert seen[0].params["per_page"] == "100"
    # The next pages are fetched from the link header exactly as given.
    assert seen[1].path == "/repositories/9/actions/runs/1/attempts/1/jobs"
    assert len(seen) == 3


def test_a_bare_list_is_paged_too() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"id": 3}])
        link = '<https://api.github.com/repos/o/r/issues/5/comments?page=2>; rel="next"'
        return httpx.Response(200, json=[{"id": 1}, {"id": 2}], headers={"link": link})

    with client(handler) as github:
        assert [c["id"] for c in github.issue_comments("o", "r", 5)] == [1, 2, 3]


def test_a_page_link_to_another_host_is_not_followed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"total_count": 2, "jobs": [job_body("a", 0, 1)]},
            headers={"link": '<https://evil.example/steal?page=2>; rel="next"'},
        )

    with client(handler) as github, pytest.raises(GitHubError, match="another host"):
        github.jobs("octo", "demo", 1, 1)


def test_a_count_mismatch_is_reported() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return page([job_body("a", 0, 1)], None, 2)

    log: list[str] = []
    with client(handler, log=log) as github:
        github.jobs("octo", "demo", 1, 1)
    assert any("counted 2 jobs but returned 1" in line for line in log)


# -- rate limits and retries ------------------------------------------------------------------


def limited(status: int = 403, **headers: str) -> httpx.Response:
    message = headers.pop("message", "API rate limit exceeded for user ID 1.")
    return httpx.Response(status, json={"message": message}, headers=headers)


def test_a_primary_rate_limit_waits_for_the_reset_then_retries() -> None:
    clock = Clock()
    responses = [
        limited(
            403, **{"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(clock.now) + 30)}
        ),
        httpx.Response(200, json=run_body()),
    ]
    with client(lambda request: responses.pop(0), clock=clock) as github:
        run = github.run("octo", "demo", 1)
    assert run.id == 1
    assert clock.slept == [31.0]


def test_a_primary_rate_limit_far_in_the_future_stops_with_a_message() -> None:
    clock = Clock()
    reset = str(int(clock.now) + 3000)

    def handler(request: httpx.Request) -> httpx.Response:
        return limited(429, **{"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset})

    with (
        client(handler, clock=clock) as github,
        pytest.raises(RateLimited, match="resets at") as caught,
    ):
        github.run("octo", "demo", 1)
    assert clock.slept == []
    assert caught.value.reset_at is not None


def test_a_secondary_rate_limit_honours_retry_after() -> None:
    clock = Clock()
    responses = [
        limited(429, message="You have exceeded a secondary rate limit.", **{"retry-after": "5"}),
        httpx.Response(200, json=run_body()),
    ]
    with client(lambda request: responses.pop(0), clock=clock) as github:
        github.run("octo", "demo", 1)
    assert clock.slept == [5.0]


def test_a_secondary_rate_limit_without_retry_after_backs_off_then_gives_up() -> None:
    clock = Clock()

    def handler(request: httpx.Request) -> httpx.Response:
        return limited(403, message="You have exceeded a secondary rate limit.")

    with (
        client(handler, clock=clock, max_wait=1000) as github,
        pytest.raises(RateLimited, match="secondary rate limit"),
    ):
        github.run("octo", "demo", 1)
    assert clock.slept == [60.0, 120.0, 240.0]


def test_a_403_that_is_not_a_rate_limit_fails_at_once() -> None:
    clock = Clock()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "Resource not accessible by integration"})

    with client(handler, clock=clock) as github, pytest.raises(GitHubError, match="not accessible"):
        github.run("octo", "demo", 1)
    assert clock.slept == []


def test_server_errors_and_dropped_connections_are_retried() -> None:
    clock = Clock()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("TLS handshake timeout")
        if calls["n"] == 2:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, json=run_body())

    with client(handler, clock=clock) as github:
        assert github.run("octo", "demo", 1).id == 1
    assert clock.slept == [1.0, 2.0]


def test_a_network_that_stays_down_is_a_clear_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    with client(handler) as github, pytest.raises(GitHubError, match="could not reach GitHub"):
        github.run("octo", "demo", 1)


def test_running_low_on_requests_is_logged_once() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=run_body(status="in_progress", conclusion=None),
            headers={"x-ratelimit-remaining": "12", "x-ratelimit-reset": "1800000000"},
        )

    log: list[str] = []
    with client(handler, log=log) as github:
        github.run("octo", "demo", 1)
        github.run("octo", "demo", 1)
    assert log == ["GitHub API: 12 requests left, until 08:00 UTC"]
    assert github.remaining == 12


def test_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    with client(handler) as github:
        with pytest.raises(NotFound):
            github.run("octo", "demo", 1)
        assert github.file_at("octo", "demo", ".github/workflows/ci.yml", "main") is None


# -- the cache --------------------------------------------------------------------------------


def contents(text: str) -> dict[str, Any]:
    encoded = base64.encodebytes(text.encode()).decode()  # with line breaks, as the API sends
    return {"type": "file", "encoding": "base64", "content": encoded, "path": "x.yml"}


def test_finished_things_are_cached_and_read_back_without_requests(tmp_path: Path) -> None:
    sha = "b" * 40
    run = run_body() | {"actor": {"login": "someone"}, "head_commit": {"author": {"email": "e"}}}
    routes = {
        "/repos/octo/demo/actions/runs/1": run,
        "/repos/octo/demo/actions/runs/1/attempts/1/jobs": {
            "total_count": 1,
            "jobs": [job_body("a", 0, 5)],
        },
        "/repos/octo/demo/contents/.github/workflows/ci.yml": contents("jobs: {}\n"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=routes[request.url.path])

    cache = Cache(tmp_path)
    with client(handler, cache=cache, token="sekrit-token") as github:
        github.run("octo", "demo", 1)
        github.jobs("octo", "demo", 1, 1)
        assert github.file_at("octo", "demo", ".github/workflows/ci.yml", sha) == "jobs: {}\n"
    transport = httpx.MockTransport(no_network)
    with GitHub(None, cache=cache, transport=transport, offline=True) as offline:
        assert offline.run("octo", "demo", 1).id == 1
        assert [job.name for job in offline.jobs("octo", "demo", 1, 1)] == ["a"]
        assert offline.file_at("octo", "demo", ".github/workflows/ci.yml", sha) == "jobs: {}\n"
        assert offline.requests == 0
    written = "".join(path.read_text() for path in tmp_path.rglob("*.json"))
    assert "sekrit-token" not in written
    assert "someone" not in written and '"email"' not in written


def test_unfinished_things_and_branch_refs_are_not_cached(tmp_path: Path) -> None:
    routes = {
        "/repos/octo/demo/actions/runs/1": run_body(status="in_progress", conclusion=None),
        "/repos/octo/demo/actions/runs/1/attempts/1/jobs": {
            "total_count": 2,
            "jobs": [job_body("a", 0, 5), job_body("b", 0, None)],
        },
        "/repos/octo/demo/contents/.github/workflows/ci.yml": contents("jobs: {}\n"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=routes[request.url.path])

    with client(handler, cache=Cache(tmp_path)) as github:
        github.run("octo", "demo", 1)
        github.jobs("octo", "demo", 1, 1)
        github.file_at("octo", "demo", ".github/workflows/ci.yml", "main")
    assert list(tmp_path.rglob("*.json")) == []


def test_the_recorded_responses_serve_a_whole_run_offline(recorded: GitHub) -> None:
    run = recorded.run(OWNER, "evalboard", 42821183414)
    jobs = recorded.jobs(OWNER, "evalboard", run.id, run.run_attempt)
    text = recorded.file_at(OWNER, "evalboard", run.path, run.head_sha)
    assert run.name == "ci" and run.run_number == 5
    assert len(jobs) == 8
    assert text is not None and "needs: [check, e2e]" in text


# -- small parts ------------------------------------------------------------------------------


def test_decode_content_handles_line_breaks_and_refuses_big_files() -> None:
    assert decode_content(contents("name: ci\n" * 40)) == "name: ci\n" * 40
    assert decode_content({"type": "dir"}) is None
    with pytest.raises(GitHubError, match="over 1 MB"):
        decode_content({"type": "file", "encoding": "none", "content": ""})


def test_find_token_prefers_gh_token_then_github_token_then_gh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gh(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args == ["gh", "auth", "token"]
        return subprocess.CompletedProcess(args, 0, stdout="from-gh\n", stderr="")

    def gh_missing_login(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 1, stdout="", stderr="not logged in")

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/gh")
    assert find_token({"GH_TOKEN": "a", "GITHUB_TOKEN": "b"}, gh) == ("a", "GH_TOKEN")
    assert find_token({"GITHUB_TOKEN": "b"}, gh) == ("b", "GITHUB_TOKEN")
    assert find_token({}, gh) == ("from-gh", "gh auth token")
    assert find_token({}, gh_missing_login) == (None, "none")
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert find_token({}, gh) == (None, "none")


@pytest.mark.parametrize("name", ["..", ".", "a/b", "a b", "", "x?y"])
def test_check_name_refuses_names_that_could_change_the_url(name: str) -> None:
    with pytest.raises(ValueError):
        check_name(name, "repository")


def test_check_name_accepts_real_names() -> None:
    assert check_name("mohsinaliwork686-rgb.github.io", "repository") == (
        "mohsinaliwork686-rgb.github.io"
    )


def test_recorded_fixtures_round_trip_as_json() -> None:
    # A guard on the recorder: every fixture is plain JSON with a body.
    from conftest import RECORDED

    for path in RECORDED.rglob("*.json"):
        assert "body" in json.loads(path.read_text())
