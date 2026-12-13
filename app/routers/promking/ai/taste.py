"""Tailnet-only taste profile extraction, clustering, caching, and For You recommendations."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from .._models import Site
from ..db import get_pool
from . import raggae_client
from .hydrate import hydrate_videos_by_ids
from .tailnet import optional_viewer_id, require_tailnet

router = APIRouter(prefix="/taste", tags=["promking:ai:taste"])

PROFILE_TTL_S = 12 * 3600
HALF_LIFE_DAYS = 30.0


def decay_weight(base_weight: float, age_days: float, floor: float = 0.0) -> float:
    """Exponential 30-day half-life decay with optional floor."""
    if base_weight <= 0:
        return 0.0
    factor = 0.5 ** (max(0.0, age_days) / HALF_LIFE_DAYS)
    return max(floor, base_weight * factor)


def apply_diversity_cap(
    items: list[dict[str, Any]],
    *,
    max_per_entity: int = 2,
    window: int = 10,
) -> list[dict[str, Any]]:
    """Keep feed diverse by capping any single studio or performer in a sliding window."""
    if not items:
        return []
    out: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []

    def _entities(item: dict[str, Any]) -> list[str]:
        ents = [f"s:{s['slug']}" for s in (item.get("studios") or [])[:1] if s.get("slug")]
        ents.extend(f"p:{p['slug']}" for p in (item.get("pornstars") or [])[:2] if p.get("slug"))
        return ents

    for item in items:
        recent = out[-window:]
        counts: dict[str, int] = {}
        for r in recent:
            for e in _entities(r):
                counts[e] = counts.get(e, 0) + 1
        ents = _entities(item)
        if any(counts.get(e, 0) >= max_per_entity for e in ents):
            deferred.append(item)
        else:
            out.append(item)

    out.extend(deferred)
    return out


def _resolve_profile_key(request: Request, anon_id: Optional[str]) -> tuple[str, Optional[int], Optional[str]]:
    uid = optional_viewer_id(request)
    if uid is not None:
        return f"user:{uid}", uid, anon_id
    clean_anon = (anon_id or "").strip()
    if clean_anon:
        return f"anon:{clean_anon}", None, clean_anon
    raise HTTPException(status_code=400, detail="Sign in or pass anon_id")


SIGNAL_RULES = {
    "favourite": {"base": 3.0, "floor": 0.45},
    "like": {"base": 2.5, "floor": 0.0},
    "dislike": {"effect": "excluded; every term on the video gets -2.0"},
    "dismissal": {"effect": "excluded; every term on the video gets -2.0"},
    "play": {
        "completed_or_70pct": 2.0,
        "25pct_or_120s": "0.5 + min(1, ratio)",
        "15s": 0.25,
        "under_15s": 0.0,
    },
    "merge": "a video's weight is the max over its signals, not the sum",
}


async def _gather_signals(
    user_id: Optional[int],
    anon_id: Optional[str],
    profile_key: str,
    events: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Positive per-video weights, negatives and counts.

    Pass `events` to also collect every raw signal with its weight breakdown
    (the Taste Profile debug view).
    """
    now = datetime.now(timezone.utc)
    pool = await get_pool()
    pos_weights: dict[int, float] = {}
    pos_source: dict[int, str] = {}
    neg_ids: set[int] = set()
    watched_ids: set[int] = set()
    counts = {"favourites": 0, "likes": 0, "dislikes": 0, "plays": 0, "dismissals": 0}

    def _record(kind: str, vid: int, created: Any, base: float, weight: float, **extra: Any) -> None:
        if weight > pos_weights.get(vid, 0.0):
            pos_weights[vid] = weight
            pos_source[vid] = kind
        if events is not None:
            age = max(0.0, (now - created).total_seconds() / 86400.0) if created else 0.0
            events.append({
                "type": kind, "video_id": vid,
                "at": created.isoformat() if created else None,
                "age_days": round(age, 2), "base": round(base, 3),
                "decay": round(0.5 ** (age / HALF_LIFE_DAYS), 4),
                "weight": round(weight, 4), **extra,
            })

    async with pool.acquire() as conn:
        if user_id is not None:
            fav_rows = await conn.fetch(
                "SELECT video_id, created_at FROM favourites WHERE user_id = $1",
                user_id,
            )
            for r in fav_rows:
                vid = int(r["video_id"])
                counts["favourites"] += 1
                age = max(0.0, (now - r["created_at"]).total_seconds() / 86400.0) if r["created_at"] else 0.0
                _record("favourite", vid, r["created_at"], 3.0, decay_weight(3.0, age, floor=0.45))

        if user_id is not None or anon_id:
            react_rows = await conn.fetch(
                """
                SELECT video_id, reaction_type, created_at
                  FROM video_reactions
                 WHERE ($1::int IS NOT NULL AND user_id = $1)
                    OR ($2::text IS NOT NULL AND anon_id = $2)
                """,
                user_id,
                anon_id,
            )
            for r in react_rows:
                vid = int(r["video_id"])
                rtype = str(r["reaction_type"] or "").lower()
                if rtype == "like":
                    counts["likes"] += 1
                    age = max(0.0, (now - r["created_at"]).total_seconds() / 86400.0) if r["created_at"] else 0.0
                    _record("like", vid, r["created_at"], 2.5, decay_weight(2.5, age))
                elif rtype == "dislike":
                    counts["dislikes"] += 1
                    neg_ids.add(vid)
                    if events is not None:
                        events.append({"type": "dislike", "video_id": vid,
                                       "at": r["created_at"].isoformat() if r["created_at"] else None,
                                       "weight": -2.0})

            # The player sends a start row (0 s) and then progress rows holding
            # the seconds watched since the previous one, so a viewing is the
            # SUM of a video's rows, not any single row.
            play_rows = await conn.fetch(
                """
                SELECT vp.video_id,
                       COALESCE(SUM(vp.duration_watched), 0) AS duration_watched,
                       COALESCE(MAX(vp.completed), 0) AS completed,
                       MAX(vp.created_at) AS created_at,
                       COUNT(*) FILTER (WHERE COALESCE(vp.duration_watched, 0) = 0) AS starts,
                       MAX(v.duration_seconds) AS duration_seconds
                  FROM video_plays vp
                  JOIN videos v ON v.id = vp.video_id
                 WHERE ($1::int IS NOT NULL AND vp.user_id = $1)
                    OR ($2::text IS NOT NULL AND vp.anon_id = $2)
                 GROUP BY vp.video_id
                """,
                user_id,
                anon_id,
            )
            for r in play_rows:
                vid = int(r["video_id"])
                watched_ids.add(vid)
                counts["plays"] += max(1, int(r["starts"] or 0))
                dur_w = float(r["duration_watched"] or 0.0)
                dur_t = float(r["duration_seconds"] or 0.0)
                ratio = (dur_w / dur_t) if dur_t > 0 else 0.0
                if r["completed"] or ratio >= 0.70:
                    base = 2.0
                elif ratio >= 0.25 or dur_w >= 120.0:
                    base = 0.5 + min(1.0, ratio)
                elif dur_w >= 15.0:
                    base = 0.25
                else:
                    base = 0.0
                age = max(0.0, (now - r["created_at"]).total_seconds() / 86400.0) if r["created_at"] else 0.0
                _record(
                    "play", vid, r["created_at"], base,
                    decay_weight(base, age) if base > 0 else 0.0,
                    watched_s=int(dur_w), duration_s=int(dur_t), ratio=round(ratio, 3),
                    completed=bool(r["completed"]), starts=int(r["starts"] or 0),
                )

        try:
            dis_rows = await conn.fetch(
                "SELECT video_id, created_at FROM taste_dismissals WHERE profile_key = $1",
                profile_key,
            )
            for r in dis_rows:
                counts["dismissals"] += 1
                neg_ids.add(int(r["video_id"]))
                if events is not None:
                    events.append({"type": "dismissal", "video_id": int(r["video_id"]),
                                   "at": r["created_at"].isoformat() if r["created_at"] else None,
                                   "weight": -2.0})
        except Exception:
            pass

    for nid in neg_ids:
        pos_weights.pop(nid, None)
        pos_source.pop(nid, None)
    pos_weights = {vid: w for vid, w in pos_weights.items() if w > 0}

    return {
        "pos_weights": pos_weights,
        "pos_source": pos_source,
        "neg_ids": sorted(neg_ids),
        "watched_ids": sorted(watched_ids),
        "counts": counts,
    }


