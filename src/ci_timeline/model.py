"""Runs, jobs and steps, parsed from the GitHub REST API's documented shapes.

Only the fields ci-timeline reads are kept. Every timestamp becomes a timezone-aware UTC
``datetime``, or ``None`` when the API sends ``null`` (a job that hasn't started or finished).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


class ParseError(ValueError):
    """An API response didn't have the shape the documentation describes."""


def parse_time(value: object) -> datetime | None:
    """Parse an ISO 8601 timestamp from the API into an aware UTC datetime.

    Accepts ``Z`` and numeric offsets (``+05:00``), with or without fractional seconds.
    ``None`` and the empty string mean "not yet". A timestamp without an offset is taken to
    be UTC, which is what the API means by it.
    """
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ParseError(f"expected a timestamp string, got {value!r}")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ParseError(f"not an ISO 8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _str(data: Mapping[str, Any], key: str, default: str = "") -> str:
    value = data.get(key)
    if value is None:
        return default
    return str(value)


def _opt_str(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    return None if value is None else str(value)


def _int(data: Mapping[str, Any], key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ParseError(f"expected an integer {key!r}, got {value!r}")
    return value


def _opt_int(data: Mapping[str, Any], key: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ParseError(f"expected an integer {key!r}, got {value!r}")
    return value


@dataclass(frozen=True)
class Step:
    number: int
    name: str
    status: str
    conclusion: str | None
    started_at: datetime | None
    completed_at: datetime | None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> Step:
        return cls(
            number=_int(data, "number"),
            name=_str(data, "name"),
            status=_str(data, "status"),
            conclusion=_opt_str(data, "conclusion"),
            started_at=parse_time(data.get("started_at")),
            completed_at=parse_time(data.get("completed_at")),
        )


@dataclass(frozen=True)
class Job:
    id: int
    name: str
    status: str
    conclusion: str | None
    run_attempt: int | None
    created_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    steps: tuple[Step, ...]
    labels: tuple[str, ...]
    html_url: str | None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> Job:
        if not isinstance(data, Mapping):
            raise ParseError(f"expected a job object, got {type(data).__name__}")
        raw_steps = data.get("steps") or []
        if not isinstance(raw_steps, list):
            raise ParseError("expected 'steps' to be a list")
        steps = tuple(sorted((Step.from_api(s) for s in raw_steps), key=lambda s: s.number))
        labels = data.get("labels") or []
        return cls(
            id=_int(data, "id"),
            name=_str(data, "name"),
            status=_str(data, "status"),
            conclusion=_opt_str(data, "conclusion"),
            run_attempt=_opt_int(data, "run_attempt"),
            created_at=parse_time(data.get("created_at")),
            started_at=parse_time(data.get("started_at")),
            completed_at=parse_time(data.get("completed_at")),
            steps=steps,
            labels=tuple(str(label) for label in labels) if isinstance(labels, list) else (),
            html_url=_opt_str(data, "html_url"),
        )

    @property
    def outcome(self) -> str:
        """``success``, ``failure``, ``skipped``... once finished, else the status."""
        if self.status == "completed" and self.conclusion:
            return self.conclusion
        return self.status


@dataclass(frozen=True)
class ReferencedWorkflow:
    """A reusable workflow the run called, as listed in ``referenced_workflows``."""

    path: str  # "owner/repo/.github/workflows/file.yml@ref"
    sha: str | None
    ref: str | None


@dataclass(frozen=True)
class Run:
    id: int
    owner: str
    repo: str
    name: str
    path: str
    run_number: int
    run_attempt: int
    event: str
    status: str
    conclusion: str | None
    head_sha: str
    head_branch: str | None
    display_title: str
    html_url: str | None
    created_at: datetime | None
    run_started_at: datetime | None
    referenced_workflows: tuple[ReferencedWorkflow, ...]

    @classmethod
    def from_api(cls, data: Mapping[str, Any], owner: str, repo: str) -> Run:
        if not isinstance(data, Mapping):
            raise ParseError(f"expected a run object, got {type(data).__name__}")
        refs = []
        for item in data.get("referenced_workflows") or []:
            if isinstance(item, Mapping) and item.get("path"):
                refs.append(
                    ReferencedWorkflow(
                        path=str(item["path"]),
                        sha=_opt_str(item, "sha"),
                        ref=_opt_str(item, "ref"),
                    )
                )
        return cls(
            id=_int(data, "id"),
            owner=owner,
            repo=repo,
            name=_str(data, "name"),
            path=_str(data, "path"),
            run_number=_opt_int(data, "run_number") or 0,
            run_attempt=_opt_int(data, "run_attempt") or 1,
            event=_str(data, "event"),
            status=_str(data, "status"),
            conclusion=_opt_str(data, "conclusion"),
            head_sha=_str(data, "head_sha"),
            head_branch=_opt_str(data, "head_branch"),
            display_title=_str(data, "display_title"),
            html_url=_opt_str(data, "html_url"),
            created_at=parse_time(data.get("created_at")),
            run_started_at=parse_time(data.get("run_started_at")),
            referenced_workflows=tuple(refs),
        )

    @property
    def started(self) -> datetime | None:
        """When this attempt started: ``run_started_at``, else ``created_at``."""
        return self.run_started_at or self.created_at

    @property
    def outcome(self) -> str:
        if self.status == "completed" and self.conclusion:
            return self.conclusion
        return self.status

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"


def parse_jobs(body: object) -> list[Job]:
    """The jobs from a ``{"total_count": n, "jobs": [...]}`` list response."""
    if not isinstance(body, Mapping) or not isinstance(body.get("jobs"), list):
        raise ParseError("expected a jobs list response with a 'jobs' array")
    return [Job.from_api(item) for item in body["jobs"]]
