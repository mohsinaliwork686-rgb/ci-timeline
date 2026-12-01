"""Record real runs into tests/fixtures/api, through the same cache the command uses.

    GH_TOKEN=... python tests/fixtures/record.py owner/repo:RUN[:ATTEMPT] ...

Each run, the attempt (or every attempt up to the latest), its jobs, and the workflow file at
the run's commit are written as cache files. Bodies only: no headers, so no token, and the
run's people and repository objects are dropped (see ci_timeline.cache). Only read calls are
made, and only finished runs end up on disk.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from ci_timeline.cache import Cache
from ci_timeline.fetch import GitHub

ROOT = Path(__file__).parent / "api"


def record(github: GitHub, target: str) -> None:
    slug, _, rest = target.partition(":")
    owner, repo = slug.split("/")
    run_id, _, attempt_text = rest.partition(":")
    run = github.run(owner, repo, int(run_id))
    attempts = [int(attempt_text)] if attempt_text else list(range(1, run.run_attempt + 1))
    for attempt in attempts:
        github.run(owner, repo, run.id, attempt)
        jobs = github.jobs(owner, repo, run.id, attempt)
        print(f"{slug} run {run.id} attempt {attempt}: {len(jobs)} jobs")
    text = github.file_at(owner, repo, run.path, run.head_sha)
    print(f"  {run.path} at {run.head_sha[:7]}: {'found' if text else 'missing'}")


def main() -> None:
    token = os.environ.get("GH_TOKEN")
    if not token:
        sys.exit("set GH_TOKEN")
    with GitHub(token, cache=Cache(ROOT, read=False), log=print) as github:
        for target in sys.argv[1:]:
            record(github, target)


if __name__ == "__main__":
    main()
