"""The job graph of one run, its critical path, and what making a job faster would save.

Pure logic: a run, its jobs and the workflow's specs in, an ``Analysis`` out. Times are
seconds from the attempt's start.

The critical path is read from what happened: from the last job to finish, walk back through
the dependency that finished last, which is the one each job was really waiting for. Every
second of the wall time then lands on the path, as *running* (the job's steps) or *waiting*
(for its dependencies to be noticed, for a runner, for GitHub to start it).

The savings come from a replay: each job keeps the wait it had after its dependencies
finished, and the run is replayed with one job (or every leg of a matrix job) taking no time.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from ci_timeline.model import Job, Run
from ci_timeline.workflow import JobSpec, match_spec

# Without a workflow file, a job created this long after the run started is taken to wait for
# the jobs that finished in the INFER_WINDOW seconds before it was created.
INFER_AFTER = 2.0
INFER_WINDOW = 2.0


@dataclass(frozen=True)
class Node:
    job: Job
    spec: str | None
    preds: tuple[int, ...]
    ready: float | None  # created
    start: float | None
    end: float | None
    state: str  # success, failure, cancelled, skipped, running, queued, carried over...
    running: bool  # still going: end is "now"
    carried: bool  # finished in an earlier attempt

    @property
    def id(self) -> int:
        return self.job.id

    @property
    def name(self) -> str:
        return self.job.name

    @property
    def run_time(self) -> float:
        if self.start is None or self.end is None:
            return 0.0
        return self.end - self.start

    @property
    def queued_time(self) -> float:
        if self.ready is None or self.start is None:
            return 0.0
        return max(self.start - self.ready, 0.0)


@dataclass(frozen=True)
class PathStep:
    job_id: int
    name: str
    wait: float  # from the previous job on the path finishing (or the run starting) to this start
    run: float
    tied_with: tuple[str, ...]  # other dependencies that finished in the same second


@dataclass(frozen=True)
class Saving:
    label: str
    job_ids: tuple[int, ...]
    run: float  # the running time taken away in the replay
    saves: float  # how much earlier the replayed run ends
    then: str | None  # the job that becomes the bottleneck, if one does


@dataclass(frozen=True)
class StepSink:
    job_id: int
    job: str
    step: str
    duration: float
    saves: float


@dataclass(frozen=True)
class Analysis:
    run: Run
    origin: datetime
    wall: float
    nodes: tuple[Node, ...]
    path: tuple[PathStep, ...]
    slack: Mapping[int, float]
    savings: tuple[Saving, ...]
    steps: tuple[StepSink, ...]
    dag: str  # "workflow", "inferred" or "none"
    warnings: tuple[str, ...]
    in_progress: bool

    @property
    def path_run(self) -> float:
        return sum(step.run for step in self.path)

    @property
    def path_wait(self) -> float:
        return sum(step.wait for step in self.path)

    @property
    def share(self) -> float:
        """The critical path's running time as a share of the wall time."""
        return self.path_run / self.wall if self.wall > 0 else 0.0

    def node(self, job_id: int) -> Node:
        for node in self.nodes:
            if node.id == job_id:
                return node
        raise KeyError(job_id)

    def on_path(self, job_id: int) -> bool:
        return any(step.job_id == job_id for step in self.path)

    @property
    def best(self) -> Saving | None:
        """The single job (or matrix job) whose speed-up would save the most."""
        if not self.savings:
            return None
        return max(self.savings, key=lambda s: (s.saves, -len(s.job_ids)))


def _seconds(value: datetime | None, origin: datetime) -> float | None:
    return None if value is None else (value - origin).total_seconds()


def carried_over(job: Job, run: Run) -> bool:
    """Whether a job finished in an earlier attempt and was only carried into this one.

    Real "re-run failed jobs" attempts list the jobs they didn't re-run with the new attempt
    number and a new ``created_at``, but with their original start and finish times. So a job
    is carried over if it says it's from an earlier attempt, or if it finished before this
    attempt started, which no job of this attempt can do.
    """
    if job.run_attempt is not None and job.run_attempt < run.run_attempt:
        return True
    start = run.started
    return (
        run.run_attempt > 1
        and start is not None
        and job.completed_at is not None
        and job.completed_at < start
    )


