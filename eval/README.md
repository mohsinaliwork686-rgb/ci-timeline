# What ci-timeline found in real CI history

Every completed GitHub Actions run in twelve of my public repositories, created before 10:00 UTC
on 29 November 2026: 101 runs, each analysed at its latest attempt. Read-only: runs, jobs and
workflow files, through the REST API. `measure.py` reproduces it:

```sh
GH_TOKEN=$(gh auth token) python eval/measure.py
```

It writes `results/runs.json` (one row per run), `results/summary.json`, and the timelines in
`results/`. With an empty cache it makes 322 requests; after that about 120, because only the run
objects are read again (a re-run changes them) and everything else comes from `.cache/`. A run
from an empty cache gives the same summary.

All 101 runs matched their workflow files with no warnings: every job was placed in the graph from
its `needs:`, none was inferred.

## The obvious guess is usually wrong

When a build is slow, the job people look at is the one with the longest running time. For each
run, the analysis replays it with that job taking no time at all, and measures how much sooner
the run would have ended. That is the most speeding it up could ever buy.

36 of the runs are straight chains (my site's `test` then `deploy`, and one re-run where only
`deploy` ran). There the longest job is the answer, and the tool says so. The other 65 had jobs
running in parallel, and in those:

| | runs |
|---|--:|
| Making the longest-running job instant would save **less than half** of its running time | **65 of 65** |
| ... and would save **nothing at all** (it wasn't on the critical path, or it tied) | 11 of 65 |
| The longest-running job was the single best thing to speed up | 17 of 65 |
| The best single change was a **whole matrix job**, every leg together | 38 of 65 |

The median saving from making the longest job instant was **9% of its running time**. Where a
whole matrix job was the best change, speeding up all its legs together would have saved a
median of **40s** (39.5), against **5s** for its slowest leg alone. A matrix's legs run side by
side and finish within seconds of each other, so making one leg faster just hands the critical
path to the next. What pays is the step every leg shares: the `npm ci`, the `dotnet restore`, the
setup.

## Some of the time is not running at all

The critical path's running time was a median of **94%** of the wall time; the rest is waiting:
for GitHub to start a job once its dependencies finish, and for a runner. In 8 runs the waiting
was more than the running, and no amount of making jobs faster would have helped them:

- **rotadesk #10** took 6m 05s. Its macOS job waited 5m 04s for a runner, then ran for 1m 01s.
  The four other jobs had all finished 4 minutes earlier.
- **A push burst.** At 09:53 UTC on 29 November a README change went to eleven of these
  repositories within a minute. In the 11 runs that started then (a twelfth was later re-run, and
  is counted at its re-run), the median wait on the critical path was **82s**, against **6s** for
  every other run, and 6 of the 11 spent more time waiting than running. The longest waited 2m 31s. The timestamps show the queueing (a job created at the
  start and started a minute or two later); the likely cause, the account's limit on jobs running
  at once, is my reading and isn't something the API reports.
- **promptlint #1**: one test job queued 1m 25s for a runner, then ran for 15s.

## Five runs in detail

| Run | Wall | Critical path | Running | Worth speeding up | Longest job, made instant |
|---|--:|---|--:|---|---|
| [evalboard #5](results/evalboard-5.svg) | 1m 50s | check (windows-latest, 20) → deploy | 94% | `deploy`: up to 41s | saves 2s of its 1m 02s, then its sibling `check (windows-latest, 22)` decides |
| hookline #3 | 1m 44s | build and test (ubuntu-latest) | 98% | all 3 `build` jobs: up to 1m 39s | saves 30s of its 1m 42s, then the Windows leg decides |
| [grounded #6](results/grounded-6.svg) | 45s | test (3.12), tied with test (3.14) | 93% | all 3 `test` jobs: up to 3s | saves 0s: the other leg finished in the same second |
| [rotadesk #10](results/rotadesk-10.svg) | 6m 05s | build and test (macos-latest) | 17% | nothing: 5m 04s was waiting for a runner | `build and test (windows-latest)`, 1m 34s: saves 0s, it had 4m 28s of slack |
| [contextlab #4](results/contextlab-4.svg) | 3m 16s | check (macos-latest, 20) → deploy | 47% | nothing much: 1m 44s was waiting | saves 0s |

And one that isn't about speed: **my site's run #28, attempt 1** was cancelled after 8m 41s, and
the timeline shows where the time went: one step, "Make sure Chrome is present", ran for 8m 24s
([timeline](results/mohsinaliwork686-rgb.github.io-28-attempt1.svg)). The re-run took 2m 04s.

## How "saves at most" is worked out

The critical path is read from what happened: from the last job to finish, back through the
dependency that finished last, each time. Every job keeps the wait it had after its dependencies
finished, and the run is replayed with one job (or every job of one matrix) taking no time. The
saving is how much earlier the replay ends. It grows one for one with the time taken off, until
another chain of jobs becomes the longest, so the number is also the cap: speeding the job up by
less than that saves exactly what you took off; by more saves nothing extra.

## What these numbers don't show

- **Small builds.** The median run here is 1m 44s and the longest 6m 05s, so the savings are
  seconds. The proportions, not the sizes, are what carry over, and `measure.py --owner you repo`
  runs the same thing on any public repository.
- **One person's workflows.** Twelve repositories in the same style, most with a test matrix
  across three systems. A repository with long build-then-test chains would look different.
- **The replay holds each job's wait fixed.** In reality a faster job might be picked up by a
  runner sooner or later; the saving is a bound, not a promise.
- **Whole-second timestamps.** Differences of a second or two are noise, and ties are real: one
  run here ended on a tie.
- **The latest attempt only.** A re-run is analysed as its own attempt; the carried-over jobs
  count as done when it started.
