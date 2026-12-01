from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci_timeline.cache import DROPPED_RUN_KEYS, Cache, UnsafeCachePath, cache_key, prune_run
from conftest import RECORDED


def test_the_file_layout_mirrors_the_api_path(tmp_path: Path) -> None:
    cache = Cache(tmp_path)
    assert cache.path_for("/repos/o/r/actions/runs/1") == tmp_path / "repos/o/r/actions/runs/1.json"
    assert cache.path_for("/repos/o/r/contents/.github/workflows/ci.yml", {"ref": "abc"}) == (
        tmp_path / "repos/o/r/contents/.github/workflows/ci.yml@ref=abc.json"
    )


@pytest.mark.parametrize(
    "path",
    ["/repos/../../etc/passwd", "/repos/o/r/./x", "/repos/o/r/contents/..", ""],
)
def test_paths_that_could_leave_the_cache_are_refused(tmp_path: Path, path: str) -> None:
    with pytest.raises(UnsafeCachePath):
        Cache(tmp_path).path_for(path)


def test_odd_characters_are_encoded_not_interpreted(tmp_path: Path) -> None:
    path = Cache(tmp_path).path_for("/repos/o/r/contents/a b/%2e%2e")
    assert path.parent == tmp_path / "repos/o/r/contents/a%20b"
    assert path.is_relative_to(tmp_path)


def test_put_then_get_returns_the_body_and_stores_no_headers(tmp_path: Path) -> None:
    cache = Cache(tmp_path)
    cache.put("/repos/o/r/actions/runs/1", {"id": 1, "status": "completed"})
    assert cache.get("/repos/o/r/actions/runs/1") == {"id": 1, "status": "completed"}
    entry = json.loads((tmp_path / "repos/o/r/actions/runs/1.json").read_text())
    assert set(entry) == {"recorded", "url", "status", "pages", "body"}
    assert entry["url"] == "/repos/o/r/actions/runs/1"


def test_reading_and_writing_can_be_switched_off(tmp_path: Path) -> None:
    Cache(tmp_path, write=False).put("/a", {"x": 1})
    assert not (tmp_path / "a.json").exists()
    Cache(tmp_path).put("/a", {"x": 1})
    assert Cache(tmp_path, read=False).get("/a") is None


def test_a_damaged_file_is_a_miss(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text("{not json")
    assert Cache(tmp_path).get("/a") is None
    (tmp_path / "b.json").write_text('{"no": "body"}')
    assert Cache(tmp_path).get("/b") is None


def test_prune_run_drops_people_and_repositories() -> None:
    body = {key: {"login": "someone"} for key in DROPPED_RUN_KEYS} | {"id": 1}
    assert prune_run(body) == {"id": 1}


def test_cache_key_sorts_the_query() -> None:
    assert cache_key("repos/o/r", {"b": "2", "a": "1"}) == "/repos/o/r?a=1&b=2"


def test_every_recorded_fixture_is_marked_and_has_no_people_or_headers() -> None:
    files = sorted(RECORDED.rglob("*.json"))
    assert files
    for path in files:
        entry = json.loads(path.read_text())
        note = entry.get("recorded") or entry.get("hand-written")
        assert note, f"{path} is not marked as recorded or hand-written"
        assert "headers" not in entry
        text = path.read_text().lower()
        assert "authorization" not in text and "bearer " not in text
        body = entry["body"]
        if isinstance(body, dict) and "run_attempt" in body and "jobs" not in body:
            assert not set(DROPPED_RUN_KEYS) & set(body), f"{path} keeps a dropped key"
