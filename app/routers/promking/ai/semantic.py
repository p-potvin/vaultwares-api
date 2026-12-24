"""Tailnet-only hybrid/semantic search, similar scenes, semantic suggest, and doc export."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from .._models import Site
from ..db import get_pool
from ..search import suggest as suggest_searches
from ..settings_routes import resolve_pornstar_gender
from ..videos import _keyword_filters
from ..search_rank import parse_query_dates
from . import raggae_client
from .docs import ALL_SITES, build_video_doc, is_described
from ..predicted_tags import PREDICTED_NAMES_SQL, ensure_schema as ensure_predicted_schema
from .hydrate import hydrate_videos_by_ids
from .tailnet import require_tailnet

router = APIRouter(tags=["promking:ai:semantic"])


def compute_rrf(
    lexical_ids: list[int],
    semantic_hits: list[dict[str, Any]],
    *,
    k_rrf: int = 60,
    lexical_weight: float = 1.0,
    semantic_weight: float = 1.15,
) -> list[tuple[int, float, Optional[float], str]]:
    """Reciprocal Rank Fusion returning [(video_id, rrf_score, similarity, match_source)]."""
    scores: dict[int, float] = {}
    sim_map: dict[int, float] = {}
    sources: dict[int, set[str]] = {}

    for rank, vid in enumerate(lexical_ids, start=1):
        scores[vid] = scores.get(vid, 0.0) + lexical_weight / (k_rrf + rank)
        sources.setdefault(vid, set()).add("keyword")

    for rank, hit in enumerate(semantic_hits, start=1):
        vid = int(hit["video_id"])
        sim = float(hit.get("similarity") or 0.0)
        sim_map[vid] = sim
        scores[vid] = scores.get(vid, 0.0) + semantic_weight / (k_rrf + rank)
        sources.setdefault(vid, set()).add("semantic")

    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    out: list[tuple[int, float, Optional[float], str]] = []
    for vid, sc in ranked:
        srcs = sources[vid]
        label = "hybrid" if len(srcs) > 1 else next(iter(srcs))
        out.append((vid, sc, sim_map.get(vid), label))
    return out


async def _lexical_search_ids(
    *,
    site: Site,
    q: str,
    studio: Optional[str],
    pornstar: Optional[str],
    category: Optional[str],
    duration_min: Optional[int],
    duration_max: Optional[int],
    limit: int = 120,
) -> list[int]:
    effective_gender = await resolve_pornstar_gender(site)
    pool = await get_pool()
    async with pool.acquire() as conn:
        where_sql, joins, params, rank_sql = await _keyword_filters(
            conn,
            site=site,
            q=q,
            pornstar=pornstar,
            studio=studio,
            category=category,
            disabled="false",
            onlyfans="all",
            pornstar_gender=effective_gender,
        )
    extra_clauses: list[str] = []
    if duration_min is not None:
        params.append(duration_min)
        extra_clauses.append(f"videos.duration_seconds >= ${len(params)}")
    if duration_max is not None:
        params.append(duration_max)
        extra_clauses.append(f"videos.duration_seconds <= ${len(params)}")
    if extra_clauses:
        where_sql = f"{where_sql} AND {' AND '.join(extra_clauses)}"

    params.append(limit)
    sql = f"""
        SELECT videos.id
          FROM videos
          {joins}
         WHERE {where_sql}
         ORDER BY {(rank_sql + ' DESC, ') if rank_sql else ''}videos.views DESC NULLS LAST, videos.created_at DESC
         LIMIT ${len(params)}
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *params)
    return [int(r["id"]) for r in rows]