def _origin(run: Run, jobs: Sequence[Job], now: datetime | None) -> datetime:
    """The attempt's start, moved earlier if a job of this attempt claims to start before it."""
    times: list[datetime] = []
    for job in jobs:
        if carried_over(job, run):
            continue
        times.extend(t for t in (job.created_at, job.started_at) if t is not None)
    start = run.started
    if start is not None:
        times.append(start)
    if not times:
        if now is None:
            raise ValueError("the run has no timestamps at all")
        return now
    return min(times) if start is None else min(start, *times)


def build_nodes(
    run: Run,
    jobs: Sequence[Job],
    specs: Sequence[JobSpec] | None,
    now: datetime | None = None,
) -> tuple[list[Node], datetime, str, list[str]]:
    """One node per job, with its times and the jobs it waited for."""
    origin = _origin(run, jobs, now)
    warnings: list[str] = []
    now_s = _seconds(now, origin) if now is not None else None

    timed: list[tuple[Job, float | None, float | None, float | None, str, bool, bool]] = []
    for job in jobs:
        carried = carried_over(job, run)
        ready = _seconds(job.created_at, origin)
        start = _seconds(job.started_at, origin)
        end = _seconds(job.completed_at, origin)
        running = False
        state = job.outcome
        if carried:
            ready = start = end = 0.0
            state = "carried over"
        elif job.status == "completed":
            if start is None:
                start = end if end is not None else ready
            if end is None:
                end = start
                warnings.append(f"{job.name}: completed with no completed_at; counted as 0s")
            if start is not None and end is not None and end < start:
                end = start  # a cancelled job can report finishing before it started
        elif start is not None:
            running = True
            state = "running"
            step_ends = [
                t for t in (_seconds(s.completed_at, origin) for s in job.steps) if t is not None
            ]
            end = now_s if now_s is not None else max([start, *step_ends])
            end = max(end, start)
        else:
            start = end = None
            state = job.status or "queued"
        if ready is None:
            ready = start
        timed.append((job, ready, start, end, state, running, carried))

    spec_of: dict[int, str | None] = {}
    dag = "none"
    if specs:
        dag = "workflow"
        unmatched = []
        for job, *_ in timed:
            spec = match_spec(job.name, list(specs))
            spec_of[job.id] = spec.key if spec else None
            if spec is None:
                unmatched.append(job.name)
        if unmatched:
            warnings.append(
                f"{len(unmatched)} job(s) matched nothing in the workflow file and are treated "
                f"as independent: {', '.join(sorted(unmatched))}"
            )
    by_spec: dict[str, list[int]] = defaultdict(list)
    for job_id, key in spec_of.items():
        if key is not None:
            by_spec[key].append(job_id)
    needs_of = {spec.key: spec.needs for spec in specs or ()}

    preds: dict[int, tuple[int, ...]] = {}
    if specs:
        for job, *_ in timed:
            key = spec_of.get(job.id)
            found: list[int] = []
            for need in needs_of.get(key, ()) if key else ():
                found.extend(other for other in by_spec.get(need, ()) if other != job.id)
            preds[job.id] = tuple(sorted(set(found)))
    else:
        dag = "inferred" if len(timed) > 1 else "none"
        for job, ready, *_rest in timed:
            found = []
            if ready is not None and ready > INFER_AFTER:
                for other, _r, _s, other_end, _st, _run, carried in timed:
                    if other.id == job.id or carried or other_end is None:
                        continue
                    if ready - INFER_WINDOW <= other_end <= ready:
                        found.append(other.id)
            preds[job.id] = tuple(sorted(found))

    nodes = [
        Node(
            job=job,
            spec=spec_of.get(job.id),
            preds=preds.get(job.id, ()),
            ready=ready,
            start=start,
            end=end,
            state=state,
            running=running,
            carried=carried,
        )
        for job, ready, start, end, state, running, carried in timed
    ]
    return nodes, origin, dag, warnings


def _topological(nodes: Sequence[Node], warnings: list[str]) -> list[Node]:
    by_id = {node.id: node for node in nodes}
    indegree = {node.id: 0 for node in nodes}
    successors: dict[int, list[int]] = defaultdict(list)
    for node in nodes:
        for pred in node.preds:
            if pred in by_id:
                indegree[node.id] += 1
                successors[pred].append(node.id)
    queue = deque(sorted((i for i, d in indegree.items() if d == 0), key=lambda i: str(i)))
    order: list[Node] = []
    while queue:
        current = queue.popleft()
        order.append(by_id[current])
        for nxt in successors[current]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if len(order) < len(nodes):
        warnings.append("the job graph has a cycle; the jobs on it are treated as independent")
        seen = {node.id for node in order}
        order.extend(node for node in nodes if node.id not in seen)
    return order


