from __future__ import annotations

import asyncio
from typing import Optional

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


async def _reaction_totals(conn, video_id: int) -> dict[str, int]:
    """Upstream counts plus this site's own viewer reactions, kept apart and summed."""
    row = await conn.fetchrow(
        """
        SELECT COALESCE(v.upstream_likes, 0)::int AS ul,
               COALESCE(v.upstream_dislikes, 0)::int AS ud,
               (SELECT COUNT(*) FROM video_reactions r WHERE r.video_id = v.id AND r.reaction_type = 'like')::int AS ll,
               (SELECT COUNT(*) FROM video_reactions r WHERE r.video_id = v.id AND r.reaction_type = 'dislike')::int AS ld
          FROM videos v
         WHERE v.id = $1
        """,
        video_id,
    )
    if not row:
        return {"likes": 0, "dislikes": 0, "upstream_likes": 0, "upstream_dislikes": 0, "local_likes": 0, "local_dislikes": 0}
    return {
        "likes": row["ul"] + row["ll"],
        "dislikes": row["ud"] + row["ld"],
        "upstream_likes": row["ul"],
        "upstream_dislikes": row["ud"],
        "local_likes": row["ll"],
        "local_dislikes": row["ld"],
    }


async def _my_reaction(conn, video_id: int, user_id: Optional[int], anon_id: Optional[str]) -> Optional[str]:
    if user_id:
        return await conn.fetchval(
            "SELECT reaction_type FROM video_reactions WHERE video_id = $1 AND user_id = $2 ORDER BY id DESC LIMIT 1",
            video_id, user_id,
        )
    if anon_id:
        return await conn.fetchval(
            "SELECT reaction_type FROM video_reactions WHERE video_id = $1 AND anon_id = $2 AND user_id IS NULL ORDER BY id DESC LIMIT 1",
            video_id, anon_id,
        )
    return None


@router.get("/videos/{video_id}/reaction")
async def get_video_reaction_stats(video_id: int, request: Request, anon_id: Optional[str] = Query(None)):
    """Totals, plus `mine` (like / dislike / null) for the caller when identifiable."""
    user_id = optional_viewer_id(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        totals = await _reaction_totals(conn, video_id)
        mine = await _my_reaction(conn, video_id, user_id, (anon_id or "").strip() or None)
    return {**totals, "mine": mine}


@router.post("/videos/{video_id}/reaction")
async def record_video_reaction(video_id: int, payload: VideoReactionRequest, request: Request):
    """Set the caller's reaction: 'like', 'dislike', or 'none' to take it back.

    One reaction per viewer per video, keyed by the account when signed in and
    by anon_id otherwise. A click with neither is refused rather than counted,
    so a reload-and-click loop can't stuff the totals.
    """
    pool = await get_pool()
    reaction_type = payload.reaction_type.lower()
    if reaction_type not in ("like", "dislike", "none"):
        raise HTTPException(status_code=400, detail="Reaction must be 'like', 'dislike' or 'none'")

    effective_user_id = optional_viewer_id(request)
    anon_id = (payload.anon_id or "").strip() or None
    if not effective_user_id and not anon_id:
        raise HTTPException(status_code=400, detail="Sign in or pass anon_id")

    async with pool.acquire() as conn:
        v = await conn.fetchval("SELECT id FROM videos WHERE id = $1", video_id)
        if not v:
            raise HTTPException(status_code=404, detail="Video not found")

        if effective_user_id:
            key_sql, key_val = "user_id = $2", effective_user_id
        else:
            key_sql, key_val = "anon_id = $2 AND user_id IS NULL", anon_id

        async with conn.transaction():
            existing_id = await conn.fetchval(
                f"SELECT id FROM video_reactions WHERE video_id = $1 AND {key_sql} ORDER BY id DESC LIMIT 1",
                video_id,
                key_val,
            )
            if reaction_type == "none":
                await conn.execute(
                    f"DELETE FROM video_reactions WHERE video_id = $1 AND {key_sql}",
                    video_id,
                    key_val,
                )
            elif existing_id:
                await conn.execute(
                    "UPDATE video_reactions SET reaction_type = $2, created_at = now() WHERE id = $1",
                    existing_id,
                    reaction_type,
                )
            else:
                await conn.execute(
                    "INSERT INTO video_reactions (video_id, user_id, anon_id, reaction_type) VALUES ($1, $2, $3, $4)",
                    video_id,
                    effective_user_id,
                    anon_id,
                    reaction_type,
                )

        totals = await _reaction_totals(conn, video_id)
        p_key = f"user:{effective_user_id}" if effective_user_id else f"anon:{anon_id}"
        try:
            await conn.execute("UPDATE user_taste_profiles SET dirty = true WHERE profile_key = $1", p_key)
        except Exception:
            pass

    return {"ok": True, **totals, "mine": None if reaction_type == "none" else reaction_type}


@router.post("/videos/{video_id}/play")
async def record_video_play(video_id: int, payload: VideoPlayRequest, request: Request):
    pool = await get_pool()
    effective_user_id = optional_viewer_id(request)
    anon_id = payload.anon_id
    async with pool.acquire() as conn:
        # Verify video exists
        v = await conn.fetchval("SELECT id FROM videos WHERE id = $1", video_id)
        if not v:
            raise HTTPException(status_code=404, detail="Video not found")

        # "Pause watch history" (Preferences tab): the play still counts toward
        # the video's views, but is not tied to the account.
        if effective_user_id:
            paused = await conn.fetchval(
                """
                SELECT CASE WHEN jsonb_typeof(preferences) = 'object'
                            THEN COALESCE((preferences->>'history_paused')::boolean, false)
                            ELSE false END
                  FROM users WHERE id = $1
                """,
                effective_user_id,
            )
            if paused:
                effective_user_id = None
                anon_id = None

        await conn.execute(
            """
            INSERT INTO video_plays (video_id, site, anon_id, user_id, duration_watched, completed)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            video_id,
            payload.site,
            anon_id,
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
