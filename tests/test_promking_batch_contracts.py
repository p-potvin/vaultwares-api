import pytest
from pydantic import ValidationError
from unittest.mock import AsyncMock, MagicMock, patch

from app.routers.promking._models import (
    BatchAddTaxonomyRequest,
    BatchMetadataUpdateRequest,
    BatchTaxonomyMergeRequest,
    BatchTaxonomyGenderUpdateRequest,
    TermRef,
)
from app.routers.promking.taxonomies import batch_merge_terms, get_table_config
from app.routers.promking.videos import build_metadata_update_clause


def test_pornstars_taxonomy_maps_to_physical_pornstar_tables():
    config = get_table_config("pornstars")

    assert config.table == "pornstars"
    assert config.join_table == "video_pornstars"
    assert config.term_column == "pornstar_id"
    assert config.public_kind == "pornstars"


def test_term_ref_accepts_optional_gender():
    term = TermRef(id=1, name="Ada", slug="ada", gender="female")

    assert term.gender == "female"


def test_video_add_taxonomy_request_uses_pornstars_kind():
    request = BatchAddTaxonomyRequest(video_ids=[10, 11], kind="pornstars", term_ids=[3])

    assert request.kind == "pornstars"


def test_video_add_taxonomy_request_rejects_invalid_kind_for_writes():
    with pytest.raises(ValidationError):
        BatchAddTaxonomyRequest(video_ids=[10], kind="invalid", term_ids=[3])


def test_metadata_update_clause_only_allows_safe_video_fields():
    payload = BatchMetadataUpdateRequest(
        video_ids=[1, 2],
        updates={"title": "New title", "thumbnail_url": "https://example.com/t.jpg"},
    )

    set_sql, values = build_metadata_update_clause(payload.updates, first_param=2)

    assert "title = $2" in set_sql
    assert "thumbnail_url = $3" in set_sql
    assert values == ["New title", "https://example.com/t.jpg"]


def test_metadata_update_clause_rejects_unknown_fields():
    payload = BatchMetadataUpdateRequest(video_ids=[1], updates={"site": "fxv"})

    with pytest.raises(ValueError, match="Unsupported metadata field"):
        build_metadata_update_clause(payload.updates, first_param=2)


def test_metadata_update_clause_clears_qualities_when_embed_url_updated_alone():
    payload = BatchMetadataUpdateRequest(
        video_ids=[1],
        updates={"embed_url": "https://example.com/full.mp4"},
    )

    set_sql, values = build_metadata_update_clause(payload.updates, first_param=2)

    assert "embed_url = $2" in set_sql
    assert "qualities = NULL" in set_sql
    assert "updated_at = now()" in set_sql
    assert values == ["https://example.com/full.mp4"]


def test_metadata_update_clause_preserves_explicit_qualities_when_provided():
    payload = BatchMetadataUpdateRequest(
        video_ids=[1],
        updates={"embed_url": "https://example.com/full.mp4", "qualities": []},
    )

    set_sql, values = build_metadata_update_clause(payload.updates, first_param=2)

    assert "embed_url = $2" in set_sql
    assert "qualities = $3" in set_sql
    assert "qualities = NULL" not in set_sql
    assert values == ["https://example.com/full.mp4", []]


def test_pornstar_gender_request_rejects_invalid_gender():
    with pytest.raises(ValidationError):
        BatchTaxonomyGenderUpdateRequest(updates=[{"pornstar_id": 1, "gender": "robot"}])


