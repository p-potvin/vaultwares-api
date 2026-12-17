"""Predicted categories from the vision lab: label matching, payload limits, search text order."""

import re

import pytest
from pydantic import ValidationError

from app.routers.promking._models import BatchPredictedTagsRequest, VideoDetail
from app.routers.promking.ai.docs import build_video_doc
from app.routers.promking.predicted_tags import PREDICTED_SCHEMA, VERDICTS_SQL, resolve_labels, router, slugify


def cat(id, name, slug=None, merged=None, disabled=False, undesirable=False, deleted=None):
    return {"id": id, "name": name, "slug": slug or slugify(name), "merged_into_id": merged,
            "disabled": disabled, "undesirable": undesirable, "deleted_at": deleted}


def test_labels_match_name_case_insensitively_then_slug():
    rows = [cat(1, "Red Hair"), cat(2, "Outdoor", slug="outdoors-sex")]
    assert resolve_labels(["red hair", "outdoor", "outdoors sex"], rows) == {
        "red hair": 1, "outdoor": 2, "outdoors sex": 2,
    }


def test_merged_categories_resolve_to_their_target():
    rows = [cat(1, "Redhead", merged=3), cat(3, "Red Hair")]
    assert resolve_labels(["redhead"], rows) == {"redhead": 3}


def test_unusable_categories_are_never_predicted():
    rows = [cat(1, "Kitchen", disabled=True), cat(2, "Office", undesirable=True),
            cat(3, "Pool", deleted="2026-01-01"), cat(4, "Beach", merged=1)]
    assert resolve_labels(["kitchen", "office", "pool", "beach", "unknown"], rows) == {}


def test_merge_loops_do_not_hang():
    rows = [cat(1, "A", merged=2), cat(2, "B", merged=1)]
    assert resolve_labels(["a"], rows) in ({}, {"a": 1}, {"a": 2})


def test_payload_limits():
    ok = {"model": "embeddinggemma-2:picture#v388", "items": [{"video_id": 1, "tags": [{"label": "x", "score": 0.9}]}]}
    assert BatchPredictedTagsRequest(**ok).replace is True
    for bad in (
        {"model": "has space"},
        {"model": ""},
        {"items": []},
        {"items": [{"video_id": 1, "tags": [{"label": "x", "score": 1.5}]}]},
        {"items": [{"video_id": 1, "tags": [{"label": "", "score": 0.5}]}]},
        {"items": [{"video_id": 1, "tags": [{"label": "x", "score": 0.5}] * 41}]},
    ):
        with pytest.raises(ValidationError):
            BatchPredictedTagsRequest(**{**ok, **bad})


def test_predictions_follow_human_tags_in_the_search_text():
    doc = build_video_doc(title="T", description="", studios=[], pornstars=[], categories=["Outdoor"],
                          scene_data={"tags": [{"name": "Red Hair"}]},
                          predicted_categories=["Beach", "outdoor"])
    assert "Tags: Outdoor, Red Hair, Beach" in doc


def test_video_detail_keeps_predictions_apart():
    d = VideoDetail(id=1, title="t", slug="t", thumbnail_url=None, preview_url=None, duration_seconds=None,
                    views=0, created_at="2026-12-12T00:00:00Z", updated_at="2026-12-12T00:00:00Z",
                    source="s", source_url="u", embed_url="e", embed_type="mp4",
                    categories=[{"id": 1, "name": "A", "slug": "a"}],
                    predicted_categories=[{"id": 2, "name": "B", "slug": "b", "score": 0.91}])
    assert [c.slug for c in d.categories] == ["a"]
    assert d.predicted_categories[0].score == 0.91


def test_schema_keeps_rejections_and_cascades():
    s = PREDICTED_SCHEMA.lower()
    assert "create table if not exists video_predicted_categories" in s
    assert "rejected_at" in s and s.count("on delete cascade") == 2
    assert "primary key (video_id, category_id)" in s


def test_verdicts_route_is_read_only_admin_and_keyset_paged():
    route = next(r for r in router.routes if r.path.endswith("/batch/predicted-categories/verdicts"))
    assert route.methods == {"GET"}
    deps = [d.call.__name__ for d in route.dependant.dependencies]
    assert "require_admin" in deps
    s = " ".join(VERDICTS_SQL.lower().split())
    assert s.startswith("select") and not re.search(r"\b(insert|update|delete)\b", s)
    assert "(p.video_id, p.category_id) > ($1::int, $2::int)" in s
    assert "order by p.video_id, p.category_id" in s and "limit $6" in s
    assert "'rejected'" in s and "'confirmed'" in s and "'open'" in s
