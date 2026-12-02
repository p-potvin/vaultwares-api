from datetime import datetime, timezone

from app.routers.promking._models import (
    SitemapSummaryResponse,
    SitemapVideoItem,
    SitemapVideosPageResponse,
    TermRef,
)
from app.routers.promking.tpdb import _as_scene
from app.routers.promking.videos import CANONICAL_SITES, _sitemap_slot_clause, canonical_site_slot


def test_canonical_site_slots_cover_all_three_sites():
    assert CANONICAL_SITES == ("fxv", "oneporn", "sexyprn")
    assert canonical_site_slot("fxv") == 0
    assert canonical_site_slot("oneporn") == 1
    assert canonical_site_slot("sexyprn") == 2
    assert _sitemap_slot_clause("fxv") == " AND (videos.id % 3) = 0"
    assert _sitemap_slot_clause("oneporn") == " AND (videos.id % 3) = 1"
    assert _sitemap_slot_clause("sexyprn") == " AND (videos.id % 3) = 2"


def test_term_ref_accepts_description():
    term = TermRef(id=1, name="Riley Reid", slug="riley-reid", description="Award-winning performer.")
    assert term.description == "Award-winning performer."


def test_sitemap_models_serialize():
    now = datetime.now(timezone.utc)
    item = SitemapVideoItem(
        id=42,
        slug="sample-video",
        title="Sample Video",
        description="Full scene description",
        duration_seconds=900,
        created_at=now,
        updated_at=now,
        views=123,
        has_thumbnail=True,
    )
    summary = SitemapSummaryResponse(site="oneporn", total=31000, pages=7, limit=5000, lastmod=now)
    page = SitemapVideosPageResponse(site="oneporn", page=1, limit=5000, total=31000, pages=7, items=[item])
    assert summary.pages == 7
    assert page.items[0].slug == "sample-video"


def test_as_scene_preserves_details():
    scene = _as_scene(
        {
            "source": "tpdb",
            "id": "abc-123",
            "title": "Test Scene",
            "date": "2026-10-01",
            "details": "Detailed scene plot summary.",
            "studio_name": "Studio X",
            "performers": [{"name": "Jane Doe", "gender": "FEMALE"}],
            "tags": ["HD"],
        }
    )
    assert scene["details"] == "Detailed scene plot summary."
    assert scene["date"] == "2026-10-01"