@router.get("/search")
async def ai_search(
    site: Site = Query(...),
    q: str = Query(..., min_length=1),
    mode: Literal["hybrid", "semantic", "keyword"] = Query("hybrid"),
    rerank: bool = Query(True, description="Rerank the top semantic hits (Qwen3-Reranker on vault-raggae); on by default since Fri 04 Dec 2026."),
    duration_min: Optional[int] = Query(None, ge=0),
    duration_max: Optional[int] = Query(None, ge=0),
    studio: Optional[str] = Query(None),
    pornstar: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    limit: int = Query(48, ge=1, le=100),
    offset: int = Query(0, ge=0),
    _ip: str = Depends(require_tailnet),
):
    clean_q = q.strip()
    effective_mode = mode
    degraded = False
    # A date in the query ("blowjob 2021") filters by release date; the vector
    # search gets the text without it (the lexical side parses it itself).
    parsed = parse_query_dates(clean_q)
    semantic_q = parsed.text or clean_q

    async def _run_semantic() -> list[dict[str, Any]]:
        status_code, data = await raggae_client.post_json(
            "/v1/promking/search",
            {"q": semantic_q, "k": 150, "site": site, "rerank": rerank},
            timeout=12.0,
        )
        if status_code != 200 or not isinstance(data, dict):
            return []
        return data.get("results") or []

    lexical_ids: list[int] = []
    semantic_hits: list[dict[str, Any]] = []

    if mode == "keyword":
        lexical_ids = await _lexical_search_ids(
            site=site, q=clean_q, studio=studio, pornstar=pornstar, category=category,
            duration_min=duration_min, duration_max=duration_max, limit=200,
        )
    elif mode == "semantic":
        try:
            semantic_hits = await _run_semantic()
        except raggae_client.RaggaeOfflineError:
            degraded = True
            effective_mode = "keyword"
            lexical_ids = await _lexical_search_ids(
                site=site, q=clean_q, studio=studio, pornstar=pornstar, category=category,
                duration_min=duration_min, duration_max=duration_max, limit=200,
            )
    else:  # hybrid
        lex_task = _lexical_search_ids(
            site=site, q=clean_q, studio=studio, pornstar=pornstar, category=category,
            duration_min=duration_min, duration_max=duration_max, limit=120,
        )
        try:
            lexical_ids, semantic_hits = await asyncio.gather(lex_task, _run_semantic())
        except raggae_client.RaggaeOfflineError:
            degraded = True
            effective_mode = "keyword"
            lexical_ids = await lex_task

    if effective_mode == "keyword":
        ordered: list[tuple[int, Optional[float], str]] = [(vid, None, "keyword") for vid in lexical_ids]
    elif effective_mode == "semantic":
        ordered = [(int(h["video_id"]), float(h.get("similarity") or 0.0), "semantic") for h in semantic_hits]
    else:
        rrf = compute_rrf(lexical_ids, semantic_hits)
        ordered = [(vid, sim, src) for vid, _sc, sim, src in rrf]

    extra_where: list[str] = []
    extra_params: list[Any] = []
    if duration_min is not None:
        extra_params.append(duration_min)
        extra_where.append(f"videos.duration_seconds >= ${len(extra_params) + 1}")
    if duration_max is not None:
        extra_params.append(duration_max)
        extra_where.append(f"videos.duration_seconds <= ${len(extra_params) + 1}")
    if parsed.date_from:
        extra_params.append(parsed.date_from)
        extra_where.append(f"COALESCE(videos.uploaded_at, videos.created_at)::date >= ${len(extra_params) + 1}")
    if parsed.date_to:
        extra_params.append(parsed.date_to)
        extra_where.append(f"COALESCE(videos.uploaded_at, videos.created_at)::date <= ${len(extra_params) + 1}")
    if studio:
        extra_params.append(studio)
        extra_where.append(
            f"EXISTS (SELECT 1 FROM video_studios vs JOIN studios s ON s.id = vs.studio_id "
            f"WHERE vs.video_id = videos.id AND s.slug = ${len(extra_params) + 1} AND s.deleted_at IS NULL)"
        )
    if pornstar:
        extra_params.append(pornstar)
        extra_where.append(
            f"EXISTS (SELECT 1 FROM video_pornstars vp JOIN pornstars p ON p.id = vp.pornstar_id "
            f"WHERE vp.video_id = videos.id AND p.slug = ${len(extra_params) + 1} AND p.deleted_at IS NULL)"
        )
    if category:
        extra_params.append(category)
        extra_where.append(
            f"EXISTS (SELECT 1 FROM video_categories vc JOIN categories c ON c.id = vc.category_id "
            f"WHERE vc.video_id = videos.id AND c.slug = ${len(extra_params) + 1} AND c.deleted_at IS NULL)"
        )

    hydrated = await hydrate_videos_by_ids(
        [vid for vid, _, _ in ordered],
        site=site,
        extra_where=extra_where,
        extra_params=extra_params,
    )

    filtered_items: list[dict[str, Any]] = []
    for vid, sim, src in ordered:
        row = hydrated.get(vid)
        if not row:
            continue
        item = dict(row)
        if sim is not None:
            item["similarity"] = round(sim, 4)
        item["match_source"] = src
        filtered_items.append(item)

    total = len(filtered_items)
    page_items = filtered_items[offset:offset + limit]
    return {
        "query": clean_q,
        "mode": mode,
        "effective_mode": effective_mode,
        "degraded": degraded,
        "total": total,
        "items": page_items,
        "parsed": {
            "date_from": parsed.date_from.isoformat() if parsed.date_from else None,
            "date_to": parsed.date_to.isoformat() if parsed.date_to else None,
            "date_label": parsed.date_label,
        },
    }


