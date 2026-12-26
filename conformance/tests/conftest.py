from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from .servers import Server, start_collector, start_stub


@pytest.fixture(scope="session")
def servers(tmp_path_factory: pytest.TempPathFactory) -> Iterator[list[Server]]:
    """The stub first, then the collector with its memory store and, given TEST_DATABASE_URL, with
    Postgres. In CI the Postgres one is required, so it can't be skipped without anyone noticing."""
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url and os.environ.get("CI"):
        raise RuntimeError("TEST_DATABASE_URL isn't set, so the collector would go untested with Postgres")
    log_dir = tmp_path_factory.mktemp("logs")
    started: list[Server] = []
    try:
        started.append(start_stub(log_dir))
        started.append(start_collector(log_dir, database_url=None))
        if database_url:
            started.append(start_collector(log_dir, database_url=database_url))
        yield started
    finally:
        for server in started:
            server.stop()
