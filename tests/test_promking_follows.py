import inspect
import os
import uuid
from unittest.mock import AsyncMock

import asyncpg
import pytest

from app.routers.promking import follows, taxonomies
from app.routers.promking._models import BatchTaxonomyMergeRequest, BatchTaxonomyReplaceRequest
from app.routers.promking.follows import router as follows_router
from app.routers.promking.follows import FOLLOWS_SCHEMA, notify_followers


def test_follow_routes_are_registered():
    from app.routers.promking import __init__ as pk  # noqa: F401  (router includes follows_router)
    import app.routers.promking as pkg

    assert "follows_router" in inspect.getsource(pkg)
    paths = {getattr(r, "path", "") for r in follows_router.routes}
    for p in (
        "/viewers/follows/{kind}/{slug}",
        "/viewers/me/follows",
        "/viewers/me/notifications",
        "/viewers/me/notifications/read",
    ):
        assert any(x.endswith(p) for x in paths), p


def test_one_unread_notification_per_viewer_and_term():
    assert "notifications_unread_uniq" in FOLLOWS_SCHEMA
    assert "WHERE read_at IS NULL" in FOLLOWS_SCHEMA
    src = inspect.getsource(notify_followers)
    assert "ON CONFLICT (viewer_id, kind, term_id) WHERE read_at IS NULL" in src
    # a video already in the list is not added again
    assert "$1 = ANY(notifications.video_ids)" in src


def test_fetcher_notifies_only_new_live_videos():
    from app.routers.promking import fetcher

    src = inspect.getsource(fetcher)
    i = src.index("notify_followers(conn, video_id)")
    guard = src[src.rindex("if is_newly_inserted", 0, i):i]
    assert "is_video_disabled" in guard and "is_disabled" in guard


# ── merging or replacing a term keeps its followers ────────────────────────
# Needs a real Postgres: point PROMKING_TEST_DSN at a throwaway database.

TEST_DSN = os.environ.get("PROMKING_TEST_DSN")
needs_db = pytest.mark.skipif(not TEST_DSN, reason="PROMKING_TEST_DSN not set")

TERMS_SCHEMA = """
CREATE TABLE users (id serial PRIMARY KEY);
CREATE TABLE pornstars (id serial PRIMARY KEY, name text, slug text UNIQUE, undesirable boolean NOT NULL DEFAULT false,
                        deleted_at timestamptz, merged_into_id integer);
CREATE TABLE video_pornstars (video_id integer, pornstar_id integer, PRIMARY KEY (video_id, pornstar_id));
CREATE TABLE video_studios (video_id integer, studio_id integer, PRIMARY KEY (video_id, studio_id));
INSERT INTO users SELECT generate_series(1, 3);
INSERT INTO pornstars (name, slug) SELECT 'P' || i, 'p' || i FROM generate_series(1, 3) i;
INSERT INTO video_pornstars VALUES (100, 1), (101, 2), (102, 2);
"""


@pytest.fixture
async def db_pool(monkeypatch):
    schema = f"follows_test_{uuid.uuid4().hex[:8]}"
    pool = await asyncpg.create_pool(TEST_DSN, min_size=1, max_size=2, server_settings={"search_path": schema})
    monkeypatch.setattr(follows, "_schema_ready", False)
    monkeypatch.setattr(taxonomies, "get_pool", AsyncMock(return_value=pool))
    try:
        async with pool.acquire() as conn:
            await conn.execute(f"CREATE SCHEMA {schema}")
            await conn.execute(TERMS_SCHEMA)
            await follows.ensure_follows_schema(conn)
            # Viewer 1 follows both terms, viewer 2 only the one that goes away.
            await conn.execute(
                "INSERT INTO follows (viewer_id, kind, term_id) VALUES (1,'pornstars',1), (1,'pornstars',2), (2,'pornstars',2)"
            )
            # An already read notification, then unread ones for each term.
            await conn.execute(
                "INSERT INTO notifications (viewer_id, kind, term_id, video_ids, read_at) VALUES (2,'pornstars',2,'{99}',now())"
            )
            for video_id in (100, 101, 102):
                await notify_followers(conn, video_id)
        yield pool
    finally:
        async with pool.acquire() as conn:
            await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await pool.close()


async def _rows(pool, sql):
    async with pool.acquire() as conn:
        return [tuple(r) for r in await conn.fetch(sql)]


FOLLOW_ROWS = "SELECT viewer_id, term_id FROM follows ORDER BY 1, 2"
UNREAD_ROWS = "SELECT viewer_id, term_id, video_ids FROM notifications WHERE read_at IS NULL ORDER BY 1, 2"
READ_ROWS = "SELECT viewer_id, term_id, video_ids FROM notifications WHERE read_at IS NOT NULL"


@needs_db
@pytest.mark.anyio
async def test_merge_moves_followers_and_folds_unread_notifications(db_pool):
    await taxonomies.batch_merge_terms(BatchTaxonomyMergeRequest(primary_id=1, merge_from=[2]), "pornstars")

    assert await _rows(db_pool, FOLLOW_ROWS) == [(1, 1), (2, 1)]
    assert await _rows(db_pool, UNREAD_ROWS) == [(1, 1, [100, 101, 102]), (2, 1, [101, 102])]
    assert await _rows(db_pool, READ_ROWS) == [(2, 1, [99])]

    # The point of it all: a new video of the surviving term reaches both.
    async with db_pool.acquire() as conn:
        await conn.execute("INSERT INTO video_pornstars VALUES (103, 1)")
        assert await notify_followers(conn, 103) == 2


@needs_db
@pytest.mark.anyio
async def test_replace_makes_followers_follow_every_target(db_pool):
    res = await taxonomies.batch_replace_terms(
        BatchTaxonomyReplaceRequest(pairs=[{"source_id": 2, "target_ids": [1, 3]}]), "pornstars"
    )

    assert res.replaced_count == 1
    assert await _rows(db_pool, FOLLOW_ROWS) == [(1, 1), (1, 3), (2, 1), (2, 3)]
    assert await _rows(db_pool, UNREAD_ROWS) == [
        (1, 1, [100, 101, 102]), (1, 3, [101, 102]), (2, 1, [101, 102]), (2, 3, [101, 102]),
    ]
    assert await _rows(db_pool, READ_ROWS) == [(2, 1, [99])]


@pytest.mark.anyio
async def test_move_follows_ignores_kinds_nobody_can_follow():
    conn = AsyncMock()
    await follows.move_follows(conn, "categories", [2], [1])
    conn.execute.assert_not_called()


def test_merge_and_replace_both_move_follows():
    for fn in (taxonomies.batch_merge_terms, taxonomies.batch_replace_terms):
        src = inspect.getsource(fn)
        # The tables must exist before the transaction opens, or a rollback undoes them.
        assert src.index("ensure_follows_schema(conn)") < src.index("conn.transaction()") < src.index("move_follows(conn")
