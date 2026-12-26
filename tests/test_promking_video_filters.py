import re

from app.routers.promking.videos import build_video_filters


def test_build_video_filters_adds_taxonomy_and_related_clauses():
    where_sql, joins_sql, params = build_video_filters(
        site="pkt",
        q="studio search",
        pornstar="jane-star",
        studio="sample-studio",
        category="trending-hd",
        related_to="current-video",
        exclude_slug="current-video",
    )

    # Video catalog is unified globally across all sites; site join is omitted.
    assert "video_pornstars" in joins_sql
    assert "video_studios" in joins_sql
    assert "video_categories" in joins_sql
    assert "related_pornstars" in joins_sql
    assert "related_studios" in joins_sql
    assert "related_categories" in joins_sql
    assert "lower(videos.title) LIKE" in where_sql
    # Placeholders shift with the relevance params; check by value.
    assert re.search(r"pornstar_terms\.slug = \$\d+", where_sql)
    assert re.search(r"related_video\.slug = \$\d+", where_sql)
    assert "studio search" in params and "%studio search%" in params
    assert ["%studio%", "%search%", "%studio search%"] in params
    for v in ("jane-star", "sample-studio", "trending-hd", "current-video"):
        assert v in params


def test_build_video_filters_q_matches_linked_taxonomy_names():
    """
    A bare title FTS made the most common tube queries return nothing —
    "brazzers" found 0 videos while the studio had 17 linked. q must also match
    the names of linked pornstars/studios/categories.
    """
    where_sql, joins_sql, params = build_video_filters(site="fxv", q="brazzers")

    for link, alias in (("video_pornstars", "kw_ps"), ("video_studios", "kw_st"), ("video_categories", "kw_ca")):
        assert f"JOIN {link} kl" in joins_sql
        assert f"COALESCE({alias}.adds, false)" in where_sql
    assert joins_sql.count("kt.disabled = false") == 3
    assert joins_sql.count("kt.undesirable = false") == 3
    assert "kt.name ILIKE ANY" in joins_sql  # uses the trigram index on the names
    assert "%brazzers%" in params and "brazzers" in params


def test_build_video_filters_q_stays_non_correlated():
    """
    The taxonomy match must not be a correlated EXISTS. Correlated, Postgres
    re-runs a 17k-row ILIKE scan per candidate video: 24-33s against a copy of
    prod, versus ~150ms non-correlated. Guard the shape so it can't regress.
    """
    where_sql, joins_sql, _params = build_video_filters(site="fxv", q="brazzers")

    assert "EXISTS" not in where_sql
    assert "LATERAL" not in joins_sql
    # Inside the joined subqueries nothing refers to the outer video.
    for subquery in re.findall(r"LEFT JOIN \((.*?GROUP BY kl\.video_id)", joins_sql, flags=re.S):
        assert "videos." not in subquery


def test_build_video_filters_q_does_not_join_taxonomy_tables():
    """
    Taxonomy matching lives in subqueries. A plain JOIN would emit one row per linked
    pornstar/studio/category and inflate both the grid and /count. The three joined
    subqueries that score a search are grouped: one row per video.
    """
    _where_sql, joins_sql, _params = build_video_filters(site="fxv", q="brazzers")

    # Site join is removed since catalog is global.
    assert "video_sites" not in joins_sql
    outside = re.sub(r"LEFT JOIN \(.*?GROUP BY kl\.video_id\s*\)", "", joins_sql, flags=re.S)
    assert "video_pornstars" not in outside
    assert "video_studios" not in outside
    assert "video_categories" not in outside


def test_build_video_filters_taxonomy_filters_exclude_deleted_terms():
    """
    Taxonomy deletion is soft. Without these clauses a deleted term kept serving
    its whole catalogue — /pornstar/angel-youngs, deleted 2026-07-07, still
    returned 281 videos.
    """
    where_sql, _joins, _params = build_video_filters(
        site="fxv", pornstar="jane-star", studio="sample-studio", category="trending-hd"
    )

    assert "pornstar_terms.deleted_at IS NULL" in where_sql
    assert "studio_terms.deleted_at IS NULL" in where_sql
    assert "category_terms.deleted_at IS NULL" in where_sql


def test_build_video_filters_q_excludes_deleted_terms():
    """q must not match videos through a term the operator deleted."""
    _where, joins_sql, _params = build_video_filters(site="fxv", q="angel youngs")

    assert joins_sql.count("kt.deleted_at IS NULL") == 3


