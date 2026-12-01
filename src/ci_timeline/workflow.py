"""Workflow files into job specs: what each job is called in the API, and what it needs.

The jobs API returns display names, not YAML job ids, so each job becomes a pattern that its
display names match. The rules, checked against real runs:

- the name is ``name:`` with any ``${{ }}`` filled in, or the job id when there is no ``name:``;
- a matrix job adds `` (value, value)`` unless its name already uses the matrix;
- a job calling a reusable workflow shows as ``caller / called``, one level per call, and as
  just ``caller`` when it was skipped;
- whitespace is collapsed and trimmed.

Parsing is pure. Reading a reusable workflow's file goes through a function passed in.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import yaml

MAX_DEPTH = 10  # GitHub's limit on nested reusable workflows, the top-level one included
_EXPR = re.compile(r"\$\{\{.*?\}\}", re.S)
_SPACE = re.compile(r"\s+")
_MATRIX_SUFFIX = r"(?:\s*\(.*\))?"


class WorkflowError(ValueError):
    """A workflow file that can't be read as a workflow."""


@dataclass(frozen=True)
class WorkflowJob:
    id: str
    name: str | None
    needs: tuple[str, ...]
    uses: str | None
    has_strategy: bool


@dataclass(frozen=True)
class Workflow:
    name: str | None
    jobs: tuple[WorkflowJob, ...]


@dataclass(frozen=True)
class Source:
    """Where a workflow file lives: a repository, a ref and a path."""

    owner: str
    repo: str
    ref: str
    path: str


@dataclass(frozen=True)
class JobSpec:
    key: str  # YAML job ids from the top workflow down, joined by "/"
    pattern: re.Pattern[str]
    specificity: int  # literal characters in the pattern; the most specific match wins
    needs: tuple[str, ...]  # keys of the specs this job waits for
    label: str  # a readable name for messages


@dataclass
class Specs:
    specs: list[JobSpec] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def normalize_name(name: str) -> str:
    return _SPACE.sub(" ", name).strip()


def parse_needs(value: object, job_id: str = "?") -> tuple[str, ...]:
    """``needs:`` as GitHub allows it: absent, one job id, or a list of them."""
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        return (value.strip(),)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(item.strip() for item in value if item.strip())
    raise WorkflowError(f"job {job_id!r}: needs must be a job id or a list of them")