def _finished(nodes: Iterable[Node]) -> list[Node]:
    return [node for node in nodes if node.end is not None and not node.carried]


def _walk(
    nodes: Sequence[Node], ends: Mapping[int, float], starts: Mapping[int, float]
) -> list[PathStep]:
    """The critical path through a schedule (observed, or replayed)."""
    by_id = {node.id: node for node in nodes}
    candidates = [node for node in _finished(nodes) if node.id in ends]
    if not candidates:
        return []

    def rank(node: Node) -> tuple[float, float, str]:
        # Latest to finish first; then longer running time; then name, for stable ties.
        return (-ends[node.id], -(ends[node.id] - starts[node.id]), node.name)

    def tied(chosen: Node, pool: Sequence[Node]) -> tuple[str, ...]:
        return tuple(
            sorted(n.name for n in pool if n.id != chosen.id and ends[n.id] == ends[chosen.id])
        )

    last = min(candidates, key=rank)
    chain = [(last, tied(last, candidates))]
    current = last
    while True:
        pool = [
            by_id[p] for p in current.preds if p in by_id and p in ends and not by_id[p].carried
        ]
        if not pool:
            break
        best = min(pool, key=rank)
        chain.append((best, tied(best, pool)))
        current = best
    chain.reverse()
    steps = []
    gate = 0.0
    for node, ties in chain:
        start = starts[node.id]
        steps.append(
            PathStep(
                job_id=node.id,
                name=node.name,
                wait=max(start - gate, 0.0),
                run=ends[node.id] - start,
                tied_with=ties,
            )
        )
        gate = ends[node.id]
    return steps


class _Replay:
    """Each job keeps the wait it had after its dependencies finished; durations can change."""

    def __init__(self, nodes: Sequence[Node], warnings: list[str]) -> None:
        self.nodes = list(nodes)
        self.by_id = {node.id: node for node in nodes}
        self.order = _topological(nodes, warnings)
        self.lag: dict[int, float] = {}
        early = []
        for node in self.order:
            if node.end is None or node.start is None or node.carried:
                continue
            pred_ends = [e for e in (self._end(p) for p in node.preds) if e is not None]
            gate = max(pred_ends, default=0.0)
            if node.start < gate - 1e-9 and node.state != "skipped":
                early.append(node.name)
            self.lag[node.id] = max(node.start - gate, 0.0)
        if early:
            warnings.append(
                "started before a job it needs had finished, so the graph may be wrong: "
                + ", ".join(sorted(early))
            )
        successors: dict[int, list[int]] = defaultdict(list)
        for node in self.nodes:
            for pred in node.preds:
                if pred in self.by_id:
                    successors[pred].append(node.id)
        self.successors = successors

    def _end(self, job_id: int) -> float | None:
        node = self.by_id.get(job_id)
        if node is None:
            return None
        return 0.0 if node.carried else node.end

    def schedule(
        self, zero: frozenset[int] = frozenset()
    ) -> tuple[dict[int, float], dict[int, float]]:
        starts: dict[int, float] = {}
        ends: dict[int, float] = {}
        for node in self.order:
            if node.id not in self.lag:
                if node.carried:
                    ends[node.id] = 0.0
                continue
            gate = max((ends[p] for p in node.preds if p in ends), default=0.0)
            start = gate + self.lag[node.id]
            duration = 0.0 if node.id in zero else node.run_time
            starts[node.id] = start
            ends[node.id] = start + duration
        return starts, ends

    def makespan(self, ends: Mapping[int, float]) -> float:
        return max((ends[n.id] for n in self.nodes if n.id in ends and not n.carried), default=0.0)

    def tails(self) -> dict[int, float]:
        """For each job, the longest run of lag plus duration that follows it."""
        tail: dict[int, float] = {}
        for node in reversed(self.order):
            best = 0.0
            for succ in self.successors[node.id]:
                if succ in self.lag:
                    succ_node = self.by_id[succ]
                    best = max(best, self.lag[succ] + succ_node.run_time + tail.get(succ, 0.0))
            tail[node.id] = best
        return tail


