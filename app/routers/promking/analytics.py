from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Query, Request
from .db import get_pool
from .ai.tailnet import optional_viewer_id
from ._models import (
    SearchLogRequest,
    SearchClickRequest,
    AdClickRequest,
    VideoReactionRequest,
    VideoPlayRequest,
    PostbackRequest,
)

router = APIRouter(prefix="/analytics", tags=["promking:analytics"])


@router.post("/search/log")
async def log_search(payload: SearchLogRequest):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO search_logs (site, query, results_count)
            VALUES ($1, $2, $3)
            """,
            payload.site,
            payload.query,
            payload.results_count,
        )
    return {"ok": True}


# Mirrors shared-tube/shared/drizzle/0017_search_clicks.sql; created lazily so this
# deploy does not depend on a separate migration step against prod.
_CLICKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS search_clicks (
    id bigserial PRIMARY KEY,
    site site NOT NULL,
    query text NOT NULL,
    video_id integer NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    rank smallint NOT NULL,
    mode text NOT NULL DEFAULT 'keyword',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS search_clicks_created_at_idx ON search_clicks (created_at);
CREATE INDEX IF NOT EXISTS search_clicks_video_idx ON search_clicks (video_id);
"""
_clicks_ready = False
_clicks_lock = asyncio.Lock()


async def _ensure_clicks_schema(conn) -> None:
    global _clicks_ready
    if _clicks_ready:
        return
    async with _clicks_lock:
        if not _clicks_ready:
            await conn.execute(_CLICKS_SCHEMA)
            _clicks_ready = True


@router.post("/search/click")
async def log_search_click(payload: SearchClickRequest):
    """No viewer identifiers are stored: only what was searched, what was opened and at which rank."""
    query = " ".join(payload.query.split())
    if not query:
        return {"ok": False}
    pool = await get_pool()
    async with pool.acquire() as conn:
        await _ensure_clicks_schema(conn)
        status = await conn.execute(
            """
            INSERT INTO search_clicks (site, query, video_id, rank, mode)
            SELECT $1, $2, v.id, $4, $5 FROM videos v WHERE v.slug = $3
            """,
            payload.site,
            query,
            payload.video_slug,
            payload.rank,
            payload.mode,
        )
    return {"ok": status.endswith(" 1")}


@router.post("/ads/click")
async def log_ad_click(payload: AdClickRequest):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO ad_clicks (site, ad_id, placement)
            VALUES ($1, $2, $3)
            """,
            payload.site,
            payload.ad_id,
            payload.placement,
        )
    return {"ok": True}


@router.get("/videos/{video_id}/reaction")
async def get_video_reaction_stats(video_id: int):
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                (SELECT COALESCE(upstream_likes, 0) FROM videos WHERE id = $1)
                    + (SELECT COUNT(*) FROM video_reactions WHERE video_id = $1 AND reaction_type = 'like') AS likes,
                (SELECT COALESCE(upstream_dislikes, 0) FROM videos WHERE id = $1)
                    + (SELECT COUNT(*) FROM video_reactions WHERE video_id = $1 AND reaction_type = 'dislike') AS dislikes
            """,
            video_id,
        )
    return {
        "likes": int(row["likes"] or 0) if row else 0,
        "dislikes": int(row["dislikes"] or 0) if row else 0,
    }