def parse_workflow(text: str) -> Workflow:
    """Read a workflow file. Every scalar stays a string, as GitHub reads it.

    PyYAML's BaseLoader is used on purpose: the default loader turns ``on:`` into ``True``
    and an unquoted ``3.10`` into ``3.1``.
    """
    try:
        data = yaml.load(text, Loader=yaml.BaseLoader)
    except yaml.YAMLError as exc:
        raise WorkflowError(f"not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise WorkflowError("a workflow file must be a mapping")
    raw_jobs = data.get("jobs")
    if not isinstance(raw_jobs, dict) or not raw_jobs:
        raise WorkflowError("the workflow has no jobs")
    jobs = []
    for job_id, body in raw_jobs.items():
        if not isinstance(body, dict):
            raise WorkflowError(f"job {job_id!r} is not a mapping")
        name = body.get("name")
        uses = body.get("uses")
        jobs.append(
            WorkflowJob(
                id=str(job_id),
                name=name if isinstance(name, str) and name.strip() else None,
                needs=parse_needs(body.get("needs"), str(job_id)),
                uses=uses.strip() if isinstance(uses, str) and uses.strip() else None,
                has_strategy=isinstance(body.get("strategy"), (dict, str)),
            )
        )
    known = {job.id for job in jobs}
    for job in jobs:
        missing = [need for need in job.needs if need not in known]
        if missing:
            raise WorkflowError(f"job {job.id!r} needs {', '.join(missing)}, which don't exist")
    name = data.get("name")
    return Workflow(name=name if isinstance(name, str) else None, jobs=tuple(jobs))


def name_pattern(template: str) -> tuple[str, int]:
    """A display-name template as a regular expression, and how many literal characters it has.

    ``${{ }}`` expressions match anything (even nothing, as when they evaluate to ``''``), and
    whitespace is loose, because GitHub collapses it after filling the expressions in.
    """
    parts: list[str] = []
    literal = 0
    position = 0
    for match in _EXPR.finditer(template):
        text, count = _literal(template[position : match.start()])
        parts.append(text)
        literal += count
        parts.append(".*?")
        position = match.end()
    text, count = _literal(template[position:])
    parts.append(text)
    literal += count
    return "".join(parts), literal


def _literal(text: str) -> tuple[str, int]:
    out = []
    count = 0
    for chunk in re.split(r"(\s+)", text):
        if not chunk:
            continue
        if chunk.isspace():
            out.append(r"\s*")
        else:
            out.append(re.escape(chunk))
            count += len(chunk)
    return "".join(out), count


def resolve_uses(
    uses: str, context: Source, top: Source, referenced: Mapping[str, str]
) -> Source | None:
    """Where a reusable workflow named in ``jobs.<id>.uses`` lives, or ``None``.

    ``./path`` is in the same repository as the calling file, at the same ref; ``$/path`` is
    in the run's own repository at the running commit; ``owner/repo/path@ref`` is pinned to
    the SHA the run recorded in ``referenced_workflows`` when it has one, else to ``ref``.
    """
    if uses.startswith("./"):
        return Source(context.owner, context.repo, context.ref, uses[2:])
    if uses.startswith("$/"):
        return Source(top.owner, top.repo, top.ref, uses[2:])
    if "@" not in uses:
        return None
    location, ref = uses.rsplit("@", 1)
    parts = location.split("/")
    if len(parts) < 3 or not ref:
        return None
    owner, repo, path = parts[0], parts[1], "/".join(parts[2:])
    sha = referenced.get(f"{owner}/{repo}/{path}".lower())
    return Source(owner, repo, sha or ref, path)


@dataclass
class _Node:
    key: str
    pattern: str
    specificity: int
    raw_needs: tuple[str, ...]
    label: str
    children: list[_Node]
    loaded: bool  # False for a reusable call whose file couldn't be read


def build_specs(
    workflow: Workflow,
    source: Source,
    read_file: Callable[[Source], str | None] | None = None,
    referenced: Mapping[str, str] | None = None,
) -> Specs:
    """One spec per job, with reusable workflows expanded into their own jobs.

    ``read_file`` returns a workflow file's text, or ``None`` if it can't be read; without it,
    reusable workflows are not expanded. ``referenced`` maps ``owner/repo/path`` (lower case)
    to the SHA the run used, from the run's ``referenced_workflows``.
    """
    out = Specs()
    refs = dict(referenced or {})

    def expand(
        wf: Workflow,
        where: Source,
        key_prefix: str,
        pattern_prefix: str,
        literal_prefix: int,
        label_prefix: str,
        chain: tuple[Source, ...],
    ) -> list[_Node]:
        nodes = []
        for job in wf.jobs:
            own, literal = name_pattern(job.name or job.id)
            if job.has_strategy:
                own += _MATRIX_SUFFIX
            pattern = f"{pattern_prefix}\\s*/\\s*{own}" if pattern_prefix else own
            shown = normalize_name(job.name or job.id)
            label = f"{label_prefix} / {shown}" if label_prefix else shown
            key = f"{key_prefix}/{job.id}" if key_prefix else job.id
            node = _Node(key, pattern, literal_prefix + literal, job.needs, label, [], True)
            if job.uses:
                target = resolve_uses(job.uses, where, source, refs)
                called = None
                if target is None:
                    out.warnings.append(f"{label}: can't tell where {job.uses!r} lives")
                elif target in chain or len(chain) >= MAX_DEPTH:
                    out.warnings.append(f"{label}: {job.uses!r} is nested too deep or loops")
                elif read_file is None:
                    out.warnings.append(f"{label}: reusable workflow {job.uses!r} not read")
                else:
                    text = read_file(target)
                    if text is None:
                        out.warnings.append(f"{label}: couldn't read {job.uses!r}")
                    else:
                        try:
                            called = parse_workflow(text)
                        except WorkflowError as exc:
                            out.warnings.append(f"{label}: {job.uses!r}: {exc}")
                if called is not None and target is not None:
                    node.children = expand(
                        called,
                        target,
                        key,
                        pattern,
                        literal_prefix + literal,
                        label,
                        (*chain, target),
                    )
                else:
                    node.loaded = False
            nodes.append(node)
        return nodes

    tree = expand(workflow, source, "", "", 0, "", (source,))

    def subtree(node: _Node) -> list[str]:
        keys = [node.key]
        for child in node.children:
            keys.extend(subtree(child))
        return keys

    def resolve(siblings: list[_Node], inherited: tuple[str, ...]) -> None:
        by_id = {node.key.rsplit("/", 1)[-1]: node for node in siblings}
        for node in siblings:
            needs: list[str] = list(inherited)
            for need in node.raw_needs:
                for key in subtree(by_id[need]):
                    if key not in needs:
                        needs.append(key)
            pattern = node.pattern
            if not node.loaded:
                # An unread reusable workflow: its jobs all count as this one, in parallel.
                pattern += r"(?:\s*/\s*.+)?"
            out.specs.append(
                JobSpec(
                    key=node.key,
                    pattern=re.compile(pattern, re.S),
                    specificity=node.specificity,
                    needs=tuple(needs),
                    label=node.label,
                )
            )
            resolve(node.children, tuple(needs))

    resolve(tree, ())
    return out


def match_spec(name: str, specs: list[JobSpec]) -> JobSpec | None:
    """The spec a job's display name belongs to: the most specific full match."""
    normal = normalize_name(name)
    best: JobSpec | None = None
    for spec in specs:
        if spec.pattern.fullmatch(normal) and (best is None or spec.specificity > best.specificity):
            best = spec
    return best