async def _compute_taxonomy_affinities(
    pos_weights: dict[int, float],
    neg_ids: list[int],
) -> dict[str, Any]:
    all_ids = list(set(pos_weights.keys()) | set(neg_ids))
    if not all_ids:
        return {"pornstars": {}, "studios": {}, "categories": {}, "video_terms": {}}

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT v.id,
                   (SELECT array_agg(DISTINCT p.slug || '|' || p.name) FROM video_pornstars vp JOIN pornstars p ON p.id = vp.pornstar_id WHERE vp.video_id = v.id AND p.deleted_at IS NULL AND p.disabled = false) AS pornstars,
                   (SELECT array_agg(DISTINCT s.slug || '|' || s.name) FROM video_studios vs JOIN studios s ON s.id = vs.studio_id WHERE vs.video_id = v.id AND s.deleted_at IS NULL AND s.disabled = false) AS studios,
                   (SELECT array_agg(DISTINCT c.slug || '|' || c.name) FROM video_categories vc JOIN categories c ON c.id = vc.category_id WHERE vc.video_id = v.id AND c.deleted_at IS NULL AND c.disabled = false) AS categories
              FROM videos v
             WHERE v.id = ANY($1::int[])
            """,
            all_ids,
        )

    p_scores: dict[str, dict[str, Any]] = {}
    s_scores: dict[str, dict[str, Any]] = {}
    c_scores: dict[str, dict[str, Any]] = {}
    video_terms: dict[int, dict[str, list[str]]] = {}

    def _acc(bucket: dict[str, dict[str, Any]], raw_list: list[str] | None, delta: float) -> list[str]:
        slugs: list[str] = []
        for entry in raw_list or []:
            if "|" not in entry:
                continue
            slug, name = entry.split("|", 1)
            slugs.append(slug)
            cur = bucket.setdefault(slug, {"slug": slug, "name": name, "score": 0.0})
            cur["score"] += delta
        return slugs

    neg_set = set(neg_ids)
    for r in rows:
        vid = int(r["id"])
        delta = -2.0 if vid in neg_set else pos_weights.get(vid, 0.0)
        p_slugs = _acc(p_scores, r["pornstars"], delta)
        s_slugs = _acc(s_scores, r["studios"], delta)
        c_slugs = _acc(c_scores, r["categories"], delta)
        video_terms[vid] = {"pornstars": p_slugs, "studios": s_slugs, "categories": c_slugs}

    def _normalize(bucket: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        max_pos = max((v["score"] for v in bucket.values() if v["score"] > 0), default=1.0)
        out = {}
        for slug, info in bucket.items():
            norm = max(-1.0, min(1.0, info["score"] / max_pos))
            out[slug] = {"slug": slug, "name": info["name"], "score": round(norm, 4)}
        return out

    return {
        "pornstars": _normalize(p_scores),
        "studios": _normalize(s_scores),
        "categories": _normalize(c_scores),
        "video_terms": video_terms,
    }


def _label_cluster(member_ids: list[int], video_terms: dict[int, dict[str, list[str]]], tax: dict[str, Any]) -> str:
    freq: dict[str, float] = {}
    names: dict[str, str] = {}
    for vid in member_ids:
        vt = video_terms.get(vid) or {}
        for kind, weight in (("categories", 1.2), ("studios", 1.0), ("pornstars", 0.7)):
            for slug in vt.get(kind) or []:
                info = tax[kind].get(slug)
                if info:
                    freq[f"{kind}:{slug}"] = freq.get(f"{kind}:{slug}", 0.0) + weight
                    names[f"{kind}:{slug}"] = info["name"]
    top = sorted(freq.items(), key=lambda kv: kv[1], reverse=True)[:3]
    if not top:
        return "Mixed Vibe"
    return " · ".join(names[k] for k, _ in top)


async def _build_and_cache_profile(
    profile_key: str,
    site: Site,
    user_id: Optional[int],
    anon_id: Optional[str],
) -> dict[str, Any]:
    sig = await _gather_signals(user_id, anon_id, profile_key)
    pos_weights: dict[int, float] = sig["pos_weights"]
    neg_ids: list[int] = sig["neg_ids"]
    tax = await _compute_taxonomy_affinities(pos_weights, neg_ids)
    video_terms = tax.pop("video_terms")

    clusters: list[dict[str, Any]] = []
    anti_b64: Optional[str] = None
    embedded_pos = 0
    if pos_weights:
        try:
            st, data = await raggae_client.post_json(
                "/v1/promking/taste/build",
                {
                    "positive_items": [{"video_id": vid, "weight": w} for vid, w in pos_weights.items()],
                    "negative_ids": neg_ids,
                    "max_clusters": 6,
                },
                timeout=15.0,
            )
            if st == 200 and isinstance(data, dict):
                anti_b64 = data.get("anti_centroid_b64")
                embedded_pos = int(data.get("embedded_positive_count") or 0)
                for cl in data.get("clusters") or []:
                    cl_vids = [int(v) for v in (cl.get("video_ids") or [])]
                    clusters.append({
                        "id": int(cl["id"]),
                        "label": _label_cluster(cl_vids, video_terms, tax),
                        "weight_share": float(cl["weight_share"]),
                        "centroid_b64": cl["centroid_b64"],
                        "sample_count": len(cl_vids),
                    })
        except raggae_client.RaggaeOfflineError:
            pass

    top_pornstars = sorted([v for v in tax["pornstars"].values() if v["score"] > 0], key=lambda x: x["score"], reverse=True)[:12]
    top_studios = sorted([v for v in tax["studios"].values() if v["score"] > 0], key=lambda x: x["score"], reverse=True)[:10]
    top_categories = sorted([v for v in tax["categories"].values() if v["score"] > 0], key=lambda x: x["score"], reverse=True)[:12]

    # Precompute fallback candidate IDs from top taxonomy affinities for offline resilience
    fallback_ids: list[int] = []
    top_p_slugs = [p["slug"] for p in top_pornstars[:5]]
    top_c_slugs = [c["slug"] for c in top_categories[:5]]
    if top_p_slugs or top_c_slugs:
        pool = await get_pool()
        async with pool.acquire() as conn:
            fb_rows = await conn.fetch(
                """
                SELECT DISTINCT v.id, v.views
                  FROM videos v
                  LEFT JOIN video_pornstars vp ON vp.video_id = v.id
                  LEFT JOIN pornstars p ON p.id = vp.pornstar_id
                  LEFT JOIN video_categories vc ON vc.video_id = v.id
                  LEFT JOIN categories c ON c.id = vc.category_id
                 WHERE v.disabled_at IS NULL AND v.is_onlyfans = false
                   AND (p.slug = ANY($1::text[]) OR c.slug = ANY($2::text[]))
                 ORDER BY v.views DESC NULLS LAST
                 LIMIT 120
                """,
                top_p_slugs,
                top_c_slugs,
            )
            fallback_ids = [int(r["id"]) for r in fb_rows]

    profile_json = {
        "clusters": clusters,
        "anti_centroid_b64": anti_b64,
        "embedded_positive_count": embedded_pos,
        "top_pornstars": top_pornstars,
        "top_studios": top_studios,
        "top_categories": top_categories,
        "affinities": tax,
        "counts": sig["counts"],
        "watched_ids": sig["watched_ids"],
        "negative_ids": neg_ids,
        "fallback_ids": fallback_ids,
    }

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO user_taste_profiles (profile_key, site, profile_json, built_at, dirty)
                VALUES ($1, $2, $3, now(), false)
                ON CONFLICT (profile_key, site) DO UPDATE SET
                    profile_json = excluded.profile_json,
                    built_at = now(),
                    dirty = false
                """,
                profile_key,
                site,
                profile_json,
            )
    except Exception:
        pass

    return {**profile_json, "built_at": datetime.now(timezone.utc).isoformat(), "stale": False}


