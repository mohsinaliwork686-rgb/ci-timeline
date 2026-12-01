"""The on-disk cache of API responses, which is also where the test fixtures come from.

Only responses about finished things are written (the client decides which), and only their
bodies: no request or response headers are ever stored, so a token can't end up in a file.
The file layout mirrors the API path, so ``/repos/o/r/actions/runs/1`` is cached at
``<root>/repos/o/r/actions/runs/1.json`` and can be found by eye.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from ci_timeline import __version__

# Parts of a run object nothing here reads. head_commit carries commit author names and
# emails; the rest are large and describe people or repositories, not timings.
DROPPED_RUN_KEYS = ("actor", "triggering_actor", "head_commit", "repository", "head_repository")


class UnsafeCachePath(ValueError):
    """A path that would land outside the cache directory."""


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "ci-timeline"


def prune_run(body: Mapping[str, Any]) -> dict[str, Any]:
    """A run object without the parts that are never read and may name people."""
    return {key: value for key, value in body.items() if key not in DROPPED_RUN_KEYS}


def _segment(raw: str) -> str:
    encoded = quote(raw, safe="")
    if encoded in ("", ".", ".."):
        raise UnsafeCachePath(f"unsafe path segment {raw!r}")
    return encoded


def cache_key(api_path: str, query: Mapping[str, str] | None = None) -> str:
    """The URL a cache entry stands for: the API path plus its sorted query."""
    path = "/" + api_path.strip("/")
    if query:
        return path + "?" + urlencode(sorted(query.items()))
    return path


class Cache:
    """JSON files under ``root``, one per cached response."""

    def __init__(self, root: Path, *, read: bool = True, write: bool = True) -> None:
        self.root = root
        self.read = read
        self.write = write

    def path_for(self, api_path: str, query: Mapping[str, str] | None = None) -> Path:
        segments = [_segment(part) for part in api_path.strip("/").split("/")]
        if not segments:
            raise UnsafeCachePath("empty API path")
        last = segments[-1]
        if query:
            last += "@" + "&".join(
                f"{_segment(key)}={_segment(value)}" for key, value in sorted(query.items())
            )
        segments[-1] = last + ".json"
        path = self.root.joinpath(*segments)
        root = self.root.resolve()
        if not path.resolve().is_relative_to(root):
            raise UnsafeCachePath(f"{api_path!r} resolves outside the cache")
        return path

    def get(self, api_path: str, query: Mapping[str, str] | None = None) -> Any | None:
        """The cached body, or ``None`` when there is none (or reading is off)."""
        if not self.read:
            return None
        path = self.path_for(api_path, query)
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            # A half-written or hand-damaged file is a miss, not a crash; it gets rewritten.
            return None
        if not isinstance(entry, dict) or "body" not in entry:
            return None
        return entry["body"]

    def put(
        self,
        api_path: str,
        body: Any,
        query: Mapping[str, str] | None = None,
        *,
        pages: int = 1,
    ) -> None:
        if not self.write:
            return
        path = self.path_for(api_path, query)
        entry = {
            "recorded": (
                f"GitHub REST API response, recorded by ci-timeline {__version__} on "
                f"{datetime.now(UTC).strftime('%Y-%m-%d')}. Body only: no request or "
                "response headers are kept."
            ),
            "url": cache_key(api_path, query),
            "status": 200,
            "pages": pages,
            "body": body,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                json.dump(entry, out, indent=1, sort_keys=False)
                out.write("\n")
            os.replace(temp, path)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise
