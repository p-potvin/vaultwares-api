"""Keyword search queries must be valid SQL, not just contain the right text.

The first test needs no database. The others run the real endpoints: point
PROMKING_TEST_DSN at a throwaway Postgres.
"""
import os
import re
import uuid
from unittest.mock import AsyncMock

import asyncpg
import pytest

from app.routers.promking import videos
from app.routers.promking.ai import semantic
from app.routers.promking.videos import build_video_filters_ranked

TEST_DSN = os.environ.get("PROMKING_TEST_DSN")
needs_db = pytest.mark.skipif(not TEST_DSN, reason="PROMKING_TEST_DSN not set")


@pytest.mark.parametrize("keyword_match", ["all", "any"])
@pytest.mark.parametrize("q", ["beach", "lazy blondes", "beach 2021", "2021", "123", "#123", "the", "!!"])
def test_every_parameter_is_used_by_the_filters(q, keyword_match):
    """Postgres rejects a statement given a parameter it never mentions, and
    counts and existence checks run these filters without the rank expression."""
    where, joins, params, _ = build_video_filters_ranked(
        site="fxv", q=q, studio="s", pornstar_gender="female,null", keyword_match=keyword_match
    )
    used = {int(n) for n in re.findall(r"\$(\d+)", f"{where} {joins}")}
    assert used == set(range(1, len(params) + 1))


SCHEMA = """
CREATE TYPE gender AS ENUM ('female', 'male', 'unknown');
CREATE TABLE videos (
    id serial PRIMARY KEY, source text NOT NULL DEFAULT 's', title text NOT NULL, slug text NOT NULL UNIQUE,
    thumbnail_url text, preview_url text, duration_seconds integer DEFAULT 60, views integer NOT NULL DEFAULT 0,
    upstream_likes integer, upstream_dislikes integer, uploaded_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(), disabled_at timestamptz, qualities jsonb,
    is_onlyfans boolean NOT NULL DEFAULT false);
CREATE TABLE onlyfans_media (video_id integer, thumbnail_url text, preview_video_url text, sprite_url text,
    sprite_vtt_url text, tile_width integer, tile_height integer, tile_count integer, tiles_per_row integer,
    interval_seconds real);
CREATE TABLE video_plays (video_id integer, created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE pornstars (id serial PRIMARY KEY, name text, slug text, gender gender, deleted_at timestamptz,
    disabled boolean NOT NULL DEFAULT false, undesirable boolean NOT NULL DEFAULT false);
CREATE TABLE studios (id serial PRIMARY KEY, name text, slug text, deleted_at timestamptz,
    disabled boolean NOT NULL DEFAULT false, undesirable boolean NOT NULL DEFAULT false);
CREATE TABLE categories (LIKE studios INCLUDING ALL);
CREATE TABLE video_pornstars (video_id integer, pornstar_id integer);
CREATE TABLE video_studios (video_id integer, studio_id integer);
CREATE TABLE video_categories (video_id integer, category_id integer);
INSERT INTO videos (title, slug, views, uploaded_at) VALUES
    ('Sunny Beach', 'exact', 1, '2021-06-01'),
    ('A walk on the sunny beach', 'phrase', 5, '2022-06-01'),
    ('Beach day', 'one-word', 100, '2021-07-01'),
    ('Unrelated', 'linked', 50, '2023-06-01'),
    ('Nothing here', 'none', 500, '2021-01-01');
INSERT INTO pornstars (name, slug, gender) VALUES ('Sunny Doe', 'sunny-doe', 'female');
INSERT INTO studios (name, slug) VALUES ('Beach House', 'beach-house');
INSERT INTO categories (id, name, slug) VALUES (1, 'Outdoor', 'outdoor');
INSERT INTO video_pornstars VALUES (4, 1);
INSERT INTO video_studios VALUES (4, 1);
INSERT INTO video_categories VALUES (4, 1);
"""


@pytest.fixture
async def search_db(monkeypatch):
    schema = f"search_test_{uuid.uuid4().hex[:8]}"
    pool = await asyncpg.create_pool(TEST_DSN, min_size=1, max_size=2, server_settings={"search_path": schema})
    for module in (videos, semantic):
        monkeypatch.setattr(module, "get_pool", AsyncMock(return_value=pool))
        monkeypatch.setattr(module, "resolve_pornstar_gender", AsyncMock(return_value="female,null"))
    try:
        async with pool.acquire() as conn:
            await conn.execute(f"CREATE SCHEMA {schema}")
            await conn.execute(SCHEMA)
        yield pool
    finally:
        async with pool.acquire() as conn:
            await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await pool.close()


FILTERS = dict(
    site="fxv", pornstar=None, studio=None, category=None, disabled="false", source=None, health=None,
    onlyfans="all", pornstar_gender=None, admin=False,
)