async def _load_or_build_profile(
    request: Request,
    site: Site,
    anon_id: Optional[str],
    force_rebuild: bool = False,
) -> tuple[str, dict[str, Any]]:
    profile_key, uid, clean_anon = _resolve_profile_key(request, anon_id)
    if not force_rebuild:
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT profile_json, built_at, dirty FROM user_taste_profiles WHERE profile_key = $1 AND site = $2",
                    profile_key,
                    site,
                )
            if row and not row["dirty"] and row["built_at"]:
                age_s = (datetime.now(timezone.utc) - row["built_at"]).total_seconds()
                if age_s < PROFILE_TTL_S:
                    pj = row["profile_json"]
                    if isinstance(pj, dict):
                        return profile_key, {**pj, "built_at": row["built_at"].isoformat(), "stale": False}
        except Exception:
            pass
    built = await _build_and_cache_profile(profile_key, site, uid, clean_anon)
    return profile_key, built


@router.get("/profile")
async def get_taste_profile(
    request: Request,
    site: Site = Query(...),
    anon_id: Optional[str] = Query(None),
    _ip: str = Depends(require_tailnet),
):
    profile_key, prof = await _load_or_build_profile(request, site, anon_id, force_rebuild=False)
    return {
        "profile_key": profile_key,
        "site": site,
        "built_at": prof.get("built_at"),
        "clusters": [
            {k: v for k, v in cl.items() if k != "centroid_b64"}
            for cl in (prof.get("clusters") or [])
        ],
        "top_pornstars": prof.get("top_pornstars") or [],
        "top_studios": prof.get("top_studios") or [],
        "top_categories": prof.get("top_categories") or [],
        "counts": prof.get("counts") or {},
        "embedded_positive_count": prof.get("embedded_positive_count") or 0,
    }


