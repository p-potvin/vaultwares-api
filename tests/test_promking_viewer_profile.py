from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.routers.promking import auth, broaden, viewer_profile


# ── sessions / login identifiers ───────────────────────────────────────────

def test_session_ttl_default_and_remember():
    assert auth.session_ttl(False) == 30 * 86400
    assert auth.session_ttl(True) == 180 * 86400


def test_refreshed_ttl_keeps_the_issued_window():
    assert auth.refreshed_ttl(None) == auth.SESSION_TTL_S
    assert auth.refreshed_ttl(14400) == auth.SESSION_TTL_S  # old 4 h token
    assert auth.refreshed_ttl(auth.SESSION_TTL_S) == auth.SESSION_TTL_S
    assert auth.refreshed_ttl(auth.REMEMBER_TTL_S) == auth.REMEMBER_TTL_S


def test_username_rules():
    assert auth.validate_username("  clopeux ") == "clopeux"
    assert auth.validate_username("a.b-c_9") == "a.b-c_9"
    for bad in ("ab", "x@y.com", "-lead", "has space", "a" * 33):
        with pytest.raises(HTTPException):
            auth.validate_username(bad)
    assert auth.normalize_identifier("  Me@Example.COM ") == "me@example.com"


def test_login_request_accepts_legacy_email_field():
    req = auth.PromKingLoginRequest(email="x@y.com", password="secret123")
    assert req.identifier is None and req.email == "x@y.com" and req.remember is False


@pytest.mark.anyio
async def test_me_refresh_uses_presented_window():
    res = await auth.me(current_user={
        "id": 1, "email": "x@y.com", "role": "viewer", "created_at": None,
        "preferences": {}, "_token_ttl": auth.REMEMBER_TTL_S,
    })
    assert res.expires_in == auth.REMEMBER_TTL_S and res.token


# ── watched rule / stats helpers ───────────────────────────────────────────

def test_watch_threshold_is_clamped_quarter():
    assert viewer_profile.watch_threshold_seconds(None) == 60
    assert viewer_profile.watch_threshold_seconds(60) == 30        # 15 s → floor
    assert viewer_profile.watch_threshold_seconds(400) == 100      # quarter
    assert viewer_profile.watch_threshold_seconds(3600) == 120     # ceiling


def test_is_watched_needs_a_play_and_time():
    kw = dict(duration_seconds=600)
    assert not viewer_profile.is_watched(starts=0, watch_seconds=0, completed=False, **kw)
    assert not viewer_profile.is_watched(starts=1, watch_seconds=20, completed=False, **kw)
    assert viewer_profile.is_watched(starts=1, watch_seconds=120, completed=False, **kw)
    assert viewer_profile.is_watched(starts=1, watch_seconds=5, completed=True, **kw)


def test_longest_streak():
    d = date(2026, 12, 1)
    days = [d, d + timedelta(days=1), d + timedelta(days=2), d + timedelta(days=5), d + timedelta(days=6)]
    assert viewer_profile.longest_streak(days) == 3
    assert viewer_profile.longest_streak([]) == 0


# ── broaden shelf ──────────────────────────────────────────────────────────

def test_band_filter_prefers_middle_band_then_tops_up():
    ns = [{"sim": s} for s in (0.95, 0.9, 0.8, 0.7, 0.6, 0.5)]
    assert [n["sim"] for n in broaden.band_filter(ns)] == [0.8, 0.7, 0.6]
    sparse = [{"sim": s} for s in (0.97, 0.7, 0.4, 0.3)]
    got = [n["sim"] for n in broaden.band_filter(sparse)]
    assert got[:3] == [0.7, 0.4, 0.3] and 0.97 in got


def test_popularity_damping_favours_long_tail():
    assert broaden.damp_popularity(0.7, 5) > broaden.damp_popularity(0.7, 500)


def test_mmr_spreads_seeds_and_caps_per_anchor():
    cands = [
        {"id": 1, "anchor_id": 10, "score_norm": 1.0},
        {"id": 2, "anchor_id": 10, "score_norm": 0.99},
        {"id": 3, "anchor_id": 20, "score_norm": 0.8},
        {"id": 4, "anchor_id": 10, "score_norm": 0.7},
        {"id": 5, "anchor_id": 10, "score_norm": 0.6},
    ]
    pair = {(1, 2): 0.98}  # 2 is a near-clone of 1
    picked = broaden.mmr_select(cands, pair, k=4, per_anchor=3)
    ids = [p["id"] for p in picked]
    assert ids[0] == 1 and ids[1] == 3          # clone pushed back by redundancy
    assert sum(1 for p in picked if p["anchor_id"] == 10) <= 3


def test_cap_diversity_one_per_seed_two_per_studio():
    items = [
        {"id": 1, "_seed": "p:1", "_studio": "a"},
        {"id": 2, "_seed": "p:1", "_studio": "b"},
        {"id": 3, "_seed": "p:2", "_studio": "a"},
        {"id": 4, "_seed": "p:3", "_studio": "a"},
        {"id": 5, "_seed": "s:9", "_studio": "c"},
    ]
    assert [i["id"] for i in broaden.cap_diversity(items, size=10)] == [1, 3, 5]


def test_cache_staleness():
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    fresh = now - timedelta(hours=2)
    assert not broaden.is_stale(fresh, 10, 15, now)
    assert broaden.is_stale(fresh, 10, 20, now)
    assert broaden.is_stale(now - timedelta(hours=25), 10, 10, now)
    assert broaden.is_stale(None, 0, 0, now)


def test_neighbor_index_finds_the_similar_entity():
    ids = [1, 2, 3, 4]
    counts = {1: 4, 2: 4, 3: 4, 4: 4}
    # 1 and 2 share categories 100/101; 3 and 4 share 200/201.
    cat_rows = [(1, 100, 3), (1, 101, 1), (2, 100, 3), (2, 101, 1), (3, 200, 4), (3, 201, 2), (4, 200, 4), (4, 201, 2)]
    cross_rows = [(1, 7, 4), (2, 7, 3), (3, 8, 4), (4, 8, 4)]
    mat = broaden.build_vectors(ids, cat_rows, cross_rows, counts)
    edges = broaden.top_k_neighbors(mat, ids, k=2)
    best = {e: nb for e, nb, _s, r in edges if r == 1}
    assert best == {1: 2, 2: 1, 3: 4, 4: 3}
    assert all(e != nb for e, nb, _s, _r in edges)
