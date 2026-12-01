from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from ci_timeline.cache import Cache
from ci_timeline.fetch import GitHub

FIXTURES = Path(__file__).parent / "fixtures"
RECORDED = FIXTURES / "api"
OWNER = "mohsinaliwork686-rgb"


def no_network(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"a test tried to reach the network: {request.method} {request.url}")


@pytest.fixture
def recorded() -> Iterator[GitHub]:
    """A client that reads only the recorded responses, and fails on any request."""
    cache = Cache(RECORDED, write=False)
    transport = httpx.MockTransport(no_network)
    with GitHub(None, cache=cache, transport=transport, offline=True) as github:
        yield github
    assert github.requests == 0