@router.post("/rebuild")
async def rebuild_taste_profile(
    request: Request,
    site: Site = Query(...),
    anon_id: Optional[str] = Query(None),
    _ip: str = Depends(require_tailnet),
):
    profile_key, prof = await _load_or_build_profile(request, site, anon_id, force_rebuild=True)
    return {
        "ok": True,
        "profile_key": profile_key,
        "built_at": prof.get("built_at"),
        "clusters": [
            {k: v for k, v in cl.items() if k != "centroid_b64"}
            for cl in (prof.get("clusters") or [])
        ],
        "counts": prof.get("counts") or {},
    }


@router.get("/for-you")
async def get_for_you(
    request: Request,
    site: Site = Query(...),
    anon_id: Optional[str] = Query(None),
    cluster: Optional[str] = Query(None),
    mode: Literal["for_you", "discover"] = Query("for_you"),
    exclude_watched: bool = Query(True),
    limit: int = Query(24, ge=1, le=60),
    offset: int = Query(0, ge=0),
    explain: bool = Query(False, description="attach score_parts to each item (Taste Profile debug)"),
    _ip: str = Depends(require_tailnet),
):
    _key, prof = await _load_or_build_profile(request, site, anon_id, force_rebuild=False)
    clusters = prof.get("clusters") or []
    exclude_set = set(prof.get("negative_ids") or [])
    if exclude_watched:
        exclude_set.update(prof.get("watched_ids") or [])

    cluster_id: Optional[int] = int(cluster) if cluster is not None and cluster.isdigit() else None
    degraded = False
    vec_hits: list[dict[str, Any]] = []

    if clusters:
        try:
            st, data = await raggae_client.post_json(
                "/v1/promking/taste/recommend",
                {
                    "clusters": clusters,
                    "anti_centroid_b64": prof.get("anti_centroid_b64"),
                    "exclude_ids": list(exclude_set),
                    "k": 300,
                    "site": site,
                    "mode": mode,
                    "cluster_id": cluster_id,
                },
                timeout=12.0,
            )
            if st == 200 and isinstance(data, dict):
                vec_hits = data.get("results") or []
        except raggae_client.RaggaeOfflineError:
            degraded = True

    aff = prof.get("affinities") or {}
    p_aff = aff.get("pornstars") or {}
    s_aff = aff.get("studios") or {}
    c_aff = aff.get("categories") or {}

    if vec_hits:
        cand_ids = [int(h["video_id"]) for h in vec_hits]
        vec_map = {int(h["video_id"]): h for h in vec_hits}
    else:
        cand_ids = [vid for vid in (prof.get("fallback_ids") or []) if vid not in exclude_set]
        vec_map = {}

    # Cold start fallback: popular videos on site
    if not cand_ids:
        pool = await get_pool()
        async with pool.acquire() as conn:
            pop = await conn.fetch(
                "SELECT id FROM videos WHERE disabled_at IS NULL AND is_onlyfans = false ORDER BY views DESC NULLS LAST LIMIT 100"
            )
            cand_ids = [int(r["id"]) for r in pop if int(r["id"]) not in exclude_set]

    hydrated = await hydrate_videos_by_ids(cand_ids, site=site)
    cluster_labels = {int(c["id"]): c.get("label", "Taste Match") for c in clusters}
    now = datetime.now(timezone.utc)

    scored_items: list[dict[str, Any]] = []
    for vid in cand_ids:
        row = hydrated.get(vid)
        if not row:
            continue
        vh = vec_map.get(vid) or {}
        v_score = float(vh.get("vector_score") or 0.0)
        anti = float(vh.get("anti_score") or 0.0)
        cid = vh.get("cluster_id")

        # Taxonomy affinity bonus
        t_bonus_parts: list[float] = []
        reason_parts: list[str] = []
        if cid is not None and int(cid) in cluster_labels:
            reason_parts.append(cluster_labels[int(cid)])
        for p in (row.get("pornstars") or [])[:2]:
            sc = (p_aff.get(p.get("slug", "")) or {}).get("score", 0.0)
            if sc:
                t_bonus_parts.append(sc)
                if sc > 0.25 and len(reason_parts) < 2:
                    reason_parts.append(p["name"])
        for s in (row.get("studios") or [])[:1]:
            sc = (s_aff.get(s.get("slug", "")) or {}).get("score", 0.0)
            if sc:
                t_bonus_parts.append(sc)
        tax_score = sum(t_bonus_parts) / max(1, len(t_bonus_parts)) if t_bonus_parts else 0.0

        created = row.get("created_at")
        age_days = max(0.0, (now - created).total_seconds() / 86400.0) if isinstance(created, datetime) else 30.0
        freshness = math.exp(-age_days / 45.0)

        w_vec = 0.55 if mode == "discover" else 0.65
        w_tax = 0.20 if mode == "discover" else 0.25
        w_fresh = 0.25 if mode == "discover" else 0.10
        final_score = w_vec * v_score + w_tax * tax_score + w_fresh * freshness - 0.5 * anti

        item = {
            **row,
            "taste_score": round(final_score, 4),
            "reason": " · ".join(reason_parts) if reason_parts else "Recommended for you",
        }
        if explain:
            item["score_parts"] = {
                "vector": round(v_score, 4), "taxonomy": round(tax_score, 4),
                "freshness": round(freshness, 4), "anti": round(anti, 4),
                "weights": {"vector": w_vec, "taxonomy": w_tax, "freshness": w_fresh, "anti": -0.5},
                "contrib": {
                    "vector": round(w_vec * v_score, 4), "taxonomy": round(w_tax * tax_score, 4),
                    "freshness": round(w_fresh * freshness, 4), "anti": round(-0.5 * anti, 4),
                },
                "cluster_id": cid,
                "source": "vector" if vh else ("fallback" if prof.get("fallback_ids") else "popular"),
            }
        scored_items.append(item)

    scored_items.sort(key=lambda x: x["taste_score"], reverse=True)
    diversified = apply_diversity_cap(scored_items, max_per_entity=2, window=10)
    total = len(diversified)
    return {
        "mode": mode,
        "degraded": degraded,
        "total": total,
        "clusters": [
            {k: v for k, v in cl.items() if k != "centroid_b64"}
            for cl in clusters
        ],
        "items": diversified[offset:offset + limit],
    }


