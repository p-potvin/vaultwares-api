"""
Viewer follows (studios and pornstars) and the notifications they produce.

  - A signed-in viewer follows a pornstar or a studio.
  - When the fetcher saves a new video linked to a followed term, every follower
    gets a notification. One *unread* notification per (viewer, term) collects
    the new videos (`video_ids`), so a big fetch run doesn't flood the list;
    once read, the next new video starts a fresh one.

Tables are created here on first use (CREATE TABLE IF NOT EXISTS), like
`video_predicted_categories`; shared-tube declares the same tables in its
Drizzle schema (`shared/drizzle/0020_follows.sql`).
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Literal, Optional

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

from .auth import get_current_promking_user
from .db import get_pool

router = APIRouter(prefix="/viewers", tags=["promking:viewers"])

FollowKind = Literal["pornstars", "studios"]

_TABLES: dict[str, tuple[str, str]] = {
    # kind: (term table, video link table + term column)
    "pornstars": ("pornstars", "video_pornstars.pornstar_id"),
    "studios": ("studios", "video_studios.studio_id"),
}

FOLLOWS_SCHEMA = """
CREATE TABLE IF NOT EXISTS follows (
    viewer_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('pornstars', 'studios')),
    term_id integer NOT NULL,
    created_at timestamp with time zone NOT NULL DEFAULT now(),
    last_notified_video_id integer,
    PRIMARY KEY (viewer_id, kind, term_id)
);
CREATE INDEX IF NOT EXISTS follows_term_idx ON follows (kind, term_id);
CREATE TABLE IF NOT EXISTS notifications (
    id serial PRIMARY KEY,
    viewer_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind text NOT NULL,
    term_id integer NOT NULL,
    video_ids integer[] NOT NULL DEFAULT '{}',
    created_at timestamp with time zone NOT NULL DEFAULT now(),
    updated_at timestamp with time zone NOT NULL DEFAULT now(),
    read_at timestamp with time zone
);
CREATE INDEX IF NOT EXISTS notifications_viewer_idx ON notifications (viewer_id, updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS notifications_unread_uniq
    ON notifications (viewer_id, kind, term_id) WHERE read_at IS NULL;
"""

_schema_ready = False
_schema_lock = asyncio.Lock()


async def ensure_follows_schema(conn: asyncpg.Connection) -> None:
    global _schema_ready
    if _schema_ready:
        return
    async with _schema_lock:
        if not _schema_ready:
            await conn.execute(FOLLOWS_SCHEMA)
            _schema_ready = True


# ── shapes ─────────────────────────────────────────────────────────────────

class FollowState(BaseModel):
    following: bool
    followers: int


class FollowedTerm(BaseModel):
    kind: FollowKind
    id: int
    name: str
    slug: str
    image_url: Optional[str] = None
    video_count: int = 0
    followed_at: datetime


class FollowListResponse(BaseModel):
    follows: list[FollowedTerm]


class NotificationVideo(BaseModel):
    id: int
    slug: str
    title: str
    thumbnail_url: Optional[str] = None
    duration_seconds: Optional[int] = None


class Notification(BaseModel):
    id: int
    kind: FollowKind
    term_name: str
    term_slug: str
    video_count: int
    videos: list[NotificationVideo] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    read_at: Optional[datetime] = None


class NotificationListResponse(BaseModel):
    notifications: list[Notification]
    unread: int


class MarkReadRequest(BaseModel):
    ids: Optional[list[int]] = Field(default=None, max_length=500)


class MarkReadResponse(BaseModel):
    marked: int
    unread: int


# ── helpers ────────────────────────────────────────────────────────────────

async def _term_id(conn: asyncpg.Connection, kind: str, slug: str) -> int:
    table, _ = _TABLES[kind]
    term_id = await conn.fetchval(
        f"SELECT id FROM {table} WHERE slug = $1 AND deleted_at IS NULL AND disabled = false", slug
    )
    if term_id is None:
        raise HTTPException(status_code=404, detail=f"No {kind[:-1]} with slug '{slug}'")
    return int(term_id)


async def _state(conn: asyncpg.Connection, viewer_id: int, kind: str, term_id: int) -> FollowState:
    row = await conn.fetchrow(
        """
        SELECT EXISTS (SELECT 1 FROM follows WHERE viewer_id = $1 AND kind = $2 AND term_id = $3) AS following,
               (SELECT COUNT(*) FROM follows WHERE kind = $2 AND term_id = $3) AS followers
        """,
        viewer_id,
        kind,
        term_id,
    )
    return FollowState(following=bool(row["following"]), followers=int(row["followers"] or 0))


async def notify_followers(conn: asyncpg.Connection, video_id: int) -> int:
    """
    Add `video_id` to an unread notification of every viewer who follows one of
    its pornstars or studios. Called by the fetcher after a *new* video and its
    terms are saved. Returns how many notifications were touched.
    """
    await ensure_follows_schema(conn)
    rows = await conn.fetch(
        """
        WITH terms AS (
            SELECT 'pornstars'::text AS kind, pornstar_id AS term_id FROM video_pornstars WHERE video_id = $1
            UNION
            SELECT 'studios'::text, studio_id FROM video_studios WHERE video_id = $1
        ), targets AS (
            SELECT DISTINCT f.viewer_id, f.kind, f.term_id
              FROM follows f JOIN terms t ON t.kind = f.kind AND t.term_id = f.term_id
        ), upserted AS (
            INSERT INTO notifications (viewer_id, kind, term_id, video_ids)
            SELECT viewer_id, kind, term_id, ARRAY[$1::integer] FROM targets
            ON CONFLICT (viewer_id, kind, term_id) WHERE read_at IS NULL
            DO UPDATE SET video_ids = CASE
                              WHEN $1 = ANY(notifications.video_ids) THEN notifications.video_ids
                              ELSE array_append(notifications.video_ids, $1)
                          END,
                          updated_at = now()
            RETURNING viewer_id, kind, term_id
        )
        UPDATE follows f SET last_notified_video_id = $1
          FROM upserted u
         WHERE f.viewer_id = u.viewer_id AND f.kind = u.kind AND f.term_id = u.term_id
        RETURNING f.viewer_id
        """,
        video_id,
    )
    return len(rows)


async def move_follows(conn: asyncpg.Connection, kind: str, from_ids: list[int], to_ids: list[int]) -> None:
    """
    Carry follows and notifications over when terms are merged or replaced.

    `term_id` has no foreign key, so without this the followers of a merged-away
    term would silently stop hearing about new videos. Every follower ends up
    following each of `to_ids`; unread notifications are folded into the one
    unread row allowed per (viewer, term), and read ones keep their history
    under the first target. Kinds that can't be followed are ignored.

    Run it inside the caller's transaction, with `ensure_follows_schema` called
    *before* that transaction starts (a rollback would undo the table creation
    while this process remembers it as done).
    """
    from_ids = [t for t in from_ids if t not in to_ids]
    if kind not in _TABLES or not from_ids or not to_ids:
        return
    await conn.execute(
        """
        INSERT INTO follows (viewer_id, kind, term_id, created_at, last_notified_video_id)
        SELECT f.viewer_id, f.kind, t.id, MIN(f.created_at), MAX(f.last_notified_video_id)
          FROM follows f CROSS JOIN unnest($3::int[]) AS t(id)
         WHERE f.kind = $1 AND f.term_id = ANY($2::int[])
         GROUP BY f.viewer_id, f.kind, t.id
        ON CONFLICT (viewer_id, kind, term_id) DO UPDATE
           SET created_at = LEAST(follows.created_at, EXCLUDED.created_at),
               last_notified_video_id = GREATEST(follows.last_notified_video_id, EXCLUDED.last_notified_video_id)
        """,
        kind,
        from_ids,
        to_ids,
    )
    # Video ids grow over time, so sorting by id keeps the newest last.
    await conn.execute(
        """
        INSERT INTO notifications (viewer_id, kind, term_id, video_ids, created_at, updated_at)
        SELECT n.viewer_id, n.kind, t.id,
               ARRAY(SELECT DISTINCT v FROM notifications m, unnest(m.video_ids) AS v
                      WHERE m.viewer_id = n.viewer_id AND m.kind = n.kind AND m.read_at IS NULL
                        AND (m.term_id = ANY($2::int[]) OR m.term_id = t.id)
                      ORDER BY v),
               MIN(n.created_at), MAX(n.updated_at)
          FROM notifications n CROSS JOIN unnest($3::int[]) AS t(id)
         WHERE n.kind = $1 AND n.term_id = ANY($2::int[]) AND n.read_at IS NULL
         GROUP BY n.viewer_id, n.kind, t.id
        ON CONFLICT (viewer_id, kind, term_id) WHERE read_at IS NULL DO UPDATE
           SET video_ids = EXCLUDED.video_ids,
               created_at = LEAST(notifications.created_at, EXCLUDED.created_at),
               updated_at = GREATEST(notifications.updated_at, EXCLUDED.updated_at)
        """,
        kind,
        from_ids,
        to_ids,
    )
    await conn.execute(
        "DELETE FROM notifications WHERE kind = $1 AND term_id = ANY($2::int[]) AND read_at IS NULL",
        kind,
        from_ids,
    )
    await conn.execute(
        "UPDATE notifications SET term_id = $3 WHERE kind = $1 AND term_id = ANY($2::int[])",
        kind,
        from_ids,
        to_ids[0],
    )
    await conn.execute(
        "DELETE FROM follows WHERE kind = $1 AND term_id = ANY($2::int[])",
        kind,
        from_ids,
    )


# ── follow endpoints ───────────────────────────────────────────────────────

@router.get("/follows/{kind}/{slug}", response_model=FollowState)
async def get_follow_state(
    kind: FollowKind = Path(...),
    slug: str = Path(..., min_length=1, max_length=200),
    user: dict = Depends(get_current_promking_user),
) -> FollowState:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_follows_schema(conn)
        term_id = await _term_id(conn, kind, slug)
        return await _state(conn, int(user["id"]), kind, term_id)


@router.post("/follows/{kind}/{slug}", response_model=FollowState)
async def follow_term(
    kind: FollowKind = Path(...),
    slug: str = Path(..., min_length=1, max_length=200),
    user: dict = Depends(get_current_promking_user),
) -> FollowState:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_follows_schema(conn)
        term_id = await _term_id(conn, kind, slug)
        await conn.execute(
            "INSERT INTO follows (viewer_id, kind, term_id) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
            int(user["id"]),
            kind,
            term_id,
        )
        return await _state(conn, int(user["id"]), kind, term_id)


@router.delete("/follows/{kind}/{slug}", response_model=FollowState)
async def unfollow_term(
    kind: FollowKind = Path(...),
    slug: str = Path(..., min_length=1, max_length=200),
    user: dict = Depends(get_current_promking_user),
) -> FollowState:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_follows_schema(conn)
        term_id = await _term_id(conn, kind, slug)
        await conn.execute(
            "DELETE FROM follows WHERE viewer_id = $1 AND kind = $2 AND term_id = $3",
            int(user["id"]),
            kind,
            term_id,
        )
        return await _state(conn, int(user["id"]), kind, term_id)


@router.get("/me/follows", response_model=FollowListResponse)
async def list_my_follows(user: dict = Depends(get_current_promking_user)) -> FollowListResponse:
    pool = await get_pool()
    out: list[FollowedTerm] = []
    async with pool.acquire() as conn:
        await ensure_follows_schema(conn)
        for kind, (table, link) in _TABLES.items():
            link_table, link_col = link.split(".")
            rows = await conn.fetch(
                f"""
                SELECT t.id, t.name, t.slug, t.image_url, f.created_at AS followed_at,
                       (SELECT COUNT(*) FROM {link_table} l JOIN videos v ON v.id = l.video_id AND v.disabled_at IS NULL
                         WHERE l.{link_col} = t.id) AS video_count
                  FROM follows f JOIN {table} t ON t.id = f.term_id AND t.deleted_at IS NULL
                 WHERE f.viewer_id = $1 AND f.kind = $2
                 ORDER BY t.name
                """,
                int(user["id"]),
                kind,
            )
            out.extend(FollowedTerm(kind=kind, **dict(r)) for r in rows)
    return FollowListResponse(follows=out)


# ── notification endpoints ────────────────────────────────────────────────

@router.get("/me/notifications", response_model=NotificationListResponse)
async def list_my_notifications(
    unread_only: bool = Query(False),
    limit: int = Query(30, ge=1, le=100),
    user: dict = Depends(get_current_promking_user),
) -> NotificationListResponse:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_follows_schema(conn)
        rows = await conn.fetch(
            f"""
            SELECT n.id, n.kind, n.video_ids, n.created_at, n.updated_at, n.read_at,
                   COALESCE(p.name, s.name) AS term_name, COALESCE(p.slug, s.slug) AS term_slug
              FROM notifications n
              LEFT JOIN pornstars p ON n.kind = 'pornstars' AND p.id = n.term_id
              LEFT JOIN studios s ON n.kind = 'studios' AND s.id = n.term_id
             WHERE n.viewer_id = $1 {"AND n.read_at IS NULL" if unread_only else ""}
               AND COALESCE(p.slug, s.slug) IS NOT NULL
             ORDER BY (n.read_at IS NULL) DESC, n.updated_at DESC
             LIMIT $2
            """,
            int(user["id"]),
            limit,
        )
        # Newest four videos per notification, live ones only.
        wanted = sorted({vid for r in rows for vid in list(r["video_ids"])[-4:]})
        videos: dict[int, NotificationVideo] = {}
        if wanted:
            for v in await conn.fetch(
                """
                SELECT id, slug, title, thumbnail_url, duration_seconds
                  FROM videos WHERE id = ANY($1::int[]) AND disabled_at IS NULL
                """,
                wanted,
            ):
                videos[int(v["id"])] = NotificationVideo(**dict(v))
        unread = await conn.fetchval(
            "SELECT COUNT(*) FROM notifications WHERE viewer_id = $1 AND read_at IS NULL", int(user["id"])
        )
    items = [
        Notification(
            id=r["id"],
            kind=r["kind"],
            term_name=r["term_name"],
            term_slug=r["term_slug"],
            video_count=len(r["video_ids"]),
            videos=[videos[v] for v in reversed(list(r["video_ids"])[-4:]) if v in videos],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            read_at=r["read_at"],
        )
        for r in rows
    ]
    return NotificationListResponse(notifications=items, unread=int(unread or 0))


@router.post("/me/notifications/read", response_model=MarkReadResponse)
async def mark_notifications_read(
    body: MarkReadRequest,
    user: dict = Depends(get_current_promking_user),
) -> MarkReadResponse:
    """Mark the given notifications read, or all of them when `ids` is omitted."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_follows_schema(conn)
        if body.ids is None:
            res = await conn.execute(
                "UPDATE notifications SET read_at = now() WHERE viewer_id = $1 AND read_at IS NULL",
                int(user["id"]),
            )
        else:
            res = await conn.execute(
                "UPDATE notifications SET read_at = now() WHERE viewer_id = $1 AND read_at IS NULL AND id = ANY($2::int[])",
                int(user["id"]),
                body.ids,
            )
        unread = await conn.fetchval(
            "SELECT COUNT(*) FROM notifications WHERE viewer_id = $1 AND read_at IS NULL", int(user["id"])
        )
    marked = int(str(res).split()[-1]) if res else 0
    return MarkReadResponse(marked=marked, unread=int(unread or 0))
