"""
Viewer (public tube-site user) endpoints — scaffold.

Registration + login already live in `auth.py` (`/auth/register`, `/auth/login`,
`/auth/me`). This module adds the tube-site-specific pieces that were missing:

  - Video favourites (bound to `favourites` table, not the wallpaper-only
    `wallpaper_favorites` already served by /auth/favorites).
  - Admin-side user management (list, disable, enable). Requires an admin
    role; viewer role gets 403.

Kept intentionally thin — schema, endpoints, one auth helper. UIs on top of
this are in shared-tube (admin Users tab + per-app /account page).
"""
from __future__ import annotations

from datetime import datetime
import json
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

from .auth import get_current_promking_user
from .db import get_pool
from .settings_routes import resolve_pornstar_gender
from ._models import Site

router = APIRouter(prefix="/viewers", tags=["promking:viewers"])


# ── shapes ─────────────────────────────────────────────────────────────────

class FavouriteVideo(BaseModel):
    id: int
    site: Site
    slug: str
    title: str
    thumbnail_url: Optional[str] = None
    preview_url: Optional[str] = None
    duration_seconds: Optional[int] = None
    views: int = 0
    created_at: Optional[datetime] = None
    qualities: Optional[list[dict[str, Any]]] = None
    studios: list[dict[str, Any]] = Field(default_factory=list)
    pornstars: list[dict[str, Any]] = Field(default_factory=list)
    added_at: datetime


class FavouriteListResponse(BaseModel):
    videos: list[FavouriteVideo]
    total: int


class ToggleFavouriteResponse(BaseModel):
    favourited: bool
    count: int


class MergeFavouritesRequest(BaseModel):
    site: Site
    slugs: list[str] = Field(default_factory=list, max_length=500)


class MergeFavouritesResponse(BaseModel):
    merged: int
    total: int


class UserRow(BaseModel):
    id: int
    email: str
    role: str
    created_at: datetime
    disabled_at: Optional[datetime] = None
    favourite_count: int = 0


class UserListResponse(BaseModel):
    users: list[UserRow]
    total: int


# ── auth helpers ──────────────────────────────────────────────────────────

async def require_admin(user: dict = Depends(get_current_promking_user)) -> dict:
    if str(user.get("role")) != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")
    return user


# ── viewer-facing endpoints ────────────────────────────────────────────────

@router.get("/me/favourites", response_model=FavouriteListResponse)
async def list_my_favourites(
    site: Site = Query(...),
    limit: int = Query(60, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: dict = Depends(get_current_promking_user),
) -> FavouriteListResponse:
    """Video favourites for the current viewer, newest-first."""
    from .videos import build_gender_clause

    effective_pornstar_gender = await resolve_pornstar_gender(site)
    gender_fragment, gender_params = build_gender_clause(
        effective_pornstar_gender, "a.gender", 5
    )
    pornstar_gender_clause = f" AND {gender_fragment}" if gender_fragment else ""

    pool = await get_pool()
    async with pool.acquire() as conn:
        # Post-migration schema (2026-07-04): videos.site was replaced with
        # a video_sites(video_id, site) join table.
        rows = await conn.fetch(
            f"""
            SELECT v.id, vs.site::text AS site, v.slug, v.title, v.thumbnail_url,
                   v.preview_url, v.duration_seconds, COALESCE(v.views, 0)::int AS views,
                   v.created_at, v.qualities, f.created_at AS added_at,
                   (
                     SELECT coalesce(jsonb_agg(jsonb_build_object('id', a.id, 'name', a.name, 'slug', a.slug)), '[]'::jsonb)
                     FROM video_pornstars va
                     JOIN pornstars a ON a.id = va.pornstar_id
                     WHERE va.video_id = v.id AND a.deleted_at IS NULL AND a.disabled = false{pornstar_gender_clause}
                   ) AS pornstars_json,
                   (
                     SELECT coalesce(jsonb_agg(jsonb_build_object('id', s.id, 'name', s.name, 'slug', s.slug)), '[]'::jsonb)
                     FROM video_studios vs2
                     JOIN studios s ON s.id = vs2.studio_id
                     WHERE vs2.video_id = v.id AND s.deleted_at IS NULL AND s.disabled = false
                   ) AS studios_json
              FROM favourites f
              JOIN videos v       ON v.id = f.video_id
              JOIN video_sites vs ON vs.video_id = v.id
             WHERE f.user_id = $1 AND vs.site = $2 AND v.disabled_at IS NULL
             ORDER BY f.created_at DESC
             LIMIT $3 OFFSET $4
            """,
            user["id"],
            site,
            limit,
            offset,
            *gender_params,
        )
        total = await conn.fetchval(
            """
            SELECT COUNT(*)::bigint
              FROM favourites f
              JOIN videos v       ON v.id = f.video_id
              JOIN video_sites vs ON vs.video_id = v.id
             WHERE f.user_id = $1 AND vs.site = $2 AND v.disabled_at IS NULL
            """,
            user["id"],
            site,
        )
    items: list[FavouriteVideo] = []
    for r in rows:
        d = dict(r)
        for col, target in (("qualities", "qualities"), ("pornstars_json", "pornstars"), ("studios_json", "studios")):
            raw = d.pop(col, None) if col != target else d.get(col)
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except Exception:
                    raw = None if target == "qualities" else []
            elif not isinstance(raw, list):
                raw = None if target == "qualities" else []
            d[target] = raw
        items.append(FavouriteVideo(**d))
    return FavouriteListResponse(videos=items, total=int(total or 0))


@router.post("/me/favourites/merge", response_model=MergeFavouritesResponse)
async def merge_favourites(
    payload: MergeFavouritesRequest,
    user: dict = Depends(get_current_promking_user),
) -> MergeFavouritesResponse:
    """
    Adopt a guest's localStorage favourites into their account.

    Called once on login/register by the tube-site client. Additive and
    idempotent — never removes a favourite the account already has, and
    re-running with the same slugs is a no-op. Deliberately one round-trip
    rather than a toggle-per-slug loop: toggling would *un*-favourite anything
    already saved server-side, and the request-safety rule forbids the batch.
    """
    if not payload.slugs:
        pool = await get_pool()
        async with pool.acquire() as conn:
            total = await conn.fetchval(
                "SELECT COUNT(*) FROM favourites WHERE user_id = $1", user["id"]
            )
        return MergeFavouritesResponse(merged=0, total=int(total or 0))

    pool = await get_pool()
    async with pool.acquire() as conn:
        # DISTINCT guards against a video carrying duplicate video_sites rows.
        # ON CONFLICT DO NOTHING relies on favourites_user_video_uniq
        # (migration 0006) and is what makes the re-run a no-op.
        #
        # `$1::int` is load-bearing — do not drop the cast. In an INSERT ... SELECT
        # the select list's types are resolved before they're matched to the target
        # columns, so a bare `$1` gives Postgres no context to infer from; asyncpg
        # sends it untyped, it defaults to text, and the statement dies with
        # 'column "user_id" is of type integer but expression is of type text'.
        inserted = await conn.fetch(
            """
            INSERT INTO favourites (user_id, video_id)
            SELECT DISTINCT $1::int, v.id
              FROM videos v
              JOIN video_sites vs ON vs.video_id = v.id
             WHERE vs.site = $2
               AND v.slug = ANY($3::text[])
               AND v.disabled_at IS NULL
            ON CONFLICT DO NOTHING
            RETURNING id
            """,
            user["id"],
            payload.site,
            list(dict.fromkeys(payload.slugs)),
        )
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM favourites WHERE user_id = $1", user["id"]
        )
    return MergeFavouritesResponse(merged=len(inserted), total=int(total or 0))


