from __future__ import annotations

import textwrap

import pytest

from ci_timeline.workflow import (
    JobSpec,
    Source,
    WorkflowError,
    build_specs,
    match_spec,
    name_pattern,
    normalize_name,
    parse_needs,
    parse_workflow,
    resolve_uses,
)

TOP = Source("octo", "demo", "c" * 40, ".github/workflows/ci.yml")


def wf(text: str) -> str:
    return textwrap.dedent(text).lstrip()


def specs(text: str, files: dict[str, str] | None = None) -> list[JobSpec]:
    def read(source: Source) -> str | None:
        return (files or {}).get(f"{source.owner}/{source.repo}/{source.path}@{source.ref}")

    return build_specs(parse_workflow(wf(text)), TOP, read).specs


def by_key(found: list[JobSpec]) -> dict[str, JobSpec]:
    return {spec.key: spec for spec in found}


def owner_of(name: str, found: list[JobSpec]) -> str | None:
    spec = match_spec(name, found)
    return spec.key if spec else None


# -- needs ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, ()), ("", ()), ("build", ("build",)), (["a", "b"], ("a", "b")), ([" a "], ("a",))],
)
def test_needs_as_github_allows_it(value: object, expected: tuple[str, ...]) -> None:
    assert parse_needs(value) == expected


@pytest.mark.parametrize("value", [{"a": 1}, ["a", ["b"]]])
def test_needs_of_another_type_is_an_error(value: object) -> None:
    with pytest.raises(WorkflowError):
        parse_needs(value)


def test_needs_in_both_forms_from_a_file() -> None:
    workflow = parse_workflow(
        wf(
            """
            on: push
            jobs:
              setup: {runs-on: ubuntu-latest, steps: [{run: "true"}]}
              build:
                needs: setup
                runs-on: ubuntu-latest
              deploy:
                needs: [build, setup]
                runs-on: ubuntu-latest
            """
        )
    )
    assert [(job.id, job.needs) for job in workflow.jobs] == [
        ("setup", ()),
        ("build", ("setup",)),
        ("deploy", ("build", "setup")),
    ]


def test_needing_a_job_that_does_not_exist_is_an_error() -> None:
    with pytest.raises(WorkflowError, match="needs nope"):
        parse_workflow("jobs:\n  a:\n    needs: nope\n")


@pytest.mark.parametrize("text", ["jobs: [", "- a list", "name: no jobs\n", "jobs:\n  a: 3\n"])
def test_files_that_are_not_workflows(text: str) -> None:
    with pytest.raises(WorkflowError):
        parse_workflow(text)


def test_scalars_stay_strings_as_github_reads_them() -> None:
    # With PyYAML's default loader, `on`, `yes` and `no` become booleans and 3.10 becomes 3.1.
    workflow = parse_workflow(
        wf(
            """
            on: [push]
            jobs:
              yes:
                name: py 3.10
                runs-on: ubuntu-latest
              no:
                needs: yes
                runs-on: ubuntu-latest
            """
        )
    )
    assert [job.id for job in workflow.jobs] == ["yes", "no"]
    assert workflow.jobs[0].name == "py 3.10"
    assert workflow.jobs[1].needs == ("yes",)


# -- display names ----------------------------------------------------------------------------


def test_a_job_without_a_name_is_shown_by_its_id() -> None:
    found = specs("jobs:\n  lint: {runs-on: x}\n  test: {runs-on: x}\n")
    assert owner_of("lint", found) == "lint"
    assert owner_of("test", found) == "test"
    assert owner_of("lint (3.12)", found) is None  # no strategy, so no matrix suffix


def test_matrix_jobs_get_a_suffix_in_matrix_order() -> None:
    found = specs(
        """
        jobs:
          test:
            strategy:
              matrix:
                os: [ubuntu-latest, windows-latest]
                python-version: ["3.12", "3.14"]
            runs-on: ${{ matrix.os }}
          test-other-os:
            strategy: {matrix: {os: [macos-latest]}}
            runs-on: ${{ matrix.os }}
        """
    )
    assert owner_of("test (ubuntu-latest, 3.12)", found) == "test"
    assert owner_of("test", found) == "test"  # a matrix that expanded to nothing is still test
    assert owner_of("test-other-os (macos-latest)", found) == "test-other-os"


def test_names_with_expressions_match_what_they_evaluate_to() -> None:
    found = specs(
        """
        jobs:
          build:
            name: build and test (${{ matrix.os }})
            strategy: {matrix: {os: [ubuntu-latest, windows-latest]}}
            runs-on: ${{ matrix.os }}
          web:
            name: web app
            runs-on: ubuntu-latest
        """
    )
    assert owner_of("build and test (windows-latest)", found) == "build"
    assert owner_of("web app", found) == "web"
    assert owner_of("web", found) is None


def test_an_expression_that_evaluates_to_nothing_and_loose_whitespace() -> None:
    found = specs(
        """
        jobs:
          windows:
            name: >-
              Windows
              ${{ fromJSON(matrix.free-threading) && '(free-threading)' || '' }}
            strategy: {matrix: {free-threading: [false, true]}}
            runs-on: windows-latest
          bolt:
            name: Ubuntu ${{ '' }} (bolt)
            runs-on: ubuntu-latest
        """
    )
    assert owner_of("Windows", found) == "windows"
    assert owner_of("Windows (free-threading)", found) == "windows"
    assert owner_of("Ubuntu  (bolt)", found) == "bolt"
    assert owner_of("  Ubuntu\t(bolt) ", found) == "bolt"


