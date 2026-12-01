# ci-timeline: implementation plan

Written on Sunday 29 November 2026, before any code. Built on 29 November.

> Your CI takes 14 minutes. This tells you which 9 of them are the critical path.

## 1. Problem

A GitHub Actions workflow runs its jobs in parallel unless one `needs:` another. The run takes as
long as its longest chain of dependent jobs, and nothing else. Making a job off that chain faster
saves no time at all, yet that is where people usually look: at the job that feels slow, or the
one with the biggest number in the list.

GitHub shows every job's duration, but not which ones decided the total. Working it out by hand
means reading timestamps for every job, the `needs:` in the workflow file, and matching the two up
through matrix names like `test (ubuntu-latest, 3.12)`. Nobody does that, so people guess.

ci-timeline does it for one run: it reads the jobs and steps from the API, rebuilds the graph from
the workflow file at that commit, names the critical path, says how much each job on it could save
if it were faster, and draws the run as a timeline.

## 2. What version one does not have

- **GitHub Actions only.** No other CI.
- **It fixes nothing.** It reports; it does not change workflows, caches or runners.
- **Not a hosted service.** A command-line tool, plus a small composite Action that runs it.
- **One run at a time.** History across runs is the eval's job (section 9), not the tool's.
- **No logs.** Timings come from the jobs API. Log files are never downloaded.
- **No job outputs or `if:` evaluation.** It reads what happened from timestamps, it does not
  predict what would have run.

## 3. What it does

```
  --repo owner/name --run 12345 (or a run URL)
        |
        v
  GET the run (attempt), its jobs with their steps, and the workflow file at the run's commit
  (plus any reusable workflows it calls)            <- all cached on disk once finished
        |
        v
  workflow file -> one spec per job: its display-name pattern and the jobs it needs
        |
        v
  match each API job to its spec ("test (3.12)" -> test), so each job knows its predecessors
        |
        v
  critical path: walk back from the last job to finish, always through the predecessor that
  finished last (the one it was actually waiting for)
        |
        v
  what-if: replay the run with one job set to zero, to see how much the build would really save
        |
        v
  text report, JSON, an SVG timeline, and optionally a pull request comment that is edited, not
  duplicated
```

## 4. Decisions

### 4a. Cache the API responses to local files (the roadmap's decision)

Rendering will be iterated on dozens of times, and each iteration should not wait for the
network or spend rate limit. So every response describing something finished is written to disk
as JSON and read back from there next time:

- **What is cached:** a run or run attempt whose `status` is `completed`, the full job list of a
  completed attempt, and a file's contents at a 40-character commit SHA. These never change.
- **What is not:** anything still running, and lists of runs (they grow).
- **Where:** `$XDG_CACHE_HOME/ci-timeline`, or `~/.cache/ci-timeline`, or `--cache-dir`. The path
  under it mirrors the API path, so `repos/o/r/actions/runs/1/attempts/1/jobs.json` is readable
  and a fixture can be found by eye. Path segments are checked so nothing can write outside it.
- **What a file holds:** the URL path, the status code, and the body. Paged lists are stored
  assembled, in the documented `{"total_count", "jobs"}` shape. **No request or response headers
  are stored, so no token can end up in a file.** The run's `actor`, `triggering_actor`,
  `head_commit` (it carries commit author emails), `repository` and `head_repository` objects are
  dropped before writing, because nothing reads them and a shared cache should not leak them.
- **Escape hatch:** `--refresh` ignores and rewrites the cache; `--no-cache` skips it.

*(29 November, while building: a run that is re-run changes, even after it completed, so the run
itself is fetched again on every use, one request. Its attempts, their jobs and the files never
change, and stay cached. `--offline` reads only the cache, for iterating on the drawing and for
the tests.)*

That same cache is the test fixtures. A recorded file is copied into `tests/fixtures/api/` with a
`"recorded"` note saying where it came from; hand-written files for cases real history doesn't have
(a skipped job, a reusable workflow, a job still running) carry `"hand-written"` instead. Tests
point the client at that folder with a transport that fails on any request, so **no test touches
the network**.

### 4b. The critical path is read from what happened, not recomputed from durations

Two definitions are possible. The textbook one sums job durations along the longest chain. The
observed one walks back from the last job to finish, at each step through the predecessor that
finished last. They differ by queueing: a job waits for its dependencies, then for GitHub to
create it, then for a runner. The observed path accounts for every second of the run's wall time,
split into *running* (steps executing) and *waiting* (everything else), so the numbers add up and
the report can say where the waiting was.