@pytest.mark.anyio
async def test_batch_merge_keeps_merged_term_names_as_aliases():
    payload = BatchTaxonomyMergeRequest(primary_id=10, merge_from=[20, 30])
    mock_conn = AsyncMock()
    mock_conn.fetchrow.return_value = {"id": 10}
    mock_conn.fetchval.return_value = 7
    mock_conn.fetch.return_value = [{"id": 20}, {"id": 30}]
    mock_conn.transaction = MagicMock()
    mock_conn.transaction.return_value.__aenter__.return_value = None
    mock_conn.transaction.return_value.__aexit__.return_value = False
    mock_pool = MagicMock()
    mock_pool.acquire.return_value.__aenter__.return_value = mock_conn

    with patch("app.routers.promking.taxonomies.get_pool", return_value=mock_pool):
        response = await batch_merge_terms(payload, "pornstars")

    assert response.merged_count == 2
    update_sql = mock_conn.fetch.call_args.args[0]
    assert "merged_into_id = $2" in update_sql
    execute_sqls = [str(call.args[0]) for call in mock_conn.execute.call_args_list]
    assert any("INSERT INTO video_pornstars" in s for s in execute_sqls)
    assert any("DELETE FROM video_pornstars" in s and "pornstar_id = ANY" in s for s in execute_sqls)
    # Aliases previously merged into 20/30 are re-pointed at the new primary.
    repoint = [c for c in mock_conn.execute.call_args_list if "SET merged_into_id = $2 WHERE merged_into_id = ANY" in str(c.args[0])]
    assert len(repoint) == 1
    assert repoint[0].args[1:] == ([20, 30], 10)


@pytest.mark.anyio
async def test_batch_rename_terms_releases_tombstones_and_returns_canonical_slug():
    from app.routers.promking._models import BatchTaxonomyRenameRequest, TaxonomyRename
    from app.routers.promking.taxonomies import batch_rename_terms

    payload = BatchTaxonomyRenameRequest(
        renames=[TaxonomyRename(term_id=52127, new_name="Angel Youngs", new_slug="Angel Youngs")]
    )
    mock_conn = AsyncMock()
    mock_conn.fetch.return_value = [{"id": 2756}]  # tombstone holding angel-youngs
    mock_conn.fetchrow.side_effect = [
        None,  # active conflict check
        {"id": 52127, "name": "Angel Youngs", "slug": "angel-youngs"},  # RETURNING
    ]
    mock_pool = MagicMock()
    mock_pool.acquire.return_value.__aenter__.return_value = mock_conn

    with patch("app.routers.promking.taxonomies.get_pool", return_value=mock_pool):
        res = await batch_rename_terms(payload, "pornstars")

    assert res.count == 1
    assert res.conflicts == []
    assert len(res.updated) == 1
    assert res.updated[0].term_id == 52127
    assert res.updated[0].slug == "angel-youngs"
    assert any("-del-" in str(call.args[0]) for call in mock_conn.execute.call_args_list)
    # Only the slug is freed: a merge tombstone keeps its name so it stays a working alias.
    assert not any("[del " in str(call.args[0]) for call in mock_conn.execute.call_args_list)


@pytest.mark.anyio
async def test_batch_update_slugs_returns_canonical_slug():
    from app.routers.promking._models import BatchTaxonomySlugUpdateRequest, TaxonomySlugUpdate
    from app.routers.promking.taxonomies import batch_update_slugs

    payload = BatchTaxonomySlugUpdateRequest(
        updates=[TaxonomySlugUpdate(term_id=52127, new_slug="Angel Youngs!")]
    )
    mock_conn = AsyncMock()
    mock_conn.fetch.return_value = []
    mock_conn.fetchrow.side_effect = [
        None,
        {"id": 52127, "name": "Angel Young", "slug": "angel-youngs"},
    ]
    mock_pool = MagicMock()
    mock_pool.acquire.return_value.__aenter__.return_value = mock_conn

    with patch("app.routers.promking.taxonomies.get_pool", return_value=mock_pool):
        res = await batch_update_slugs(payload, "pornstars")

    assert res.count == 1
    assert res.errors == []
    assert len(res.updated) == 1
    assert res.updated[0].slug == "angel-youngs"


