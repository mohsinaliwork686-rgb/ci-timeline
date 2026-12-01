"""The pull request comment, against a fake GitHub that keeps comments in memory."""

from __future__ import annotations

import json
from typing import Any

import httpx

from ci_timeline.comment import MARKER, markdown, upsert_comment
from ci_timeline.fetch import GitHub
from test_recorded import analysed


class FakeIssue:
    """Comments on one pull request, as the issue comments endpoints return them."""

    def __init__(self, comments: list[dict[str, Any]], page_size: int = 100) -> None:
        self.comments = comments
        self.page_size = page_size
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(f"{request.method} {request.url.path}")
        if request.method == "GET":
            page = int(request.url.params.get("page", "1"))
            start = (page - 1) * self.page_size
            items = self.comments[start : start + self.page_size]
            headers = {}
            if start + self.page_size < len(self.comments):
                url = f"https://api.github.com{request.url.path}?per_page=100&page={page + 1}"
                headers["link"] = f'<{url}>; rel="next"'
            return httpx.Response(200, json=items, headers=headers)
        body = json.loads(request.content)["body"]
        if request.method == "POST":
            comment = {"id": 900 + len(self.comments), "body": body, "user": {"login": "bot"}}
            self.comments.append(comment)
            return httpx.Response(201, json=comment)
        comment_id = int(request.url.path.rsplit("/", 1)[1])
        for comment in self.comments:
            if comment["id"] == comment_id:
                comment["body"] = body
                return httpx.Response(200, json=comment)
        return httpx.Response(404, json={"message": "Not Found"})


def github_for(issue: FakeIssue) -> GitHub:
    return GitHub("token", transport=httpx.MockTransport(issue))


def test_the_markdown_has_the_marker_a_table_and_the_saving(recorded: GitHub) -> None:
    text = markdown(analysed(recorded, "evalboard", 42821183414))
    assert text.startswith(MARKER)
    assert "| check (windows-latest, 20) | 2s | 1m 02s | 56% | 2s, then check" in text
    assert "| deploy | 5s | 41s | 37% | 41s |" in text
    assert "All jobs of check together: up to 5s, then e2e decides the run." in text


def test_no_earlier_comment_creates_one() -> None:
    issue = FakeIssue([{"id": 1, "body": "looks good", "user": {"login": "someone"}}])
    with github_for(issue) as github:
        action, comment = upsert_comment(github, "o", "r", 7, f"{MARKER}\nfirst")
    assert action == "created"
    assert issue.calls == ["GET /repos/o/r/issues/7/comments", "POST /repos/o/r/issues/7/comments"]
    assert len(issue.comments) == 2


def test_an_earlier_comment_is_edited_not_duplicated() -> None:
    issue = FakeIssue([{"id": n, "body": f"comment {n}"} for n in range(1, 150)], page_size=100)
    issue.comments.append({"id": 150, "body": f"{MARKER}\nold report"})
    with github_for(issue) as github:
        action, _ = upsert_comment(github, "o", "r", 7, f"{MARKER}\nnew report")
        again, _ = upsert_comment(github, "o", "r", 7, f"{MARKER}\nnewer report")
    assert (action, again) == ("updated", "updated")
    assert len(issue.comments) == 150
    assert issue.comments[-1]["body"] == f"{MARKER}\nnewer report"
    assert "PATCH /repos/o/r/issues/comments/150" in issue.calls


def test_pipes_in_job_names_do_not_break_the_table(recorded: GitHub) -> None:
    result = analysed(recorded, "evalboard", 42821183414)
    assert "\\|" not in markdown(result)  # no pipes in these names, so nothing escaped
    from ci_timeline.comment import _cell

    assert _cell("a | b") == "a \\| b"
