"""A small GitHub REST API client: paging, rate limits, retries and the on-disk cache.

It follows GitHub's documented guidance. A primary rate limit (403 or 429 with
``x-ratelimit-remaining: 0``) waits until ``x-ratelimit-reset``; a secondary one waits
``retry-after``, or at least a minute with exponential backoff. Any wait longer than
``max_wait`` stops with a message instead of sleeping for an hour. Requests are made one at
a time, and paged lists follow the ``link`` header's ``next`` URL as given.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from ci_timeline import __version__
from ci_timeline.cache import Cache, prune_run
from ci_timeline.model import Job, Run, parse_jobs

API_URL = "https://api.github.com"
API_VERSION = "2026-03-10"
PER_PAGE = "100"
LOW_REMAINING = 50
_SHA = re.compile(r"[0-9a-f]{40}")
_NAME = re.compile(r"[A-Za-z0-9_.-]+")


class GitHubError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class NotFound(GitHubError):
    pass


class RateLimited(GitHubError):
    def __init__(self, message: str, reset_at: datetime | None = None) -> None:
        super().__init__(message, status=403)
        self.reset_at = reset_at


def check_name(value: str, what: str) -> str:
    """An owner or repository name, refused if it could escape a URL path."""
    if not _NAME.fullmatch(value) or value in (".", ".."):
        raise ValueError(f"not a valid {what} name: {value!r}")
    return value


def find_token(
    env: Mapping[str, str] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[str | None, str]:
    """A token and where it came from: ``GH_TOKEN``, ``GITHUB_TOKEN``, then ``gh auth token``."""
    env = os.environ if env is None else env
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        token = env.get(name, "").strip()
        if token:
            return token, name
    if shutil.which("gh") is None:
        return None, "none"
    try:
        done = run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, "none"
    token = done.stdout.strip() if done.returncode == 0 else ""
    return (token, "gh auth token") if token else (None, "none")


def _when(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%H:%M UTC")


class GitHub:
    """Read-only calls for runs, jobs and files, plus the two comment calls."""

    def __init__(
        self,
        token: str | None,
        *,
        cache: Cache | None = None,
        transport: httpx.BaseTransport | None = None,
        base_url: str = API_URL,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        max_wait: float = 60.0,
        retries: int = 3,
        log: Callable[[str], None] | None = None,
        offline: bool = False,
    ) -> None:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": f"ci-timeline/{__version__}",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = httpx.Client(
            base_url=base_url,
            headers=headers,
            transport=transport,
            timeout=30.0,
            follow_redirects=True,
        )
        self._host = urlsplit(base_url).netloc
        self.cache = cache
        self._sleep = sleep
        self._clock = clock
        self.max_wait = max_wait
        self.retries = retries
        self._log = log or (lambda message: None)
        self._warned_low = False
        self.requests = 0
        self.remaining: int | None = None
        self.offline = offline

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> GitHub:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- one request ------------------------------------------------------------------------

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        json: object = None,
    ) -> httpx.Response:
        if self.offline:
            raise GitHubError(f"offline, and {urlsplit(url).path} isn't in the cache")
        attempt = 0
        while True:
            try:
                self.requests += 1
                response = self._http.request(method, url, params=params, json=json)
            except httpx.TransportError as exc:
                if attempt >= self.retries:
                    raise GitHubError(f"could not reach GitHub: {exc}") from exc
                self._sleep(2.0**attempt)
                attempt += 1
                continue
            self._note_limits(response)
            if response.status_code in (403, 429):
                wait = self._rate_limit_wait(response, attempt)
                if wait is not None:
                    self._log(f"GitHub rate limit: waiting {wait:.0f}s before retrying")
                    self._sleep(wait)
                    attempt += 1
                    continue
            if response.status_code >= 500 and attempt < self.retries:
                self._sleep(2.0**attempt)
                attempt += 1
                continue
            if response.status_code == 404:
                raise NotFound(f"not found: {method} {response.request.url.path}", 404)
            if response.status_code >= 400:
                raise GitHubError(
                    f"GitHub said {response.status_code} for {method} "
                    f"{response.request.url.path}: {_message(response)}",
                    response.status_code,
                )
            return response

    def _note_limits(self, response: httpx.Response) -> None:
        remaining = response.headers.get("x-ratelimit-remaining")
        if remaining is None or not remaining.isdigit():
            return
        self.remaining = int(remaining)
        if self.remaining < LOW_REMAINING and not self._warned_low:
            self._warned_low = True
            reset = response.headers.get("x-ratelimit-reset", "")
            when = f", until {_when(float(reset))}" if reset.isdigit() else ""
            self._log(f"GitHub API: {self.remaining} requests left{when}")

    def _rate_limit_wait(self, response: httpx.Response, attempt: int) -> float | None:
        """Seconds to wait before retrying, ``None`` if this 403 isn't a rate limit."""
        message = _message(response).lower()
        remaining = response.headers.get("x-ratelimit-remaining")
        retry_after = response.headers.get("retry-after")
        reset = response.headers.get("x-ratelimit-reset")
        secondary = "secondary rate limit" in message
        primary = remaining == "0" and not secondary
        if not (primary or secondary or retry_after is not None):
            return None
        reset_epoch = float(reset) if reset and reset.isdigit() else None
        reset_at = datetime.fromtimestamp(reset_epoch, UTC) if reset_epoch else None
        if retry_after is not None and retry_after.isdigit():
            wait = float(retry_after)
        elif remaining == "0" and reset_epoch is not None:
            wait = max(reset_epoch - self._clock(), 0.0) + 1.0
        else:
            wait = 60.0 * 2.0**attempt
        kind = "secondary rate limit" if secondary else "rate limit"
        if attempt >= self.retries:
            raise RateLimited(f"GitHub {kind}: still limited after {attempt} retries", reset_at)
        if wait > self.max_wait:
            until = f"; it resets at {_when(reset_epoch)}" if reset_epoch else ""
            raise RateLimited(
                f"GitHub {kind}: would have to wait {wait:.0f}s{until}. Run again then, "
                "or raise --max-wait",
                reset_at,
            )
        return wait

    # -- json and pages ---------------------------------------------------------------------

    def get_json(self, path: str, params: Mapping[str, str] | None = None) -> Any:
        return self._request("GET", path, params=params).json()

    def get_paged(
        self, path: str, list_key: str | None, params: Mapping[str, str] | None = None
    ) -> tuple[Any, int]:
        """Every page of a list, assembled, and how many pages it took.

        ``list_key`` names the array in an object response (``"jobs"``); ``None`` means the
        response is a bare array. Returned in the same shape as one page.
        """
        query = {**(params or {}), "per_page": PER_PAGE}
        response = self._request("GET", path, params=query)
        first = response.json()
        items = list(_items(first, list_key))
        pages = 1
        next_url = response.links.get("next", {}).get("url")
        while next_url:
            if urlsplit(next_url).netloc not in ("", self._host):
                raise GitHubError(f"refusing to follow a page link to another host: {next_url}")
            response = self._request("GET", next_url)
            items.extend(_items(response.json(), list_key))
            pages += 1
            next_url = response.links.get("next", {}).get("url")
        if list_key is None:
            return items, pages
        assembled = {key: value for key, value in first.items() if key != list_key}
        assembled[list_key] = items
        return assembled, pages

    # -- what ci-timeline reads -------------------------------------------------------------

    def run(self, owner: str, repo: str, run_id: int, attempt: int | None = None) -> Run:
        """A run, or one attempt of it, written to the cache once it is completed.

        An attempt never changes once it is completed, so it is read from the cache. The run
        itself changes when someone re-runs it, so it is fetched again unless offline.
        """
        path = f"/repos/{owner}/{repo}/actions/runs/{run_id}"
        if attempt is not None:
            path += f"/attempts/{attempt}"
        fresh = attempt is None and not self.offline
        body = self.cache.get(path) if self.cache and not fresh else None
        if body is None:
            body = self.get_json(path, {"exclude_pull_requests": "true"})
            if self.cache and isinstance(body, dict) and body.get("status") == "completed":
                self.cache.put(path, prune_run(body))
        return Run.from_api(body, owner, repo)

    def jobs(self, owner: str, repo: str, run_id: int, attempt: int) -> list[Job]:
        """Every job of one attempt, with its steps. Cached once every job is completed."""
        path = f"/repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs"
        body = self.cache.get(path) if self.cache else None
        if body is None:
            body, pages = self.get_paged(path, "jobs")
            jobs = parse_jobs(body)
            total = body.get("total_count")
            if isinstance(total, int) and total != len(jobs):
                self._log(f"the API counted {total} jobs but returned {len(jobs)}")
            if self.cache and jobs and all(job.status == "completed" for job in jobs):
                self.cache.put(path, body, pages=pages)
            return jobs
        return parse_jobs(body)

    def file_at(self, owner: str, repo: str, file_path: str, ref: str) -> str | None:
        """A file's text at a commit, or ``None`` if it isn't there. Cached for a full SHA."""
        api_path = f"/repos/{owner}/{repo}/contents/{file_path.strip('/')}"
        query = {"ref": ref}
        cacheable = self.cache is not None and _SHA.fullmatch(ref) is not None
        body = self.cache.get(api_path, query) if self.cache and cacheable else None
        if body is None:
            try:
                body = self.get_json(quote(api_path, safe="/"), query)
            except NotFound:
                return None
            if self.cache and cacheable and isinstance(body, dict) and body.get("type") == "file":
                self.cache.put(api_path, body, query)
        return decode_content(body)

    def runs(
        self,
        owner: str,
        repo: str,
        *,
        workflow: str | None = None,
        branch: str | None = None,
        status: str | None = "completed",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Recent runs, newest first. Never cached: the list grows."""
        if workflow:
            path = f"/repos/{owner}/{repo}/actions/workflows/{quote(workflow, safe='')}/runs"
        else:
            path = f"/repos/{owner}/{repo}/actions/runs"
        params: dict[str, str] = {"exclude_pull_requests": "true", "per_page": PER_PAGE}
        if branch:
            params["branch"] = branch
        if status:
            params["status"] = status
        found: list[dict[str, Any]] = []
        page = 1
        while len(found) < limit:
            body = self.get_json(path, {**params, "page": str(page)})
            batch = body.get("workflow_runs", []) if isinstance(body, dict) else []
            found.extend(item for item in batch if isinstance(item, dict))
            if len(batch) < int(PER_PAGE):
                break
            page += 1
        return found[:limit]

    def issue_comments(self, owner: str, repo: str, number: int) -> list[dict[str, Any]]:
        body, _ = self.get_paged(f"/repos/{owner}/{repo}/issues/{number}/comments", None)
        return [item for item in body if isinstance(item, dict)]

    def create_comment(self, owner: str, repo: str, number: int, text: str) -> dict[str, Any]:
        path = f"/repos/{owner}/{repo}/issues/{number}/comments"
        result: dict[str, Any] = self._request("POST", path, json={"body": text}).json()
        return result

    def update_comment(self, owner: str, repo: str, comment_id: int, text: str) -> dict[str, Any]:
        path = f"/repos/{owner}/{repo}/issues/comments/{comment_id}"
        result: dict[str, Any] = self._request("PATCH", path, json={"body": text}).json()
        return result


def _items(page: Any, list_key: str | None) -> list[Any]:
    if list_key is None:
        if not isinstance(page, list):
            raise GitHubError("expected a list response")
        return page
    if not isinstance(page, dict) or not isinstance(page.get(list_key), list):
        raise GitHubError(f"expected a response with a {list_key!r} array")
    items: list[Any] = page[list_key]
    return items


def _message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    message = body.get("message") if isinstance(body, dict) else None
    return message if isinstance(message, str) else ""


def decode_content(body: Any) -> str | None:
    """The text of a contents API file object (base64, with line breaks)."""
    if not isinstance(body, dict) or body.get("type") != "file":
        return None
    if body.get("encoding") != "base64":
        raise GitHubError("the workflow file is over 1 MB, which the contents API won't encode")
    try:
        raw = base64.b64decode(str(body.get("content", "")))
    except (binascii.Error, ValueError) as exc:
        raise GitHubError("the file's base64 content could not be decoded") from exc
    return raw.decode("utf-8", errors="replace")