@pytest.mark.anyio
async def test_batch_merge_videos_preserves_audio_preview_and_sums_views():
    from app.routers.promking._models import BatchVideoMergeRequest
    from app.routers.promking.videos import batch_merge_videos

    payload = BatchVideoMergeRequest(primary_id=1, merge_from=[2], preserve_audio_preview=True)
    mock_conn = AsyncMock()
    mock_conn.fetchrow.return_value = {
        "id": 1,
        "title": "Primary Title",
        "slug": "primary-slug",
        "thumbnail_url": "https://img.com/1.jpg",
        "preview_url": "https://img.com/silent.mp4",
        "duration_seconds": 120,
        "views": 100,
        "qualities": None,
        "description": None,
        "source": "pornxp",
        "source_url": "https://pxp.cool/1",
    }
    mock_conn.fetch.return_value = [
        {
            "id": 2,
            "title": "Secondary Title",
            "slug": "secondary-slug",
            "thumbnail_url": "https://img.com/2.jpg",
            "preview_url": "/api/promking/media/cache/abc123audio.mp4",
            "duration_seconds": 130,
            "views": 50,
            "qualities": ["1080p"],
            "description": "Secondary description",
            "source": "1porn",
            "source_url": "https://1porn.tv/2",
        }
    ]
    mock_tx = MagicMock()
    mock_tx.__aenter__ = AsyncMock(return_value=None)
    mock_tx.__aexit__ = AsyncMock(return_value=None)
    mock_conn.transaction = MagicMock(return_value=mock_tx)
    mock_pool = MagicMock()
    mock_pool.acquire.return_value.__aenter__.return_value = mock_conn

    with patch("app.routers.promking.videos.get_pool", return_value=mock_pool):
        res = await batch_merge_videos(payload)

    assert res.primary_id == 1
    assert res.merged_ids == [2]
    assert res.views == 150
    # Secondary preview is preserved because it has audio cache!
    assert res.preview_url == "/api/promking/media/cache/abc123audio.mp4"


@pytest.mark.anyio
async def test_batch_merge_rejects_undesirable_primary():
    from fastapi import HTTPException
    payload = BatchTaxonomyMergeRequest(primary_id=10, merge_from=[20])
    mock_conn = AsyncMock()
    mock_conn.fetchrow.return_value = {"id": 10, "undesirable": True}
    mock_conn.transaction = MagicMock()
    mock_conn.transaction.return_value.__aenter__.return_value = None
    mock_conn.transaction.return_value.__aexit__.return_value = False
    mock_pool = MagicMock()
    mock_pool.acquire.return_value.__aenter__.return_value = mock_conn

    with patch("app.routers.promking.taxonomies.get_pool", return_value=mock_pool):
        with pytest.raises(HTTPException) as exc_info:
            await batch_merge_terms(payload, "categories")
        assert exc_info.value.status_code == 400
        assert "undesirable" in str(exc_info.value.detail).lower()


@pytest.mark.anyio
async def test_batch_add_taxonomy_filters_undesirable_terms():
    from app.routers.promking.videos import batch_add_taxonomy
    payload = BatchAddTaxonomyRequest(video_ids=[1], kind="categories", term_ids=[5])
    mock_conn = AsyncMock()
    mock_conn.fetch.side_effect = [
        [],  # existing_rows
        [{"video_id": 1, "term_id": 5}],  # inserted_rows
    ]
    mock_pool = MagicMock()
    mock_pool.acquire.return_value.__aenter__.return_value = mock_conn

    with patch("app.routers.promking.videos.get_pool", return_value=mock_pool):
        res = await batch_add_taxonomy(payload)

    assert res.count == 1
    insert_sql = mock_conn.fetch.call_args_list[1].args[0]
    assert "t.undesirable = false" in insert_sql
    assert "t.deleted_at IS NULL" in insert_sql




@pytest.mark.anyio
async def test_merged_alias_names_lists_merged_terms_once_without_the_primary_name():
    from app.routers.promking.taxonomies import _merged_alias_names

    conn = MagicMock()
    conn.fetch = AsyncMock(
        return_value=[{"name": "Nata Ocean"}, {"name": "nata gold"}, {"name": "Nata Ocean "}, {"name": ""}, {"name": "Ada B"}]
    )

    names = await _merged_alias_names(conn, "pornstars", 7, "Nata Gold")

    assert names == ["Ada B", "Nata Ocean"]
    sql, term_id = conn.fetch.call_args.args
    assert "merged_into_id = $1" in sql and "FROM pornstars" in sql
    assert term_id == 7


def test_term_ref_aliases_default_to_empty():
    assert TermRef(id=1, name="Ada", slug="ada").aliases == []