@router.get("/similar/{video_id}")
async def ai_similar(
    video_id: int,
    site: Site = Query(...),
    limit: int = Query(12, ge=1, le=48),
    _ip: str = Depends(require_tailnet),
):
    try:
        status_code, data = await raggae_client.get_json(
            f"/v1/promking/similar/{video_id}",
            params={"k": max(limit * 3, 36), "site": site},
            timeout=10.0,
        )
    except raggae_client.RaggaeOfflineError:
        return {"video_id": video_id, "degraded": True, "items": []}

    if status_code != 200 or not isinstance(data, dict):
        return {"video_id": video_id, "degraded": True, "items": []}

    hits = data.get("results") or []
    sim_map = {int(h["video_id"]): float(h.get("similarity") or 0.0) for h in hits}
    hydrated = await hydrate_videos_by_ids(list(sim_map.keys()), site=site)

    items: list[dict[str, Any]] = []
    for h in hits:
        vid = int(h["video_id"])
        if vid == video_id:
            continue
        row = hydrated.get(vid)
        if row:
            items.append({**row, "similarity": round(sim_map[vid], 4)})
        if len(items) >= limit:
            break

    return {"video_id": video_id, "degraded": False, "items": items}


@router.get("/suggest")
async def ai_suggest(
    site: Site = Query(...),
    q: str = Query(..., min_length=1),
    limit: int = Query(5, ge=1, le=8),
    _ip: str = Depends(require_tailnet),
):
    base = await suggest_searches(site=site, q=q, limit=limit)
    payload = base.model_dump() if hasattr(base, "model_dump") else dict(base)
    payload["semantic_videos"] = []

    clean_q = q.strip()
    if len(clean_q) < 3:
        return payload

    try:
        status_code, data = await raggae_client.post_json(
            "/v1/promking/search",
            {"q": clean_q, "k": 12, "site": site, "rerank": False},  # typeahead: latency over precision
            timeout=3.5,
        )
        if status_code == 200 and isinstance(data, dict):
            hits = data.get("results") or []
            if hits:
                hydrated = await hydrate_videos_by_ids([int(h["video_id"]) for h in hits], site=site)
                sem_vids = []
                for h in hits:
                    row = hydrated.get(int(h["video_id"]))
                    if row:
                        sem_vids.append({
                            "id": row["id"],
                            "slug": row["slug"],
                            "title": row["title"],
                            "thumbnail_url": row.get("thumbnail_url"),
                            "similarity": round(float(h.get("similarity") or 0.0), 4),
                        })
                    if len(sem_vids) >= 4:
                        break
                payload["semantic_videos"] = sem_vids
    except raggae_client.RaggaeOfflineError:
        pass

    return payload


