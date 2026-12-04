"""Scene matching for imported videos: title must relate, independent evidence must back it, ties are refused."""

import asyncio

import pytest

from app.routers.promking import tpdb


def _scene(sid, title, studio=None, performers=(), duration=None):
    return {"id": sid, "title": title, "site": {"name": studio} if studio else None,
            "performers": [{"name": p} for p in performers], "tags": [{"name": "Blonde"}], "duration": duration}


def test_score_title_and_evidence():
    s = _scene("stashdb:1", "Shower Power", "Brazzers", ["Nicole Aniston"], 1800)
    assert tpdb.score_scene(s, "Shower Power", "Shower Power", ["Nicole Aniston"], "Brazzers", 1810) == (10, 55)
    assert tpdb.score_scene(s, "Totally Different", "Totally Different", ["Nicole Aniston"], None, None) == (0, 25)
    # without performer hints, a credited performer named in the title counts
    assert tpdb.score_scene(s, "Nicole Aniston Shower Power", "Shower Power", [], None, None)[1] == 15


def test_duration_tolerance():
    s = _scene("tpdb:2", "Late Night", duration=2000)
    assert tpdb.score_scene(s, "Late Night", "Late Night", [], None, 2090)[1] == 10   # within 5 %
    assert tpdb.score_scene(s, "Late Night", "Late Night", [], None, 2300)[1] == 0


def _run(monkeypatch, items, **kw):
    async def fake_request(client, kind, params):
        return {"data": items}

    async def fake_details(client, scene):
        return scene

    monkeypatch.setattr(tpdb, "_catalog_request", fake_request)
    monkeypatch.setattr(tpdb, "_enrich_scene_details", fake_details)
    return asyncio.run(tpdb.fetch_tpdb_tags(**kw))


def test_title_alone_is_not_enough(monkeypatch):
    items = [_scene("stashdb:1", "Amateur", "ATK Exotics")]
    assert _run(monkeypatch, items, title="Amateur", performer_hints=["Vanessa Scott"]) is None


def test_match_with_performer(monkeypatch):
    items = [_scene("stashdb:1", "Pretty", "Stunning 18", ["Someone Else"]),
             _scene("stashdb:2", "Pretty", "Girls Out West", ["Nova Hawthorne"])]
    out = _run(monkeypatch, items, title="Pretty", performer_hints=["Nova Hawthorne"], studio_hint="GirlsOutWest")
    assert out and out["_scene"]["id"] == "stashdb:2"
    assert out["studios"] == ["Girls Out West"] and out["performers"] == ["Nova Hawthorne"]


def test_same_scene_in_both_catalogs_is_not_a_tie(monkeypatch):
    a = {**_scene("tpdb:7", "Late Night Fuck", "Lani Lust", ["Skylar Vox"]), "source": "tpdb", "date": "2024-01-02"}
    b = {**_scene("stashdb:7", "Late Night Fuck", "Lani Lust", ["Skylar Vox"]), "source": "stashdb", "date": "2024-01-02"}
    out = _run(monkeypatch, [a, b], title="Late Night Fuck", performer_hints=["Skylar Vox"])
    assert out and out["_scene"]["id"] == "stashdb:7"


def test_tie_is_refused(monkeypatch):
    items = [_scene("stashdb:1", "Late Night Fuck", "Nathan Bronson", performers=["Skylar Vox"]),
             _scene("tpdb:9", "Late Night Fuck", "Lani Lust", performers=["Skylar Vox"])]
    assert _run(monkeypatch, items, title="Late Night Fuck", performer_hints=["Skylar Vox"]) is None


def test_performer_name_title_gets_no_containment_credit():
    s = _scene("stashdb:3", "Sandra Soul", "Woodman Casting X", ["Sandra Soul"])
    title = "Pee Between Girls, Sandra Soul & Yulia Red, 4"
    assert tpdb.score_scene(s, title, title, ["Sandra Soul", "Julia Red"], None, None)[0] == 0