def test_build_video_filters_disabled_and_source():
    # Test disabled=False, source="pornxp"
    where_sql, joins_sql, params = build_video_filters(
        site="fxv",
        disabled=False,
        source="pornxp"
    )
    assert "videos.disabled_at IS NULL" in where_sql
    assert "videos.id NOT IN (SELECT vp.video_id FROM video_pornstars vp JOIN pornstars p ON p.id = vp.pornstar_id WHERE p.disabled = true)" in where_sql
    assert "videos.id NOT IN (SELECT vs.video_id FROM video_studios vs JOIN studios s ON s.id = vs.studio_id WHERE s.disabled = true)" in where_sql
    assert "videos.id NOT IN (SELECT vc.video_id FROM video_categories vc JOIN categories c ON c.id = vc.category_id WHERE c.disabled = true)" in where_sql
    assert "videos.source = $1" in where_sql
    assert params == ["pornxp"]

    # Test disabled=True, source=None
    where_sql, joins_sql, params = build_video_filters(
        site="fxv",
        disabled=True
    )
    assert "videos.disabled_at IS NOT NULL OR " in where_sql
    assert "EXISTS (SELECT 1 FROM video_studios vs JOIN studios s ON s.id = vs.studio_id WHERE vs.video_id = videos.id AND s.disabled = true)" in where_sql
    assert "EXISTS (SELECT 1 FROM video_pornstars vp JOIN pornstars p ON p.id = vp.pornstar_id WHERE vp.video_id = videos.id AND p.disabled = true)" in where_sql
    assert "EXISTS (SELECT 1 FROM video_categories vc JOIN categories c ON c.id = vc.category_id WHERE vc.video_id = videos.id AND c.disabled = true)" in where_sql
    assert "videos.source" not in where_sql
    assert params == []

    # Test disabled="all" (no disabled_at filter added)
    where_sql, joins_sql, params = build_video_filters(
        site="fxv",
        disabled="all"
    )
    assert "disabled_at" not in where_sql
    assert "video_studios" not in where_sql

    # Test studio filter with disabled="all" does not enforce studio_terms.disabled = false
    where_sql, joins_sql, params = build_video_filters(
        site="fxv",
        studio="mofos",
        disabled="all"
    )
    assert "studio_terms.slug = $1" in where_sql
    assert "studio_terms.disabled = false" not in where_sql
    assert "disabled_at" not in where_sql


def test_build_video_filters_health():
    # Test missing_thumbnail
    where_sql, _, params = build_video_filters(site="fxv", health="missing_thumbnail")
    assert "videos.thumbnail_url IS NULL OR videos.thumbnail_url = ''" in where_sql
    assert params == []

    # Test tpdb_matched
    where_sql, _, params = build_video_filters(site="fxv", health="tpdb_matched")
    assert "EXISTS (SELECT 1 FROM vault_raggae_scenes ts WHERE ts.video_id = videos.id)" in where_sql

    # Test tpdb_unmatched
    where_sql, _, params = build_video_filters(site="fxv", health="tpdb_unmatched")
    assert "NOT EXISTS (SELECT 1 FROM vault_raggae_scenes ts WHERE ts.video_id = videos.id)" in where_sql

    # Test untagged_categories
    where_sql, _, params = build_video_filters(site="fxv", health="untagged_categories")
    assert "NOT EXISTS (SELECT 1 FROM video_categories vc JOIN categories c ON c.id = vc.category_id WHERE vc.video_id = videos.id AND c.disabled = false)" in where_sql


def test_build_video_filters_onlyfans():
    # Default: onlyfans='false' excludes onlyfans videos
    where_sql, _, _ = build_video_filters(site="fxv")
    assert "videos.is_onlyfans = false" in where_sql

    # Explicit 'false' or False
    where_sql, _, _ = build_video_filters(site="fxv", onlyfans=False)
    assert "videos.is_onlyfans = false" in where_sql

    where_sql, _, _ = build_video_filters(site="fxv", onlyfans="false")
    assert "videos.is_onlyfans = false" in where_sql

    # 'true' or True
    where_sql, _, _ = build_video_filters(site="fxv", onlyfans=True)
    assert "videos.is_onlyfans = true" in where_sql

    where_sql, _, _ = build_video_filters(site="fxv", onlyfans="true")
    assert "videos.is_onlyfans = true" in where_sql

    # 'all'
    where_sql, _, _ = build_video_filters(site="fxv", onlyfans="all")
    assert "is_onlyfans" not in where_sql


def test_build_video_filters_q_applies_pornstar_gender():
    _, joins_sql, params = build_video_filters(
        site="fxv",
        q="angel",
        pornstar_gender="female,null",
    )
    # Performers only: studios and categories have no gender.
    assert len(re.findall(r"kt\.gender::text = ANY\(\$\d+::text\[\]\)", joins_sql)) == 1
    assert "(kt.gender IS NULL OR kt.gender::text = 'unknown')" in joins_sql
    assert ["female"] in params


