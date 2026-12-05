"""Embedding document builders for Prom-King videos, pornstars and studios."""

import json

from app.routers.promking.ai.docs import (
    build_pornstar_doc,
    build_video_doc,
    is_described,
    parse_performer_description,
    parse_scene_data,
    pick_refs,
)
from app.routers.promking.ai.entities import entity_export_item


def test_parse_scene_data_handles_objects_and_double_encoded_strings():
    obj = {"details": "A synopsis", "tags": [{"name": "Redhead"}]}
    assert parse_scene_data(obj) is obj
    assert parse_scene_data(json.dumps(obj)) == obj
    assert parse_scene_data(json.dumps(json.dumps(obj))) == obj
    assert parse_scene_data("not json") is None
    assert parse_scene_data(None) is None


def test_video_doc_v2_tags_first_one_description():
    catalogue = {"details": "She meets him at the beach.", "tags": [{"name": "Outdoor"}, {"name": "outdoor"},
                                                                      {"name": "Blonde"}]}
    doc = build_video_doc(title="Beach Day", description="Short.", studios=["S"], pornstars=["P", "P"],
                          categories=["Blonde"], scene_data=catalogue)
    assert doc.splitlines() == [
        "Beach Day", "Tags: Blonde, Outdoor", "Performers: P", "Studio: S", "She meets him at the beach.",
    ]
    raw_tpdb = json.dumps({"description": "Raw TPDB synopsis", "tags": [{"id": 1, "name": "Blonde"}]})
    doc2 = build_video_doc(title="T", description="", studios=[], pornstars=[], categories=[], scene_data=raw_tpdb)
    assert doc2.splitlines() == ["T", "Tags: Blonde", "Raw TPDB synopsis"]


def test_video_doc_drops_boilerplate_and_caps_length():
    ad = "The best OnlyFans leaks are available for free at NotFans. Visit us to start watching"
    assert build_video_doc(title="T", description=ad, studios=[], pornstars=[], categories=[], scene_data=None) == "T"
    assert not is_described("T")
    long_ = "word " * 300
    doc = build_video_doc(title="T", description=long_, studios=[], pornstars=[], categories=[], scene_data=None)
    assert len(doc.splitlines()[1]) <= 702 and doc.endswith("…") and is_described(doc)


def test_performer_template_keeps_facts_and_drops_filler():
    p = parse_performer_description(
        "Michael Fly is an adult performer (from CZ, born 1992, caucasian ethnicity) with 1,278 cataloged scenes. "
        "Also credited as Ben Rasgar, Benecky."
    )
    assert p == {"facts": ["From CZ", "Born 1992", "Ethnicity: caucasian"], "aliases": ["Ben Rasgar", "Benecky"], "prose": ""}
    assert parse_performer_description("Laia is an adult performer with 13 cataloged scenes.") == {
        "facts": [], "aliases": [], "prose": ""}
    assert parse_performer_description("A real bio.")["prose"] == "A real bio."
    middle = parse_performer_description("X is an adult performer (from US, born 1990, middle_eastern ethnicity) with 2 cataloged scenes.")
    assert middle["facts"][-1] == "Ethnicity: middle eastern"


def test_entity_docs_and_export_item():
    doc = build_pornstar_doc(
        name="Holly Day", gender="female",
        description="Holly Day is an adult performer (from AU, born 2001, caucasian ethnicity) with 78 cataloged scenes.",
        studios=["A"], categories=["Teen"], tags=["Redhead"], costars=["B"], titles=["One", "Two"],
    )
    assert doc.splitlines() == [
        "Holly Day", "Adult performer (female)", "From AU. Born 2001. Ethnicity: caucasian.",
        "Studios: A", "Categories: Teen", "Tags: Redhead", "Often with: B", "Scenes: One; Two",
    ]
    assert "cataloged" not in doc
    assert entity_export_item("pornstar", {"id": 1, "name": "X", "video_count": 0}) is None
    assert entity_export_item("studio", {"id": 5, "name": "Milfy", "video_count": 3}) is None  # never embedded
    item = entity_export_item("pornstar", {
        "id": 5, "name": "Holly Day", "gender": "female", "description": None, "video_count": 3,
        "refs": [{"src": "stashdb", "rid": "u1", "n": 1}, {"src": "stashdb", "rid": "u2", "n": 7}],
    })
    assert item["kind"] == "pornstar" and item["entity_id"] == 5 and item["video_count"] == 3
    assert item["refs"][0] == {"source": "stashdb", "id": "u2"}
    assert item["sites"] == ["fxv", "oneporn", "sexyprn"]
    assert item["text"].splitlines()[:2] == ["Holly Day", "Adult performer (female)"]


def test_pick_refs_dedupes_and_limits():
    rows = [{"src": "tpdb", "rid": "a", "n": 1}, {"src": "tpdb", "rid": "a", "n": 1},
            {"src": "stashdb", "rid": "b", "n": 5}, {"src": "", "rid": "c", "n": 9}]
    assert pick_refs(rows) == [{"source": "stashdb", "id": "b"}, {"source": "tpdb", "id": "a"}]
