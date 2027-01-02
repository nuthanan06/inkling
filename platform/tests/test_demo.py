"""The demo's setup, as far as it goes without a model or GitHub."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from pathlib import Path

import asyncpg
import pytest

from evals import demo
from inkling.models import Signal
from inkling.repo import load_repo
from tests.conftest import Database


@pytest.fixture
def admin_url(database: Database, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    mark = uuid.uuid4().hex[:8]
    monkeypatch.setattr(demo, "DATABASE", f"demo_{mark}")
    monkeypatch.setattr(demo, "ROLE", f"demo_analyst_{mark}")
    monkeypatch.setenv("EVAL_DATABASE_URL", database.admin_url)
    yield database.admin_url

    async def drop() -> None:
        conn = await asyncpg.connect(database.admin_url)
        await conn.execute(f'DROP DATABASE IF EXISTS "{demo.DATABASE}" WITH (FORCE)')
        await conn.execute(f'DROP ROLE IF EXISTS "{demo.ROLE}"')
        await conn.close()

    asyncio.run(drop())


def test_it_sets_up_a_bug_and_overwrites_nothing(
    admin_url: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "demo"

    assert demo.main([str(folder), "--github", "me/portal-demo"]) == 0

    repo = load_repo(folder / "app.toml")
    assert repo.github == "me/portal-demo"
    assert (folder / "portal/.git").is_dir()
    signal = Signal.model_validate(json.loads((folder / "signal.json").read_text()))
    settings = (folder / "env.sh").read_text()
    analyst_url = settings.split("ANALYST_DATABASE_URL=")[1].strip().strip("'")

    async def sends() -> int:
        conn = await asyncpg.connect(analyst_url)
        try:
            return len(await conn.fetch(signal.sql))
        finally:
            await conn.close()

    assert asyncio.run(sends()) > 3
    assert demo.main([str(folder)]) == 1
    assert "is already there. Pick another folder." in capsys.readouterr().err
    assert demo.main([str(tmp_path / "again")]) == 1
    assert "is already there. demo.md says how to drop it." in capsys.readouterr().err
    assert not (tmp_path / "again").exists()
