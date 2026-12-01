"""ci-timeline: the critical path of one GitHub Actions run, as text, JSON and an SVG."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

import httpx

from ci_timeline import __version__
from ci_timeline.cache import Cache, default_cache_dir
from ci_timeline.comment import markdown, upsert_comment
from ci_timeline.fetch import GitHub, GitHubError, NotFound, check_name, find_token
from ci_timeline.graph import Analysis, analyse
from ci_timeline.model import Job, ParseError, Run
from ci_timeline.render import THEMES, render_svg
from ci_timeline.report import json_report, text_report
from ci_timeline.workflow import (
    JobSpec,
    Source,
    WorkflowError,
    build_specs,
    parse_workflow,
)

RUN_URL = re.compile(
    r"^https://github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/actions/runs/(?P<run>\d+)"
    r"(?:/attempts/(?P<attempt>\d+))?/?(?:[?#].*)?$"
)


class UsageError(Exception):
    pass


@dataclass(frozen=True)
class Collected:
    run: Run
    jobs: list[Job]
    specs: list[JobSpec] | None
    warnings: list[str]


def load_specs(github: GitHub, run: Run) -> tuple[list[JobSpec] | None, list[str]]:
    """The run's workflow file at its commit, with reusable workflows, as job specs."""
    path = run.path.split("@", 1)[0]
    if not path.startswith(".github/workflows/"):
        return None, [f"{run.path!r} is not a workflow file in the repository"]
    try:
        text = github.file_at(run.owner, run.repo, path, run.head_sha)
    except GitHubError as exc:
        return None, [f"couldn't read {path}: {exc}"]
    if text is None:
        return None, [f"{path} wasn't found at {run.head_sha[:7]}"]
    try:
        workflow = parse_workflow(text)
    except WorkflowError as exc:
        return None, [f"{path}: {exc}"]

    referenced = {}
    for ref in run.referenced_workflows:
        location = ref.path.split("@", 1)[0].lower()
        if ref.sha:
            referenced[location] = ref.sha

    def read_file(source: Source) -> str | None:
        try:
            return github.file_at(source.owner, source.repo, source.path, source.ref)
        except GitHubError:
            return None

    top = Source(run.owner, run.repo, run.head_sha, path)
    result = build_specs(workflow, top, read_file, referenced)
    return result.specs, result.warnings


def collect(
    github: GitHub, owner: str, repo: str, run_id: int, attempt: int | None = None
) -> Collected:
    run = github.run(owner, repo, run_id)
    if attempt is not None and attempt != run.run_attempt:
        if attempt < 1 or attempt > run.run_attempt:
            raise UsageError(f"run {run_id} has attempts 1 to {run.run_attempt}, not {attempt}")
        run = github.run(owner, repo, run_id, attempt)
    jobs = github.jobs(owner, repo, run.id, run.run_attempt)
    specs, warnings = load_specs(github, run)
    return Collected(run, jobs, specs, warnings)


def analyse_collected(collected: Collected, now: datetime | None = None) -> Analysis:
    if now is None and collected.run.status != "completed":
        now = datetime.now(UTC)
    return analyse(
        collected.run, collected.jobs, collected.specs, now, extra_warnings=collected.warnings
    )


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ci-timeline",
        description=(
            "Find the critical path of a GitHub Actions run: which jobs decided how long it "
            "took, and how much making each one faster would really save."
        ),
    )
    parser.add_argument("url", nargs="?", help="a run URL: https://github.com/o/r/actions/runs/N")
    parser.add_argument("--repo", help="owner/name")
    parser.add_argument("--run", type=int, help="the run id")
    parser.add_argument("--attempt", type=int, help="which attempt (default: the latest)")
    parser.add_argument(
        "--latest", action="store_true", help="the newest completed run (with --repo)"
    )
    parser.add_argument("--workflow", help="with --latest: a workflow file name, like ci.yml")
    parser.add_argument("--branch", help="with --latest: only runs on this branch")
    parser.add_argument("--svg", default="timeline.svg", help="where to write the timeline")
    parser.add_argument("--no-svg", action="store_true", help="don't write the timeline")
    parser.add_argument("--theme", choices=THEMES, default="auto", help="the SVG's colours")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--summary", help="append the markdown report to this file")
    parser.add_argument("--comment", type=int, metavar="PR", help="comment on this pull request")
    parser.add_argument("--cache-dir", type=Path, help="where to cache API responses")
    parser.add_argument("--no-cache", action="store_true", help="don't read or write the cache")
    parser.add_argument("--refresh", action="store_true", help="fetch again, then cache")
    parser.add_argument(
        "--offline", action="store_true", help="use only the cache; make no requests"
    )
    parser.add_argument(
        "--max-wait",
        type=float,
        default=60.0,
        help="longest wait for a rate limit, in seconds (default 60)",
    )
    parser.add_argument("--version", action="version", version=f"ci-timeline {__version__}")
    return parser.parse_args(argv)