- **Wall time** is from the attempt's `run_started_at` to the last job's `completed_at`.
- **Ties** (two predecessors finishing in the same second, which happens with whole-second
  timestamps) are broken by longer running time, then name, so output is stable, and the report
  names the job it tied with.

### 4c. "Would making it faster help?" is a replay, not a guess

For each job on the critical path, the run is replayed with that job taking no time: every job
keeps the wait it had after its dependencies finished, and starts when they do. The saving is how
much earlier the replayed run ends. Because the saving is 1:1 until another chain takes over,
this one number is also the cap: "up to 5s, then `check (windows-latest, 22)` is the critical
path". The same replay is done for all legs of a matrix job together, since one slow shared step
(an `npm ci`) usually slows every leg. Every job also gets its slack: how much slower it could be
before the build got longer.

### 4d. Matching API jobs to the workflow file

The jobs API returns display names, not the YAML job ids. The rules, checked against real runs:

- a job's name is its `name:` with any `${{ }}` filled in, or its id when there is no `name:`;
- a matrix job adds ` (value, value)` unless its name already uses the matrix;
- a job that calls a reusable workflow shows as `caller / called`, nested once per level, and
  shows as just `caller` when it was skipped;
- whitespace is collapsed and trimmed.

Each spec becomes a regular expression: literal text escaped, each `${{ }}` matching anything,
whitespace loose, and an optional matrix suffix when the job has a `strategy`. The most specific
match wins (most literal characters). The YAML is read with PyYAML's `BaseLoader`, so every scalar
stays a string: `on:` is not turned into `true`, and `3.10` is not turned into `3.1`.

**Reusable workflows are supported:** `./.github/workflows/x.yml` and `$/...` are fetched at the
run's commit, and `owner/repo/.github/workflows/x.yml@ref` at the SHA listed in the run's
`referenced_workflows`, up to GitHub's limit of ten levels. A called job with no `needs:` inside the
called workflow inherits the caller's; a job that needs the caller waits for all its jobs.

**When the workflow file can't be read** (a dynamic workflow like Dependabot's, a deleted file, a
404), dependencies are inferred from timestamps: a job created more than a few seconds into the run
is taken to wait for the jobs that finished in the two seconds before it was created. The report
says the graph was inferred. API jobs that match no spec are kept as independent jobs, with a
warning.

### 4e. Re-runs, failures and missing timestamps

- **Attempts:** the latest attempt by default, `--attempt N` for another, read from
  `/attempts/{n}` and `/attempts/{n}/jobs`. A job carried over from an earlier attempt counts as
  done when the attempt started.
- **Failed and cancelled jobs** keep their real timings and are marked; their dependents are
  skipped by GitHub, and skipped jobs take no time.
- **Missing or odd timestamps:** a job still running ends "now" (passed in, so tests are fixed in
  time) and is marked as running; a job not started yet has no bar; a `completed_at` earlier than
  `started_at` (a cancelled job really does this) is clamped to zero length; steps without times
  are left out of the drawing but kept in the data.

### 4f. Rendering: a hand-written SVG timeline

One row per job, time across, each job's steps as segments of its bar, the waiting before it as a
light wash. It is an emphasis chart: the critical path in one accent colour, everything else grey,
so the one thing that matters is the one thing that's coloured. A failed job gets a status mark
and label, never colour alone. Every bar and step has a hover title. Job names are escaped, since
they come from the API. Light, dark, or `auto` (follows the viewer). Output is deterministic:
the same input gives the same bytes, checked by a snapshot test. No chart library.

*(29 November, while building: the waiting is drawn as a thin line, not a wash. A grey wash was
too close to the gridlines to see, in dark mode especially.)*

### 4g. Auth and rate limits

- **Token:** `GH_TOKEN`, then `GITHUB_TOKEN`, then `gh auth token`. Without one, it still works on
  public repos at 60 requests an hour, and says so.
- **Rate limits,** following GitHub's guidance: on a 403 or 429 with `x-ratelimit-remaining: 0`,
  wait until `x-ratelimit-reset` if that is within `--max-wait` (default 60 seconds), otherwise stop
  with a message saying when to retry. On a secondary limit, wait `retry-after`, or a minute, with
  exponential backoff and a cap on retries. Server errors and dropped connections are retried a
  few times. Never more than one request at a time.
- **Paging:** `per_page=100`, following the `link` header's `next` URL as given.
- **Version:** `X-GitHub-Api-Version: 2026-03-10`; none of its breaking changes touch these
  endpoints.

### 4h. The pull request comment and the Action

