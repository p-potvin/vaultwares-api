"""Term counts follow the rule of /videos/count: hidden videos don't count."""
import asyncio

import pytest

from app.routers.promking import taxonomies
from app.routers.promking.videos import build_video_filters
from app.routers.promking.visibility import countable_video_sql

HIDDEN = [
    "JOIN pornstars p ON p.id = vp.pornstar_id WHERE p.disabled = true",
    "JOIN studios s ON s.id = vs.studio_id WHERE s.disabled = true",
    "JOIN categories c ON c.id = vc.category_id WHERE c.disabled = true",
]


class FakeConn:
    def __init__(self, disabled=False):
        self.sql = []
        self.disabled = disabled

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def acquire(self):
        return self

    async def fetch(self, sql, *args):
        self.sql.append(sql)
        return []

    async def fetchrow(self, sql, *args):
        return {"id": 1, "name": "A", "slug": "a", "description": None, "disabled": self.disabled,
                "undesirable": False, "image_url": None}

    async def fetchval(self, sql, *args):
        self.sql.append(sql)
        return 3


def use(monkeypatch, conn):
    async def pool():
        return conn

    monkeypatch.setattr(taxonomies, "get_pool", pool)
    taxonomies._hot_terms_cache.clear()
    taxonomies._hot_terms_locks.clear()


def list_sql(monkeypatch, **kw):
    conn = FakeConn()
    use(monkeypatch, conn)
    args = dict(request=None, kind="studios", site=None, limit=10, offset=0, q=None, gender=None,
                sort="videos_desc", include_disabled=False, disabled=None, letter=None)
    asyncio.run(taxonomies.list_terms(**{**args, **kw}))
    taxonomies._hot_terms_cache.clear()
    return conn.sql[-1]


def test_rule_matches_the_video_list():
    where, _joins, _params = build_video_filters(disabled="false")
    for rule in (countable_video_sql("videos"), countable_video_sql("videos", whole_catalog=True)):
        for part in ["videos.disabled_at IS NULL", *HIDDEN]:
            assert part in where
            assert part in rule


@pytest.mark.parametrize("kw, per_video", [
    ({"sort": "name_asc", "q": "a"}, True),
    ({"sort": "videos_desc", "q": "a"}, True),
    ({"sort": "name_asc"}, True),
    ({"sort": "videos_desc"}, False),
    ({"sort": "videos_desc", "letter": "a", "disabled": "0", "include_disabled": True}, None),
])
def test_searches_do_not_rebuild_the_hidden_set(monkeypatch, kw, per_video):
    """A search looks each video up; only a count over every term builds the set."""
    sql = list_sql(monkeypatch, **kw)
    if per_video is None:
        assert "NOT IN" not in sql and "NOT EXISTS" not in sql
    else:
        assert ("NOT EXISTS" in sql) is per_video
        assert ("NOT IN" in sql) is not per_video


@pytest.mark.parametrize("kw", [
    {"sort": "videos_desc"}, {"sort": "trending"}, {"sort": "name_asc"}, {"sort": "videos_desc", "q": "a"},
])
def test_public_lists_leave_hidden_videos_out(monkeypatch, kw):
    sql = list_sql(monkeypatch, **kw)
    assert all(part in sql for part in HIDDEN)


@pytest.mark.parametrize("kw", [{"include_disabled": True}, {"disabled": "true"}, {"disabled": "all"}])
def test_admin_views_with_disabled_terms_count_every_enabled_video(monkeypatch, kw):
    sql = list_sql(monkeypatch, **kw)
    assert "videos.disabled_at IS NULL" in sql
    assert HIDDEN[0] not in sql


@pytest.mark.parametrize("disabled", [False, True])
def test_by_slug(monkeypatch, disabled):
    conn = FakeConn(disabled)
    use(monkeypatch, conn)
    term = asyncio.run(taxonomies.get_term_by_slug(request=None, kind="studios", slug="a", include_disabled=True))
    assert term.video_count == 3
    assert (HIDDEN[1] in conn.sql[0]) is not disabled