def resolve_target(args: argparse.Namespace) -> tuple[str, str, int | None, int | None]:
    attempt = args.attempt
    if args.url:
        match = RUN_URL.match(args.url)
        if not match:
            raise UsageError(f"not a run URL: {args.url}")
        owner, repo, run_id = match["owner"], match["repo"], int(match["run"])
        if match["attempt"] and attempt is None:
            attempt = int(match["attempt"])
    elif args.repo:
        owner, _, repo = args.repo.partition("/")
        run_id = args.run
        if run_id is None and not args.latest:
            raise UsageError("give --run ID or --latest with --repo")
    else:
        raise UsageError("give a run URL, or --repo owner/name with --run ID or --latest")
    try:
        check_name(owner, "owner")
        check_name(repo, "repository")
    except ValueError as exc:
        raise UsageError(str(exc)) from exc
    return owner, repo, run_id, attempt


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    now: datetime | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    token_finder: Callable[[], tuple[str | None, str]] = find_token,
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr

    def log(message: str) -> None:
        print(message, file=err)

    args = parse_args(argv)
    try:
        owner, repo, run_id, attempt = resolve_target(args)
    except UsageError as exc:
        log(f"ci-timeline: {exc}")
        return 2

    token, source = token_finder()
    if token is None:
        log("ci-timeline: no token found (GH_TOKEN, GITHUB_TOKEN or gh); 60 requests an hour")
    if args.comment is not None and token is None:
        log("ci-timeline: --comment needs a token")
        return 2
    cache = None
    if not args.no_cache:
        cache = Cache(args.cache_dir or default_cache_dir(), read=not args.refresh)
    if args.offline and cache is None:
        log("ci-timeline: --offline needs the cache")
        return 2
    with GitHub(
        token,
        cache=cache,
        transport=transport,
        max_wait=args.max_wait,
        log=log,
        offline=args.offline,
    ) as gh:
        try:
            if run_id is None:
                found = gh.runs(owner, repo, workflow=args.workflow, branch=args.branch, limit=1)
                if not found:
                    log(f"ci-timeline: no completed runs found in {owner}/{repo}")
                    return 1
                run_id = int(found[0]["id"])
            collected = collect(gh, owner, repo, run_id, attempt)
            analysis = analyse_collected(collected, now)
            if args.comment is not None:
                action, _ = upsert_comment(gh, owner, repo, args.comment, markdown(analysis))
                log(f"ci-timeline: {action} the comment on #{args.comment}")
        except UsageError as exc:
            log(f"ci-timeline: {exc}")
            return 2
        except NotFound:
            log(f"ci-timeline: run {run_id} wasn't found in {owner}/{repo} (or it's private)")
            return 1
        except (GitHubError, ParseError) as exc:
            log(f"ci-timeline: {exc}")
            return 1

    svg_path = None
    if not args.no_svg:
        svg_path = args.svg
        Path(svg_path).write_text(render_svg(analysis, args.theme), encoding="utf-8")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as summary:
            summary.write(markdown(analysis) + "\n")
    if args.json:
        out.write(json.dumps(json_report(analysis), indent=2) + "\n")
    else:
        out.write(text_report(analysis, svg_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