def test_the_most_specific_pattern_wins() -> None:
    found = specs(
        """
        jobs:
          any:
            name: ${{ inputs.label }}
            runs-on: x
          lint:
            runs-on: x
        """
    )
    assert owner_of("lint", found) == "lint"
    assert owner_of("something else", found) == "any"


def test_name_pattern_counts_literal_characters() -> None:
    pattern, literal = name_pattern("build ${{ matrix.os }} now")
    assert literal == len("buildnow")
    assert pattern == r"build\s*.*?\s*now"
    assert normalize_name("  a \n b ") == "a b"


# -- reusable workflows -----------------------------------------------------------------------

CALLED = wf(
    """
    on: workflow_call
    jobs:
      unit:
        name: unit tests
        runs-on: ubuntu-latest
      integration:
        needs: unit
        runs-on: ubuntu-latest
    """
)

CALLER = """
jobs:
  setup:
    runs-on: ubuntu-latest
  tests:
    name: Tests
    needs: setup
    uses: ./.github/workflows/tests.yml
  deploy:
    needs: tests
    runs-on: ubuntu-latest
"""


def test_a_local_reusable_workflow_is_expanded_into_its_jobs() -> None:
    found = specs(CALLER, {f"octo/demo/.github/workflows/tests.yml@{'c' * 40}": CALLED})
    keyed = by_key(found)
    assert set(keyed) == {"setup", "tests", "tests/unit", "tests/integration", "deploy"}
    # Called jobs show as "caller / called".
    assert owner_of("Tests / unit tests", found) == "tests/unit"
    assert owner_of("Tests / integration", found) == "tests/integration"
    # A skipped call shows only the caller's name.
    assert owner_of("Tests", found) == "tests"
    # A called job with no needs of its own inherits the caller's; inner needs are kept.
    assert keyed["tests/unit"].needs == ("setup",)
    assert keyed["tests/integration"].needs == ("setup", "tests/unit")
    # A job that needs the caller waits for every job inside it.
    assert keyed["deploy"].needs == ("tests", "tests/unit", "tests/integration")


def test_nested_reusable_workflows_and_a_matrix_on_the_caller() -> None:
    outer = wf(
        """
        on: workflow_call
        jobs:
          inner:
            uses: ./.github/workflows/inner.yml
        """
    )
    inner = "on: workflow_call\njobs:\n  leaf:\n    name: Build and test\n    runs-on: x\n"
    files = {
        f"octo/demo/.github/workflows/outer.yml@{'c' * 40}": outer,
        f"octo/demo/.github/workflows/inner.yml@{'c' * 40}": inner,
    }
    found = specs(
        """
        jobs:
          call:
            name: Windows
            strategy: {matrix: {arch: [x64, arm64]}}
            uses: ./.github/workflows/outer.yml
        """,
        files,
    )
    assert owner_of("Windows / inner / Build and test", found) == "call/inner/leaf"
    assert owner_of("Windows (x64) / inner / Build and test", found) == "call/inner/leaf"


def test_a_remote_reusable_workflow_is_read_at_the_recorded_sha() -> None:
    sha = "d" * 40
    asked: list[Source] = []

    def read(source: Source) -> str | None:
        asked.append(source)
        return CALLED

    workflow = parse_workflow(
        "jobs:\n  shared:\n    uses: other/lib/.github/workflows/tests.yml@v2\n"
    )
    found = build_specs(workflow, TOP, read, {"other/lib/.github/workflows/tests.yml": sha}).specs
    assert asked == [Source("other", "lib", sha, ".github/workflows/tests.yml")]
    assert owner_of("shared / unit tests", found) == "shared/unit"


def test_resolve_uses_forms() -> None:
    inside = Source("other", "lib", "e" * 40, ".github/workflows/outer.yml")
    assert resolve_uses("./.github/workflows/x.yml", inside, TOP, {}) == Source(
        "other", "lib", "e" * 40, ".github/workflows/x.yml"
    )
    assert resolve_uses("$/.github/workflows/x.yml", inside, TOP, {}) == Source(
        "octo", "demo", "c" * 40, ".github/workflows/x.yml"
    )
    assert resolve_uses("a/b/.github/workflows/x.yml@main", TOP, TOP, {}) == Source(
        "a", "b", "main", ".github/workflows/x.yml"
    )
    assert resolve_uses("a/b@main", TOP, TOP, {}) is None
    assert resolve_uses("not-a-reference", TOP, TOP, {}) is None


def test_an_unreadable_reusable_workflow_keeps_its_jobs_together() -> None:
    result = build_specs(parse_workflow(wf(CALLER)), TOP, lambda source: None)
    assert any("couldn't read" in warning for warning in result.warnings)
    assert owner_of("Tests / anything at all", result.specs) == "tests"
    assert owner_of("Tests", result.specs) == "tests"
    assert by_key(result.specs)["deploy"].needs == ("tests",)


def test_a_workflow_that_calls_itself_stops() -> None:
    looping = "on: workflow_call\njobs:\n  again:\n    uses: ./.github/workflows/ci.yml\n"
    result = build_specs(parse_workflow(looping), TOP, lambda source: looping)
    assert any("too deep or loops" in warning for warning in result.warnings)


def test_without_a_reader_reusable_workflows_are_not_expanded() -> None:
    result = build_specs(parse_workflow(wf(CALLER)), TOP)
    assert {spec.key for spec in result.specs} == {"setup", "tests", "deploy"}
    assert result.warnings