def analyse(
    run: Run,
    jobs: Sequence[Job],
    specs: Sequence[JobSpec] | None,
    now: datetime | None = None,
    *,
    extra_warnings: Iterable[str] = (),
) -> Analysis:
    """Everything the report and the drawing need, for one attempt of one run."""
    nodes, origin, dag, warnings = build_nodes(run, jobs, specs, now)
    warnings = [*extra_warnings, *warnings]
    replay = _Replay(nodes, warnings)
    starts, ends = replay.schedule()
    observed_ends = {n.id: n.end for n in _finished(nodes) if n.end is not None}
    observed_starts = {n.id: n.start for n in _finished(nodes) if n.start is not None}
    wall = max(observed_ends.values(), default=0.0)
    path = _walk(nodes, observed_ends, observed_starts)
    on_path = [step.job_id for step in path]

    # Slack: how much later a job could finish before the run would end later.
    tails = replay.tails()
    slack = {
        node.id: max(wall - (ends[node.id] + tails.get(node.id, 0.0)), 0.0)
        for node in nodes
        if node.id in ends and not node.carried
    }

    def what_if(label: str, ids: Sequence[int]) -> Saving:
        zero = frozenset(ids)
        new_starts, new_ends = replay.schedule(zero)
        saves = max(wall - replay.makespan(new_ends), 0.0)
        new_path = _walk(nodes, new_ends, new_starts)
        # A job that was itself set to zero can still end last, by its wait; that isn't
        # another job taking over.
        newcomers = [s for s in new_path if s.job_id not in on_path and s.job_id not in zero]
        then = max(newcomers, key=lambda s: s.run).name if newcomers else None
        removed = sum(replay.by_id[i].run_time for i in ids)
        return Saving(label=label, job_ids=tuple(ids), run=removed, saves=saves, then=then)

    savings: list[Saving] = []
    for step in path:
        if step.run > 0:
            savings.append(what_if(step.name, [step.job_id]))
    groups: dict[str, list[Node]] = defaultdict(list)
    for node in nodes:
        if node.spec is not None and node.id in replay.lag:
            groups[node.spec].append(node)
    for key, members in groups.items():
        if len(members) > 1 and any(m.id in on_path for m in members):
            label = f"{key} (all {len(members)} jobs)"
            savings.append(what_if(label, [m.id for m in members]))

    job_saving = {s.job_ids[0]: s.saves for s in savings if len(s.job_ids) == 1}
    sinks = []
    for step in path:
        node = replay.by_id[step.job_id]
        for job_step in node.job.steps:
            if job_step.started_at is None or job_step.completed_at is None:
                continue
            duration = (job_step.completed_at - job_step.started_at).total_seconds()
            if duration <= 0:
                continue
            saves = min(duration, job_saving.get(node.id, 0.0))
            sinks.append(StepSink(node.id, node.name, job_step.name, duration, saves))
    sinks.sort(key=lambda s: (-s.duration, s.job, s.step))

    in_progress = run.status != "completed" or any(node.running for node in nodes)
    return Analysis(
        run=run,
        origin=origin,
        wall=wall,
        nodes=tuple(display_order(nodes)),
        path=tuple(path),
        slack=slack,
        savings=tuple(savings),
        steps=tuple(sinks),
        dag=dag,
        warnings=tuple(warnings),
        in_progress=in_progress,
    )


def display_order(nodes: Sequence[Node]) -> list[Node]:
    """Jobs grouped by workflow job (so matrix legs sit together), groups by first start,
    legs by name (they start within a second of each other, so start order is noise)."""

    def when(node: Node) -> float:
        for value in (node.start, node.ready):
            if value is not None:
                return value
        return float("inf")

    group_start: dict[str, float] = {}
    for node in nodes:
        group = node.spec or f"#{node.name}"
        group_start[group] = min(group_start.get(group, float("inf")), when(node))
    return sorted(
        nodes,
        key=lambda n: (
            group_start[n.spec or f"#{n.name}"],
            n.spec or n.name,
            n.name if n.spec else "",
            when(n),
            n.name,
            n.id,
        ),
    )
