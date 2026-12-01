# ci-timeline

[![ci](https://github.com/mohsinaliwork686-rgb/ci-timeline/actions/workflows/ci.yml/badge.svg)](https://github.com/mohsinaliwork686-rgb/ci-timeline/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.12%2B-blue)](https://www.python.org/downloads/)
[![MIT licence](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)

**Find the jobs that decide how long a GitHub Actions run takes, and how much making each one
faster would really save.**

**Result:** on 101 real GitHub Actions runs, in all 65 with jobs in parallel, making the slowest
job take no time at all would have saved less than half of its running time (a median of 9%); in
38 of them the best single change was a whole matrix job, every leg together.
[How it was measured](#what-the-measurements-found)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/timeline-dark.svg">
  <img alt="A timeline of one CI run: six matrix check jobs and an e2e job run side by side, then a deploy job. The critical path, check on Windows with Node 20 and then deploy, is drawn in blue and the rest in grey. A thin line before each bar shows the wait before it started." src="docs/images/timeline-light.svg">
</picture>

*A real run from one of my repositories: 1m 50s, of which the critical path is 1m 43s of
running and 7s of waiting. The slowest job, the Windows check, can lose only 2s before its
sibling decides the run.*

## The problem

A workflow's jobs run in parallel unless one `needs:` another, so a run takes as long as its
longest chain of dependent jobs and nothing else. Speeding up a job off that chain saves no time
at all. People still go for the job that looks slowest, because GitHub shows every job's
duration but not which ones decided the total.

Working it out by hand means lining up every job's timestamps with the `needs:` in the workflow
file at that commit, through matrix names like `check (windows-latest, 20)`. Nobody does that, so
people guess, and on my own CI history the guess was wrong far more often than right: in every
one of 65 runs with parallel jobs, making the slowest job take *no time at all* would have saved
less than half of its running time.

ci-timeline does the lining up for one run. It reads the jobs and steps from the API, rebuilds the
graph from the workflow file at the run's commit (reusable workflows included), names the critical
path, says how much each job on it could save before another one takes over, and draws the run.

## What it does

```console
$ ci-timeline https://github.com/mohsinaliwork686-rgb/evalboard/actions/runs/42821183414
mohsinaliwork686-rgb/evalboard · ci #5 · attempt 1 · success
https://github.com/mohsinaliwork686-rgb/evalboard/actions/runs/42821183414

Total: 1m 50s across 8 jobs

Critical path (1m 43s running of the 1m 50s, plus 7s waiting):
  check (windows-latest, 20)      1m 02s   56% of total   after 2s waiting
  deploy                             41s   37% of total   after 5s waiting

Worth speeding up: deploy, which would end the run up to 41s sooner. Anything off the critical path saves nothing.

If it took no time, the run would end sooner by at most:
  deploy                             41s  all of it
  check (all 6 jobs)                  5s  then e2e decides the run
  check (windows-latest, 20)          2s  then check (windows-latest, 22) decides the run

Biggest steps on the critical path:
  Run npm ci                        21s  in check (windows-latest, 20), saves up to 2s
  ...

Biggest jobs off the critical path:
  check (windows-latest, 22)      1m 00s  2s of slack, not blocking
  e2e                                56s  5s of slack, not blocking
  ...

Written to timeline.svg
```

- **The critical path, from what happened.** From the last job to finish, it walks back through
  the dependency that finished last, the one each job was really waiting for. Every second of the
  wall time lands on the path as *running* or *waiting*, so the numbers add up.
- **What each job would save, as a cap.** The run is replayed with one job taking no time. The
  saving grows one for one until another chain takes over, and it names that chain. The same is
  done for all legs of a matrix job together, which is usually where the real saving is.
- **Slack** for every job off the path: how much slower it could get before it mattered.
- **An SVG timeline**, hand-written with no chart library: one row per job, its steps as segments,
  the critical path in blue, the wait before each job as a thin line. Light, dark, or following
  the viewer. Each bar and step has a hover title.
- **Reads the real cases.** Matrix jobs, `name:` with expressions, reusable workflows (local and
  in other repositories, nested), skipped and failed jobs, jobs still running, re-run attempts,
  and ties. A dynamic workflow with no file falls back to dependencies inferred from timestamps,
  and says so.
- **Kind to the API.** A token from `GH_TOKEN`, `GITHUB_TOKEN` or `gh auth token`. Rate limits are
  handled the way GitHub documents, and everything finished is cached on disk, so drawing the same
  run again costs one request, or none with `--offline`.
- **JSON** with `--json`, a markdown summary with `--summary`, and a pull request comment with
  `--comment PR` that edits its own earlier comment instead of adding another.

## Try it

Needs Python 3.12 or newer.

```sh
pip install "git+https://github.com/mohsinaliwork686-rgb/ci-timeline"
ci-timeline https://github.com/OWNER/REPO/actions/runs/RUN_ID
ci-timeline --repo OWNER/REPO --latest --workflow ci.yml --branch main
```

Public repositories work without a token at 60 requests an hour; a token raises that to 5,000. If
you are signed in to more than one account with `gh`, pick one:
`GH_TOKEN=$(gh auth token --user you) ci-timeline ...`. It only ever reads, except for
`--comment`.

In a workflow, as the last job:

```yaml
  timeline:
    needs: [lint, test]
    runs-on: ubuntu-latest
    permissions:
      contents: read
      actions: read
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-python@v7
        with:
          python-version: "3.12"
      - uses: mohsinaliwork686-rgb/ci-timeline@main
```

It writes the report to the job summary. With `comment: "true"` and `pull-requests: write`, it
also comments on the pull request, editing the same comment on every push. This repository's own
CI runs it that way, on itself.

## What the measurements found

I ran it on every completed run in twelve of my public repositories, 101 runs, read-only. The
method, all the numbers and the timelines are in [eval/README.md](eval/README.md).

**The obvious guess is usually wrong.** 36 runs are straight chains, where the longest job is the
answer and the tool agrees. In the other 65, with jobs in parallel:

| | runs |
|---|--:|
| Making the longest-running job instant would save less than half of its running time | 65 of 65 |
| ... and would save nothing at all (it wasn't on the critical path, or it tied) | 11 of 65 |
| The longest-running job was the single best thing to speed up | 17 of 65 |
| The best single change was a whole matrix job, every leg together | 38 of 65 |

The median saving from making the longest job instant was 9% of its running time. Where a whole
matrix job was the best change, it would have saved a median of 40s, against 5s for its slowest
leg alone: the legs finish within seconds of each other, so what pays is the step they all share.

**Some runs are mostly waiting.** The critical path was a median of 94% running. But my rotadesk
run #10 took 6m 05s because its macOS job waited 5m 04s for a runner, then ran for 1m 01s; the
other four jobs had finished four minutes earlier. And when one change was pushed to eleven of
these repositories within a minute, the median wait on those runs' critical paths was 82s,
against 6s for every other run.

![The rotadesk run: four jobs finish in about a minute and a half; the macOS build's bar starts
after five minutes of waiting, drawn as a long thin line, and runs for one minute](eval/results/rotadesk-10.svg)

| Run | Wall | Critical path | Worth speeding up | The longest job, made instant |
|---|--:|---|---|---|
| evalboard #5 | 1m 50s | check (windows-latest, 20) → deploy | `deploy`, up to 41s | saves 2s of its 1m 02s |
| hookline #3 | 1m 44s | build and test (ubuntu-latest) | all 3 `build` jobs, up to 1m 39s | saves 30s of its 1m 42s |
| grounded #6 | 45s | test (3.12), tied with test (3.14) | all 3 `test` jobs, up to 3s | saves nothing: a tie |
| rotadesk #10 | 6m 05s | build and test (macos-latest) | nothing: 5m 04s was a runner queue | saves nothing: 4m 28s of slack |

## What broke

- **A re-run hides which jobs it really ran.** On an evalboard run where only `deploy` was re-run,
  GitHub listed the seven other jobs under the new attempt number, with a new `created_at` but
  their start and finish times from the first attempt. Going by the attempt number, they looked
  re-run. So a job that finished before the attempt started counts as carried over, which no job
  of the attempt itself can do, and a test on that recorded run checks two of its attempts.
- **A finished run still changes.** The plan cached a run once it had completed, because a
  completed run never changes. A re-run changes it. So the run itself is fetched again on every
  use, one request, while its attempts, their jobs and the workflow files stay cached; `--offline`
  reads only the cache.
- **One push to eleven repositories made the runs queue.** At 09:53 UTC on 29 November a README
  change went to eleven of the measured repositories within a minute. In the 11 runs that started
  then, the critical path's median wait was 82s, against 6s for every other run, and 6 of them
  spent more time waiting than running. The timestamps show the queue but not its cause: the
  account's limit on jobs running at once is my reading, not something the API reports.
  `measure.py` reports that minute's runs on their own.
- **The wait was drawn where nobody could see it.** The plan drew the wait before each job as a
  light grey wash. It sat too close to the gridlines to see, in dark mode especially, so the wait
  is a thin line now.

## What it doesn't promise

- **GitHub Actions only.** It reads runs; it doesn't change workflows, caches or runners, and it
  isn't a hosted service.
- **"Saves at most" is a bound.** The replay keeps each job's wait as it was. A faster job might
  in reality be picked up sooner or later by a runner.
- **The job names are matched by rules GitHub doesn't document.** They were checked against real
  runs, including a public 45-job CPython run that calls reusable workflows, where every job
  matched. A job that matches nothing is reported and treated as independent.
- **Whole seconds.** The API's timestamps are whole seconds, so ties happen and a second's
  difference is noise.
- **Job-level graph.** Steps are shown and ranked, but steps run in order inside a job, so there is
  no graph below the job. Logs are never read.
- **Measured on small builds.** My runs take a minute or two, so the savings above are seconds.
  The proportions carry over; the sizes don't.

## How it works

```
  run URL --> the run (attempt) --> its jobs and steps --> the workflow file at the run's commit
                                                         (and any reusable workflows it calls)
                         all cached on disk once finished
                                      |
                                      v
      each YAML job becomes a name pattern: "check" also matches "check (windows-latest, 20)",
      "Tests" matches "Tests / unit tests" from a reusable workflow
                                      |
                                      v
      each API job finds its YAML job, so it knows which jobs it waited for
                                      |
                                      v
      critical path: back from the last job to finish, through the dependency that finished last
                                      |
                                      v
      replay with one job (or a whole matrix) taking no time: how much sooner, and who takes over
                                      |
                                      v
                  text, JSON, an SVG timeline, a summary or a PR comment
```

| Module | What it does |
|---|---|
| `fetch.py` | The API client: paging by the `link` header, rate limits, retries, the token |
| `cache.py` | The on-disk cache: paths that mirror the API, bodies only, never headers |
| `model.py` | Runs, jobs and steps with timezone-aware timestamps |
| `workflow.py` | Workflow YAML into job specs: `needs:`, name patterns, reusable workflows |
| `graph.py` | Matching, the critical path, the replay, slack. Pure |
| `render.py` | The SVG. Pure: the same input gives the same bytes |
| `report.py`, `comment.py` | Text and JSON; the markdown comment, edited in place |

A re-run is analysed as its own attempt. GitHub lists the jobs it didn't re-run with the new
attempt number but their old times, so a job that finished before the attempt started counts as
carried over.

## Development

```sh
pip install -e ".[dev]"
ruff check . && ruff format --check . && mypy && pytest
```

157 tests, none of which touch the network:

- **The critical path and savings** on hand-built graphs: a straight line, the diamond from the
  problem above, fully parallel jobs, a single job, ties, matrix legs, skipped and failed jobs, a
  re-run, a job still running, a job that finished before it started (a cancelled job really
  did), missing timestamps, and offsets other than UTC.
- **Real runs** from recorded API responses: a matrix then deploy, a failed run, a real tie, a
  cancelled attempt and its re-run, and a "re-run failed jobs" attempt.
- **Workflow files:** `needs:` as a string and a list, matrix and expression names, local, remote,
  nested and unreadable reusable workflows, and YAML that PyYAML's default loader would misread.
- **The client:** paging, both kinds of rate limit, retries, the cache keeping no headers.
- **The SVG** parses as XML, escapes names from the API, and matches its snapshots.
- **The command and the comment** end to end, against fake GitHub responses.

The recorded responses in `tests/fixtures/api/` are marked as recorded, are bodies only, and come
from public runs in my own repositories; `tests/fixtures/record.py` made them through the same
cache the command uses. Hand-written responses in the documented shapes cover what real history
doesn't have. CI runs lint and types, the tests on Python 3.12, 3.13 and 3.14, and the Action on
its own run.

The plan, written before the code, is in [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).
Built on 29 November 2026.

## Licence

MIT
