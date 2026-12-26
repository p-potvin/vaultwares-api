"""The public database pools must retire connections early: Postgres keeps memory for as long as one stays open."""
import asyncio

import pytest

from app.routers.promking import db


@pytest.mark.parametrize("name", ["get_pool", "get_admin_pool"])
def test_pools_retire_connections_early(monkeypatch, name):
    seen = {}

    async def fake_create_pool(**options):
        seen.update(options)
        return object()

    monkeypatch.setenv("PROMKING_DATABASE_URL", "postgresql://user:pass@localhost/none")
    monkeypatch.setattr(db.asyncpg, "create_pool", fake_create_pool)
    monkeypatch.setattr(db, "_pool", None)
    monkeypatch.setattr(db, "_admin_pool", None)

    asyncio.run(getattr(db, name)())

    assert seen["max_queries"] == db.MAX_QUERIES_PER_CONNECTION
    assert seen["max_queries"] <= 5000