@router.post("/videos/{video_id}/reaction")
async def record_video_reaction(video_id: int, payload: VideoReactionRequest, request: Request):
    pool = await get_pool()
    reaction_type = payload.reaction_type.lower()
    if reaction_type not in ("like", "dislike"):
        raise HTTPException(status_code=400, detail="Reaction must be 'like' or 'dislike'")

    effective_user_id = optional_viewer_id(request) or payload.user_id

    async with pool.acquire() as conn:
        # Verify video exists
        v = await conn.fetchval("SELECT id FROM videos WHERE id = $1", video_id)
        if not v:
            raise HTTPException(status_code=404, detail="Video not found")

        if effective_user_id:
            # Check unique by user_id
            existing_id = await conn.fetchval(
                "SELECT id FROM video_reactions WHERE video_id = $1 AND user_id = $2",
                video_id,
                effective_user_id,
            )
            if existing_id:
                await conn.execute(
                    "UPDATE video_reactions SET reaction_type = $2, created_at = now() WHERE id = $1",
                    existing_id,
                    reaction_type,
                )
            else:
                await conn.execute(
                    "INSERT INTO video_reactions (video_id, user_id, reaction_type) VALUES ($1, $2, $3)",
                    video_id,
                    effective_user_id,
                    reaction_type,
                )
        elif payload.anon_id:
            # Check unique by anon_id
            existing_id = await conn.fetchval(
                "SELECT id FROM video_reactions WHERE video_id = $1 AND anon_id = $2",
                video_id,
                payload.anon_id,
            )
            if existing_id:
                await conn.execute(
                    "UPDATE video_reactions SET reaction_type = $2, created_at = now() WHERE id = $1",
                    existing_id,
                    reaction_type,
                )
            else:
                await conn.execute(
                    "INSERT INTO video_reactions (video_id, anon_id, reaction_type) VALUES ($1, $2, $3)",
                    video_id,
                    payload.anon_id,
                    reaction_type,
                )
        else:
            # Guest click with no identifiers
            await conn.execute(
                "INSERT INTO video_reactions (video_id, reaction_type) VALUES ($1, $2)",
                video_id,
                reaction_type,
            )

        # Get updated stats (combined upstream + local viewer reactions)
        v_row = await conn.fetchrow(
            "SELECT COALESCE(upstream_likes, 0) AS ul, COALESCE(upstream_dislikes, 0) AS ud FROM videos WHERE id = $1",
            video_id,
        )
        likes = await conn.fetchval(
            "SELECT COUNT(*) FROM video_reactions WHERE video_id = $1 AND reaction_type = 'like'",
            video_id,
        )
        dislikes = await conn.fetchval(
            "SELECT COUNT(*) FROM video_reactions WHERE video_id = $1 AND reaction_type = 'dislike'",
            video_id,
        )
        p_key = f"user:{effective_user_id}" if effective_user_id else (f"anon:{payload.anon_id}" if payload.anon_id else None)
        if p_key:
            try:
                await conn.execute("UPDATE user_taste_profiles SET dirty = true WHERE profile_key = $1", p_key)
            except Exception:
                pass

    return {
        "ok": True,
        "likes": int(likes or 0) + int(v_row["ul"] or 0 if v_row else 0),
        "dislikes": int(dislikes or 0) + int(v_row["ud"] or 0 if v_row else 0),
    }


@router.post("/videos/{video_id}/play")
async def record_video_play(video_id: int, payload: VideoPlayRequest, request: Request):
    pool = await get_pool()
    effective_user_id = optional_viewer_id(request) or payload.user_id
    async with pool.acquire() as conn:
        # Verify video exists
        v = await conn.fetchval("SELECT id FROM videos WHERE id = $1", video_id)
        if not v:
            raise HTTPException(status_code=404, detail="Video not found")

        await conn.execute(
            """
            INSERT INTO video_plays (video_id, site, anon_id, user_id, duration_watched, completed)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            video_id,
            payload.site,
            payload.anon_id,
            effective_user_id,
            payload.duration_watched,
            payload.completed,
        )
    return {"ok": True}


@router.post("/postback")
async def log_postback(payload: PostbackRequest):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO postbacks (site, offer_id, offer_name, aff_click_id, transaction_id, payout, currency, source, ip, ran, raw_params)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            """,
            payload.site,
            payload.offer_id,
            payload.offer_name,
            payload.aff_click_id,
            payload.transaction_id,
            payload.payout,
            payload.currency,
            payload.source,
            payload.ip,
            payload.ran,
            payload.raw_params,
        )
    return {"ok": True}