async def _search(q, sort="default", **over):
    args = {**FILTERS, **over}
    listed = await videos.list_videos(
        request=None, limit=50, offset=0, q=q, related_to=None, exclude_slug=None, sort=sort, **args
    )
    counted = await videos.count_videos(request=None, q=q, **args)
    assert counted["total"] == len(listed)
    return [v.slug for v in listed]


@needs_db
@pytest.mark.anyio
async def test_search_ranks_and_requires_all_words(search_db):
    # Exact title first, then the phrase, then the performer + studio match;
    # the most viewed one-word match is left out.
    assert await _search("sunny beach") == ["exact", "phrase", "linked"]


@needs_db
@pytest.mark.anyio
async def test_search_falls_back_to_any_word(search_db):
    assert set(await _search("beach zebra")) == {"exact", "phrase", "one-word", "linked"}


@needs_db
@pytest.mark.anyio
async def test_search_dates_ids_and_filters(search_db):
    assert set(await _search("beach 2021")) == {"exact", "one-word"}
    assert set(await _search("2021")) == {"exact", "one-word", "none"}
    assert await _search("#5") == ["none"]
    assert await _search("sunny", studio="beach-house") == ["linked"]
    assert await _search("zebra") == []


@needs_db
@pytest.mark.anyio
@pytest.mark.parametrize(
    "sort",
    ["title_asc", "title_desc", "views_desc", "views_asc", "duration_desc", "duration_asc",
     "date_desc", "date_asc", "released_desc", "hot", "trending"],
)
async def test_search_works_with_every_sort(search_db, sort):
    assert set(await _search("sunny beach", sort=sort)) == {"exact", "phrase", "linked"}


@needs_db
@pytest.mark.anyio
async def test_ai_keyword_side_runs(search_db):
    ids = await semantic._lexical_search_ids(
        site="fxv", q="sunny beach", studio=None, pornstar=None, category=None, duration_min=1, duration_max=100
    )
    assert ids == [1, 2, 4]


@needs_db
@pytest.mark.anyio
async def test_search_pages(search_db):
    args = dict(request=None, limit=2, q="sunny beach", related_to=None, exclude_slug=None, sort="default", **FILTERS)
    pages = [[v.slug for v in await videos.list_videos(offset=o, **args)] for o in (0, 2, 4)]
    # Past the last page there is nothing: the any-word matches must not appear there.
    assert pages == [["exact", "phrase"], ["linked"], []]


@needs_db
@pytest.mark.anyio
async def test_search_scores_linked_names(search_db):
    async with search_db.acquire() as conn:
        await conn.execute("""
            INSERT INTO categories (id, name, slug, disabled) VALUES
                (2, 'Red Door', 'red-door', false), (3, 'The Red Door Club', 'club', false),
                (4, 'Door', 'door', false), (5, 'Red', 'red', false), (6, 'Hidden', 'hidden', true);
            INSERT INTO videos (id, title, slug, views) VALUES
                (11, 'v', 'words', 900), (12, 'v', 'has-phrase', 5), (13, 'v', 'exact-name', 1), (14, 'v', 'one', 999),
                (15, 'Red Door', 'exact-hidden', 1);
            INSERT INTO video_categories VALUES (11, 4), (11, 5), (12, 3), (13, 2), (14, 5), (15, 6);
        """)
    assert await _search("red door") == ["exact-name", "has-phrase", "words"]
    assert set(await _search("red")) == {"exact-name", "has-phrase", "words", "one"}
    # The page keeps its order and shows the names linked to each video.
    assert await _search("sunny doe") == ["linked"]


@needs_db
@pytest.mark.anyio
async def test_search_ignores_names_that_may_not_add_videos(search_db):
    async with search_db.acquire() as conn:
        await conn.execute("""
            INSERT INTO pornstars (id, name, slug, gender, deleted_at, disabled, undesirable) VALUES
                (21, 'Zed Woman', 'w', 'female', NULL, false, false), (22, 'Zed Unknown', 'u', NULL, NULL, false, false),
                (23, 'Zed Man', 'm', 'male', NULL, false, false), (24, 'Zed Gone', 'g', 'female', now(), false, false),
                (25, 'Zed Bad', 'b', 'female', NULL, false, true), (26, 'Zed Off', 'o', 'female', NULL, true, false);
            INSERT INTO videos (id, title, slug) VALUES (21, 'v', 'woman'), (22, 'v', 'unknown'), (23, 'v', 'man'),
                (24, 'v', 'gone'), (25, 'v', 'bad'), (26, 'v', 'off'), (27, 'Park', 'park-man');
            INSERT INTO video_pornstars SELECT n, n FROM generate_series(21, 26) n;
            INSERT INTO video_pornstars VALUES (27, 23);
        """)
    assert set(await _search("zed")) == {"woman", "unknown"}
    # A man's name can't bring a video in, but it counts once the title matches.
    assert await _search("park zed") == ["park-man"]
    # The any-word search follows the same rules.
    assert set(await _search("zed nothingelse")) == {"woman", "unknown"}