class DismissRequest(BaseModel):
    site: Site
    video_id: int
    anon_id: Optional[str] = None


@router.post("/dismiss")
async def dismiss_recommendation(
    request: Request,
    payload: DismissRequest,
    _ip: str = Depends(require_tailnet),
):
    profile_key, _uid, _anon = _resolve_profile_key(request, payload.anon_id)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO taste_dismissals (profile_key, video_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            profile_key,
            payload.video_id,
        )
        await conn.execute(
            "UPDATE user_taste_profiles SET dirty = true WHERE profile_key = $1 AND site = $2",
            profile_key,
            payload.site,
        )
    return {"ok": True}


class MergeAnonRequest(BaseModel):
    anon_id: str


@router.post("/merge-anon")
async def merge_anon_signals(
    request: Request,
    payload: MergeAnonRequest,
    _ip: str = Depends(require_tailnet),
):
    uid = optional_viewer_id(request)
    if uid is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    anon_id = payload.anon_id.strip()
    if not anon_id:
        return {"ok": True, "merged": 0}

    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE video_plays SET user_id = $1 WHERE anon_id = $2 AND user_id IS NULL",
            uid,
            anon_id,
        )
        await conn.execute(
            """
            UPDATE video_reactions vr
               SET user_id = $1
             WHERE vr.anon_id = $2
               AND vr.user_id IS NULL
               AND NOT EXISTS (
                 SELECT 1 FROM video_reactions ex
                  WHERE ex.video_id = vr.video_id AND ex.user_id = $1
               )
            """,
            uid,
            anon_id,
        )
        await conn.execute(
            """
            INSERT INTO taste_dismissals (profile_key, video_id)
            SELECT $1, video_id FROM taste_dismissals WHERE profile_key = $2
            ON CONFLICT DO NOTHING
            """,
            f"user:{uid}",
            f"anon:{anon_id}",
        )
        await conn.execute(
            "UPDATE user_taste_profiles SET dirty = true WHERE profile_key = $1",
            f"user:{uid}",
        )
    return {"ok": True}