def parse_since(value: str) -> datetime:
    """``updated_since`` as an aware datetime: asyncpg binds ``timestamptz`` parameters only from datetimes (a
    string made every ``updated_since`` export answer 500). Accepts ISO-8601 with ``Z``; naive times are UTC."""
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="updated_since must be an ISO-8601 timestamp")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@router.get("/export-docs")
async def ai_export_docs(
    cursor_id: int = Query(0, ge=0),
    limit: int = Query(500, ge=1, le=1000),
    updated_since: Optional[str] = Query(None),
    _ip: str = Depends(require_tailnet),
):
    """Export active video metadata documents for vault-raggae embedding backfill."""
    params: list[Any] = [cursor_id, limit]
    where_extra = ""
    if updated_since:
        params.append(parse_since(updated_since))
        # A new or rejected prediction changes the document without touching videos.updated_at.
        where_extra = (
            "AND (v.updated_at >= $3::timestamptz OR EXISTS (SELECT 1 FROM video_predicted_categories p "
            "WHERE p.video_id = v.id AND p.updated_at >= $3::timestamptz))"
        )

    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_predicted_schema(conn)
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        # Prod DB: bounded read-only page; never waits on (or holds) row locks for long.
        await conn.execute("SET LOCAL statement_timeout = '20s'")
        await conn.execute("SET LOCAL lock_timeout = '2s'")
        rows = await conn.fetch(
            f"""
            SELECT v.id,
                   v.title,
                   v.description,
                   v.is_onlyfans,
                   (SELECT array_agg(DISTINCT s.name) FROM video_studios vs JOIN studios s ON s.id = vs.studio_id WHERE vs.video_id = v.id AND s.deleted_at IS NULL AND s.disabled = false) AS studios,
                   (SELECT array_agg(DISTINCT p.name) FROM video_pornstars vp JOIN pornstars p ON p.id = vp.pornstar_id WHERE vp.video_id = v.id AND p.deleted_at IS NULL AND p.disabled = false) AS pornstars,
                   (SELECT array_agg(DISTINCT c.name) FROM video_categories vc JOIN categories c ON c.id = vc.category_id WHERE vc.video_id = v.id AND c.deleted_at IS NULL AND c.disabled = false) AS categories,
                   (SELECT vrs.data FROM vault_raggae_scenes vrs WHERE vrs.video_id = v.id LIMIT 1) AS scene_data,
                   {PREDICTED_NAMES_SQL} AS predicted
              FROM videos v
             WHERE v.id > $1
               AND v.disabled_at IS NULL
               {where_extra}
             ORDER BY v.id ASC
             LIMIT $2
            """,
            *params,
        )

    items = []
    skipped_undescribed = 0
    next_cursor = cursor_id
    for r in rows:
        vid = int(r["id"])
        next_cursor = max(next_cursor, vid)
        text = build_video_doc(
            title=r["title"],
            description=r["description"],
            studios=r["studios"] or [],
            pornstars=r["pornstars"] or [],
            categories=r["categories"] or [],
            scene_data=r["scene_data"],
            predicted_categories=r["predicted"] or [],
        )
        if not is_described(text):
            skipped_undescribed += 1   # a bare title: left to keyword search (V2 index rule)
            continue
        items.append({"video_id": vid, "sites": list(ALL_SITES), "text": text})

    return {"items": items, "next_cursor": next_cursor, "has_more": len(rows) == limit,
            "skipped_undescribed": skipped_undescribed}