`--comment PR` posts the report as a comment, finding its own earlier comment by a hidden marker
and editing it, so a busy pull request gets one comment, not one per push. The SVG can't be
attached to a comment through the API, so the comment is text: the critical path as a table, and
the savings. A composite `action.yml` installs the tool and runs it on the current run; this
repo's own CI runs it as its last job.

## 5. Data model

| Type | What it holds |
|---|---|
| `Run` | id, repo, workflow name and path, run number, attempt, event, status, conclusion, head SHA, `run_started_at`, referenced workflows |
| `Job` | id, name, status, conclusion, attempt, created/started/completed times, labels, steps |
| `Step` | number, name, status, conclusion, started/completed times |
| `JobSpec` | key (YAML ids joined by `/`), name pattern, the keys it needs |
| `Analysis` | wall time, one node per job (times relative to the run start, predecessors, slack), the critical path with waiting and running per job, the savings, warnings |

All times are timezone-aware UTC `datetime`s once parsed; `Z` and `+05:00` offsets are accepted.

## 6. Modules

| Module | Job |
|---|---|
| `fetch.py` | API client with paging, rate-limit handling and retries; the token lookup |
| `cache.py` | The on-disk cache: safe paths, what's kept, what's dropped |
| `model.py` | Run, Job and Step with parsed timestamps |
| `workflow.py` | Parse workflow YAML into job specs; reusable workflows; name patterns. Pure, with the loader passed in |
| `graph.py` | Match jobs to specs, build the DAG, the critical path, the replay, slack. Pure |
| `render.py` | The SVG timeline. Pure: data in, string out |
| `report.py` | Text and JSON reports |
| `comment.py` | The pull request comment: markdown, then find-and-edit or create |
| `cli.py` | Arguments, wiring, exit codes |

## 7. Test plan

| Area | Must work | Must not happen |
|---|---|---|
| Critical path | a straight line, a diamond, fully parallel jobs, a single job, ties, matrix legs, a skipped job, a failed job, a re-run attempt, a job still running, missing timestamps | a path whose waiting and running don't add up to the wall time |
| Savings | 1:1 up to the next chain, then capped; zero for a tie and for jobs off the path | a saving bigger than the job's own running time |
| Workflow YAML | `needs:` as a string and a list, no `needs:`, matrix names, `name:` with expressions, reusable workflows local and remote, nested, skipped callers | `on:` read as a boolean, `3.10` read as `3.1` |
| Timestamps | `Z`, offsets, fractional seconds, `null`, completed before started | a naive datetime |
| Fetching | paging assembles every page; a primary rate limit waits for the reset or stops with a message; a secondary limit backs off; a 5xx is retried | a test that touches the network; a header in a cache file |
| Cache | finished things written, running ones not; unsafe paths refused | a token in any file |
| Rendering | valid SVG (parsed as XML), escaped names, the same bytes for the same input (snapshot) | text overflowing its bar |
| CLI | a run from recorded fixtures prints the report and writes the SVG; bad input gives a clear error and exit code | a traceback for a missing run |
| Comment | edits its own earlier comment, creates one if there is none | a second comment on the same pull request |

Fixtures are recorded from public runs in my own repositories, plus hand-written ones in the
documented shapes for what real history doesn't contain.

## 8. Build order (one day)

1. This plan.
2. Skeleton and CI: pyproject, ruff, mypy strict, pytest, the workflow.
3. Fetching: model, cache, client, recorded fixtures.
4. The DAG and critical path: workflow parsing, matching, the path, the replay.
5. Rendering: the SVG, then look at it.
6. The CLI: report, JSON, comment, the Action.
7. The eval on real history.
8. The README with the measured numbers and a timeline image.

## 9. The measurement

Run it on the real CI history of my public repositories (hookline, rotadesk, grounded, redflag,
llm-router, semcache and the rest), read-only. For a few runs worth looking at, report the
critical path, its share of the wall time, and which job, if made faster, would actually shorten
the build, and by how much at most. Across all runs, report how often the job with the longest
running time is *not* the one that decides the build, since that is the guess this tool exists
to correct. Numbers and a rendered timeline go in the README and `eval/`.

## 10. Risks

| Risk | What I'll do |
|---|---|
| The display-name rules are not documented | Check them against real runs, keep a fallback for jobs that match nothing, and warn |
| My own workflows are small, so the eval numbers are seconds, not minutes | Say so; the method is the same, and the eval script runs on any public repo |
| Whole-second timestamps make ties common | Break them deterministically and name the tie in the report |
| One day for the full scope | The non-goals above; the Action is the first thing to shrink |