@router.post("/videos/{slug}/favourite", response_model=ToggleFavouriteResponse)
async def toggle_video_favourite(
    slug: str = Path(...),
    site: Site = Query(...),
    user: dict = Depends(get_current_promking_user),
) -> ToggleFavouriteResponse:
    """
    Toggle a favourite for the current viewer. Returns whether the video is
    now favourited, plus the total favourites for the video (useful for a
    heart-count in the UI).
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        video = await conn.fetchrow(
            """
            SELECT v.id
              FROM videos v
              JOIN video_sites vs ON vs.video_id = v.id
             WHERE vs.site = $1 AND v.slug = $2 AND v.disabled_at IS NULL
            """,
            site,
            slug,
        )
        if not video:
            raise HTTPException(status_code=404, detail="video not found")
        existing = await conn.fetchrow(
            "SELECT id FROM favourites WHERE user_id = $1 AND video_id = $2",
            user["id"],
            video["id"],
        )
        if existing:
            await conn.execute("DELETE FROM favourites WHERE id = $1", existing["id"])
            favourited = False
        else:
            await conn.execute(
                "INSERT INTO favourites (user_id, video_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                user["id"],
                video["id"],
            )
            favourited = True
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM favourites WHERE video_id = $1",
            video["id"],
        )
    return ToggleFavouriteResponse(favourited=favourited, count=int(total or 0))


# ── admin-facing endpoints ─────────────────────────────────────────────────

@router.get("/admin/users", response_model=UserListResponse)
async def admin_list_users(
    q: Optional[str] = Query(None, description="email ILIKE match"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    include_disabled: bool = Query(False),
    _admin: dict = Depends(require_admin),
) -> UserListResponse:
    """Paginated list of every viewer account, with a per-user favourite count."""
    pool = await get_pool()
    params: list = []
    where: list[str] = ["1=1"]
    if q:
        params.append(f"%{q}%")
        where.append(f"email ILIKE ${len(params)}")
    if not include_disabled:
        where.append("disabled_at IS NULL")
    where_sql = " AND ".join(where)

    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT u.id, u.email, u.role::text AS role, u.created_at, u.disabled_at,
                   (SELECT COUNT(*) FROM favourites f WHERE f.user_id = u.id) AS favourite_count
              FROM users u
             WHERE {where_sql}
             ORDER BY u.created_at DESC
             LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
            """,
            *params, limit, offset,
        )
        total = await conn.fetchval(
            f"SELECT COUNT(*) FROM users WHERE {where_sql}",
            *params,
        )
    return UserListResponse(users=[UserRow(**dict(r)) for r in rows], total=int(total or 0))


@router.post("/admin/users/{user_id}/disable", response_model=UserRow)
async def admin_disable_user(user_id: int = Path(..., ge=1), _admin: dict = Depends(require_admin)) -> UserRow:
    return await _set_user_disabled(user_id, disable=True)


@router.post("/admin/users/{user_id}/enable", response_model=UserRow)
async def admin_enable_user(user_id: int = Path(..., ge=1), _admin: dict = Depends(require_admin)) -> UserRow:
    return await _set_user_disabled(user_id, disable=False)


async def _set_user_disabled(user_id: int, *, disable: bool) -> UserRow:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE users
               SET disabled_at = CASE WHEN $2 THEN NOW() ELSE NULL END
             WHERE id = $1
             RETURNING id, email, role::text AS role, created_at, disabled_at,
                       (SELECT COUNT(*) FROM favourites f WHERE f.user_id = users.id) AS favourite_count
            """,
            user_id,
            disable,
        )
    if not row:
        raise HTTPException(status_code=404, detail="user not found")
    return UserRow(**dict(row))