# ── Taste Profile debug (tailnet /account tab) ─────────────────────────────

@router.get("/debug")
async def taste_debug(
    request: Request,
    site: Site = Query(...),
    anon_id: Optional[str] = Query(None),
    events_limit: int = Query(400, ge=10, le=2000),
    _ip: str = Depends(require_tailnet),
):
    """Everything the profile is made of, for eyeballing how the algorithm behaves.

    Recomputes signals and affinities live (no cache write), and reports the
    cached profile row alongside so drift between the two is visible.
    """
    profile_key, uid, clean_anon = _resolve_profile_key(request, anon_id)
    events: list[dict[str, Any]] = []
    sig = await _gather_signals(uid, clean_anon, profile_key, events=events)
    pos_weights: dict[int, float] = sig["pos_weights"]
    pos_source: dict[int, str] = sig["pos_source"]
    neg_ids: list[int] = sig["neg_ids"]
    tax = await _compute_taxonomy_affinities(pos_weights, neg_ids)
    video_terms: dict[int, dict[str, list[str]]] = tax.pop("video_terms")

    # Per-term raw contributions (before normalisation) and the videos behind them.
    neg_set = set(neg_ids)
    contrib: dict[str, dict[str, dict[str, Any]]] = {"pornstars": {}, "studios": {}, "categories": {}}
    for vid, terms in video_terms.items():
        delta = -2.0 if vid in neg_set else pos_weights.get(vid, 0.0)
        for kind in contrib:
            for slug in terms.get(kind) or []:
                c = contrib[kind].setdefault(slug, {"raw": 0.0, "videos": 0, "top": []})
                c["raw"] += delta
                c["videos"] += 1
                c["top"].append((delta, vid))

    def _term_rows(kind: str) -> list[dict[str, Any]]:
        out = []
        for slug, info in (tax.get(kind) or {}).items():
            c = contrib[kind].get(slug, {"raw": 0.0, "videos": 0, "top": []})
            top = sorted(c["top"], key=lambda t: abs(t[0]), reverse=True)[:5]
            out.append({
                **info, "raw": round(c["raw"], 4), "videos": c["videos"],
                "top_videos": [{"video_id": v, "delta": round(d, 4)} for d, v in top],
            })
        return sorted(out, key=lambda r: r["score"], reverse=True)

    # Which signal type carries the profile: weight share by winning signal.
    by_source: dict[str, dict[str, float]] = {}
    total_pos = sum(pos_weights.values()) or 1.0
    for vid, w in pos_weights.items():
        s = by_source.setdefault(pos_source.get(vid, "unknown"), {"videos": 0, "weight": 0.0})
        s["videos"] += 1
        s["weight"] += w
    for s in by_source.values():
        s["share"] = round(s["weight"] / total_pos, 4)
        s["weight"] = round(s["weight"], 4)

    # Titles for every video the payload mentions.
    mentioned = set(pos_weights) | set(neg_set) | {e["video_id"] for e in events}
    pool = await get_pool()
    async with pool.acquire() as conn:
        vrows = await conn.fetch(
            "SELECT id, slug, title, duration_seconds FROM videos WHERE id = ANY($1::int[])",
            list(mentioned),
        )
        cache_row = await conn.fetchrow(
            "SELECT profile_json, built_at, dirty FROM user_taste_profiles WHERE profile_key = $1 AND site = $2",
            profile_key,
            site,
        )
        table_counts = await conn.fetchrow(
            """
            SELECT (SELECT COUNT(*) FROM user_taste_profiles) AS profiles,
                   (SELECT COUNT(*) FROM user_taste_profiles WHERE dirty) AS dirty_profiles,
                   (SELECT COUNT(*) FROM taste_dismissals) AS dismissals
            """
        )
    videos = {int(r["id"]): {"slug": r["slug"], "title": r["title"], "duration_seconds": r["duration_seconds"]} for r in vrows}

    events.sort(key=lambda e: e.get("at") or "", reverse=True)
    for e in events:
        e.update(videos.get(e["video_id"], {}))

    cache: dict[str, Any] = {"exists": cache_row is not None}
    if cache_row is not None:
        pj = cache_row["profile_json"] if isinstance(cache_row["profile_json"], dict) else {}
        age_s = (datetime.now(timezone.utc) - cache_row["built_at"]).total_seconds() if cache_row["built_at"] else None
        cache.update({
            "built_at": cache_row["built_at"].isoformat() if cache_row["built_at"] else None,
            "age_s": round(age_s) if age_s is not None else None,
            "dirty": bool(cache_row["dirty"]),
            "fresh": bool(age_s is not None and age_s < PROFILE_TTL_S and not cache_row["dirty"]),
            "clusters": [{k: v for k, v in cl.items() if k != "centroid_b64"} for cl in (pj.get("clusters") or [])],
            "embedded_positive_count": pj.get("embedded_positive_count") or 0,
            "has_anti_centroid": bool(pj.get("anti_centroid_b64")),
            "fallback_ids": len(pj.get("fallback_ids") or []),
            "watched_ids": len(pj.get("watched_ids") or []),
            "negative_ids": len(pj.get("negative_ids") or []),
            "counts": pj.get("counts") or {},
        })

    top_videos = sorted(pos_weights.items(), key=lambda kv: kv[1], reverse=True)[:60]
    return {
        "profile_key": profile_key,
        "site": site,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "constants": {
            "half_life_days": HALF_LIFE_DAYS,
            "profile_ttl_s": PROFILE_TTL_S,
            "signals": SIGNAL_RULES,
            "negative_term_delta": -2.0,
            "affinity_normalisation": "raw term score / max positive raw score, clipped to [-1, 1]",
            "for_you_weights": {
                "for_you": {"vector": 0.65, "taxonomy": 0.25, "freshness": 0.10, "anti": -0.5},
                "discover": {"vector": 0.55, "taxonomy": 0.20, "freshness": 0.25, "anti": -0.5},
            },
            "freshness": "exp(-age_days / 45)",
            "diversity_cap": {"max_per_entity": 2, "window": 10},
            "max_clusters": 6,
        },
        "counts": sig["counts"],
        "influence": {
            "by_signal": by_source,
            "positive_videos": len(pos_weights),
            "negative_videos": len(neg_ids),
            "total_positive_weight": round(sum(pos_weights.values()), 4),
        },
        "top_weighted_videos": [
            {"video_id": vid, "weight": round(w, 4), "source": pos_source.get(vid), **videos.get(vid, {}),
             "terms": video_terms.get(vid, {})}
            for vid, w in top_videos
        ],
        "negatives": [{"video_id": vid, **videos.get(vid, {}), "terms": video_terms.get(vid, {})} for vid in neg_ids],
        "affinities": {kind: _term_rows(kind) for kind in ("pornstars", "studios", "categories")},
        "events": events[:events_limit],
        "events_total": len(events),
        "cache": cache,
        "tables": dict(table_counts) if table_counts else {},
    }