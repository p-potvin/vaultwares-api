"""
Viewer profile endpoints behind the tube /account page tabs.

  GET    /viewers/me/favourites/slugs  every favourite slug (heart state, no 200 cap)
  GET    /viewers/me/library           favourites + liked videos, split into
                                       "watched" (Your Favorites) and "watchlist"
  GET    /viewers/me/history           watch history, one row per video
  DELETE /viewers/me/history/{slug}    drop one video from the history
  DELETE /viewers/me/history           clear the history for a site
  GET    /viewers/me/stats             numbers and charts for the Preferences tab

History removal detaches the play rows from the account (user_id and anon_id
set to NULL) instead of deleting them, so per-video view analytics survive.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query

from .ai.hydrate import hydrate_videos_by_ids
from .auth import get_current_promking_user
from .db import get_pool
from ._models import Site

router = APIRouter(prefix="/viewers", tags=["promking:viewers"])

LIBRARY_CAP = 3000
TZ_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-/]{0,63}$")


# ── rules shared with the taste profile and the client ─────────────────────

WATCH_FLOOR_S = 30
WATCH_CEIL_S = 120
WATCH_RATIO = 0.25
WATCH_DEFAULT_S = 60


def watch_threshold_seconds(duration_seconds: Optional[int]) -> int:
    """Seconds of actual playback that make a video count as watched.

    A quarter of the runtime, clamped to [30 s, 2 min]; 60 s when the runtime
    is unknown. Matches the taste profile's "partial watch" band.
    """
    if not duration_seconds or duration_seconds <= 0:
        return WATCH_DEFAULT_S
    return int(max(WATCH_FLOOR_S, min(WATCH_CEIL_S, duration_seconds * WATCH_RATIO)))


def is_watched(*, starts: int, watch_seconds: int, completed: bool, duration_seconds: Optional[int]) -> bool:
    """A play action plus enough watch time (or a completed playback)."""
    if starts <= 0 and watch_seconds <= 0:
        return False
    return bool(completed) or watch_seconds >= watch_threshold_seconds(duration_seconds)


def longest_streak(days: list[date]) -> int:
    best = cur = 0
    prev: Optional[date] = None
    for d in sorted(set(days)):
        cur = cur + 1 if prev is not None and d - prev == timedelta(days=1) else 1
        best = max(best, cur)
        prev = d
    return best


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (datetime, date)) else v


def _card(row: dict[str, Any]) -> dict[str, Any]:
    """Hydrated row → JSON-safe card dict."""
    out = dict(row)
    for k in ("uploaded_at", "created_at", "disabled_at"):
        out[k] = _iso(out.get(k))
    return out


# ── favourites (all slugs) ─────────────────────────────────────────────────

@router.get("/me/favourites/slugs")
async def my_favourite_slugs(site: Site = Query(...), user: dict = Depends(get_current_promking_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT DISTINCT v.slug
              FROM favourites f
              JOIN videos v       ON v.id = f.video_id
              JOIN video_sites vs ON vs.video_id = v.id
             WHERE f.user_id = $1 AND vs.site = $2 AND v.disabled_at IS NULL
            """,
            user["id"],
            site,
        )
    slugs = [r["slug"] for r in rows]
    return {"slugs": slugs, "total": len(slugs)}


# ── library: favourites + likes, watched vs watchlist ──────────────────────

@router.get("/me/library")
async def my_library(site: Site = Query(...), user: dict = Depends(get_current_promking_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            WITH fav AS (
                SELECT video_id, MIN(created_at) AS at FROM favourites WHERE user_id = $1 GROUP BY video_id
            ), lk AS (
                SELECT video_id, MAX(created_at) AS at FROM video_reactions
                 WHERE user_id = $1 AND reaction_type = 'like' GROUP BY video_id
            ), items AS (
                SELECT video_id FROM fav UNION SELECT video_id FROM lk
            ), pl AS (
                SELECT video_id,
                       COUNT(*) FILTER (WHERE COALESCE(duration_watched, 0) = 0)::int AS starts,
                       COALESCE(SUM(duration_watched), 0)::int AS secs,
                       COALESCE(MAX(completed), 0)::int AS completed,
                       MAX(created_at) AS last_played
                  FROM video_plays
                 WHERE user_id = $1 AND video_id IN (SELECT video_id FROM items)
                 GROUP BY video_id
            )
            SELECT i.video_id, f.at AS fav_at, l.at AS like_at,
                   COALESCE(p.starts, 0) AS starts, COALESCE(p.secs, 0) AS secs,
                   COALESCE(p.completed, 0) AS completed, p.last_played
              FROM items i
              LEFT JOIN fav f ON f.video_id = i.video_id
              LEFT JOIN lk  l ON l.video_id = i.video_id
              LEFT JOIN pl  p ON p.video_id = i.video_id
             WHERE EXISTS (SELECT 1 FROM video_sites vs WHERE vs.video_id = i.video_id AND vs.site = $2)
             ORDER BY COALESCE(f.at, l.at) DESC
             LIMIT $3
            """,
            user["id"],
            site,
            LIBRARY_CAP,
        )
    meta = {int(r["video_id"]): r for r in rows}
    hydrated = await hydrate_videos_by_ids(list(meta.keys()), site=site, onlyfans="any")

    watched: list[dict[str, Any]] = []
    watchlist: list[dict[str, Any]] = []
    fav_count = like_count = 0
    for vid, m in meta.items():
        row = hydrated.get(vid)
        if not row:
            continue
        card = _card(row)
        fav = m["fav_at"] is not None
        liked = m["like_at"] is not None
        fav_count += int(fav)
        like_count += int(liked)
        done = is_watched(
            starts=int(m["starts"]),
            watch_seconds=int(m["secs"]),
            completed=bool(m["completed"]),
            duration_seconds=card.get("duration_seconds"),
        )
        card.update({
            "favourited": fav,
            "liked": liked,
            "added_at": _iso(m["fav_at"] or m["like_at"]),
            "play_count": int(m["starts"]),
            "watch_seconds": int(m["secs"]),
            "completed": bool(m["completed"]),
            "last_played_at": _iso(m["last_played"]),
            "watched": done,
            "watch_threshold_seconds": watch_threshold_seconds(card.get("duration_seconds")),
        })
        (watched if done else watchlist).append(card)

    return {
        "watched": watched,
        "watchlist": watchlist,
        "totals": {
            "favourites": fav_count,
            "likes": like_count,
            "items": len(watched) + len(watchlist),
            "watched": len(watched),
            "watchlist": len(watchlist),
            "capped": len(rows) >= LIBRARY_CAP,
        },
        "rule": {
            "floor_seconds": WATCH_FLOOR_S,
            "ceil_seconds": WATCH_CEIL_S,
            "ratio": WATCH_RATIO,
            "default_seconds": WATCH_DEFAULT_S,
            "text": "Watched = played, and watched for a quarter of the runtime (between 30 s and 2 min), or played to the end.",
        },
    }


# ── history ────────────────────────────────────────────────────────────────

@router.get("/me/history")
async def my_history(
    site: Site = Query(...),
    q: Optional[str] = Query(None, max_length=120),
    limit: int = Query(48, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: dict = Depends(get_current_promking_user),
):
    params: list[Any] = [user["id"], site]
    title_sql = ""
    if q and q.strip():
        params.append(f"%{q.strip()}%")
        title_sql = f" AND v.title ILIKE ${len(params)}"
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT vp.video_id,
                   MAX(vp.created_at) AS last_played,
                   MIN(vp.created_at) AS first_played,
                   COUNT(*) FILTER (WHERE COALESCE(vp.duration_watched, 0) = 0)::int AS starts,
                   COALESCE(SUM(vp.duration_watched), 0)::int AS secs,
                   COALESCE(MAX(vp.completed), 0)::int AS completed
              FROM video_plays vp
              JOIN videos v ON v.id = vp.video_id
             WHERE vp.user_id = $1 AND vp.site = $2 AND v.disabled_at IS NULL{title_sql}
             GROUP BY vp.video_id
             ORDER BY MAX(vp.created_at) DESC
             LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
            """,
            *params,
            limit,
            offset,
        )
        total = await conn.fetchval(
            f"""
            SELECT COUNT(DISTINCT vp.video_id)
              FROM video_plays vp JOIN videos v ON v.id = vp.video_id
             WHERE vp.user_id = $1 AND vp.site = $2 AND v.disabled_at IS NULL{title_sql}
            """,
            *params,
        )
        paused = await conn.fetchval(
            """
            SELECT CASE WHEN jsonb_typeof(preferences) = 'object'
                        THEN COALESCE((preferences->>'history_paused')::boolean, false) ELSE false END
              FROM users WHERE id = $1
            """,
            user["id"],
        )
    hydrated = await hydrate_videos_by_ids([int(r["video_id"]) for r in rows], site=site, onlyfans="any")
    items: list[dict[str, Any]] = []
    for r in rows:
        row = hydrated.get(int(r["video_id"]))
        if not row:
            continue
        card = _card(row)
        dur = card.get("duration_seconds") or 0
        card.update({
            "last_played_at": _iso(r["last_played"]),
            "first_played_at": _iso(r["first_played"]),
            "play_count": int(r["starts"]),
            "watch_seconds": int(r["secs"]),
            "completed": bool(r["completed"]),
            "progress": round(min(1.0, int(r["secs"]) / dur), 3) if dur else None,
            "watched": is_watched(
                starts=int(r["starts"]), watch_seconds=int(r["secs"]),
                completed=bool(r["completed"]), duration_seconds=dur,
            ),
        })
        items.append(card)
    return {"items": items, "total": int(total or 0), "paused": bool(paused)}


async def _mark_taste_dirty(conn, user_id: int) -> None:
    try:
        await conn.execute("UPDATE user_taste_profiles SET dirty = true WHERE profile_key = $1", f"user:{user_id}")
    except Exception:
        pass


@router.delete("/me/history/{slug}")
async def remove_from_history(
    slug: str = Path(...),
    site: Site = Query(...),
    user: dict = Depends(get_current_promking_user),
):
    pool = await get_pool()
    async with pool.acquire() as conn:
        status = await conn.execute(
            """
            UPDATE video_plays vp SET user_id = NULL, anon_id = NULL
              FROM videos v
             WHERE v.id = vp.video_id AND v.slug = $3 AND vp.user_id = $1 AND vp.site = $2
            """,
            user["id"],
            site,
            slug,
        )
        await _mark_taste_dirty(conn, user["id"])
    return {"ok": True, "removed": int(status.split()[-1]) if status else 0}


@router.delete("/me/history")
async def clear_history(site: Site = Query(...), user: dict = Depends(get_current_promking_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        status = await conn.execute(
            "UPDATE video_plays SET user_id = NULL, anon_id = NULL WHERE user_id = $1 AND site = $2",
            user["id"],
            site,
        )
        await _mark_taste_dirty(conn, user["id"])
    return {"ok": True, "removed": int(status.split()[-1]) if status else 0}


# ── stats ──────────────────────────────────────────────────────────────────

@router.get("/me/stats")
async def my_stats(
    site: Site = Query(...),
    tz: str = Query("UTC", max_length=64),
    user: dict = Depends(get_current_promking_user),
):
    """Everything the Preferences tab charts. One connection, a handful of small aggregates."""
    tzname = tz if TZ_RE.match(tz or "") else "UTC"
    uid = user["id"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        valid_tz = await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_timezone_names WHERE name = $1)", tzname)
        if not valid_tz:
            tzname = "UTC"

        fav_ids_sql = """
            SELECT f.video_id FROM favourites f
              JOIN video_sites vs ON vs.video_id = f.video_id AND vs.site = $2
              JOIN videos v ON v.id = f.video_id AND v.disabled_at IS NULL
             WHERE f.user_id = $1
        """

        async def top(kind_table: str, link: str, col: str) -> list[dict[str, Any]]:
            rows = await conn.fetch(
                f"""
                SELECT t.slug, t.name, COUNT(*)::int AS n
                  FROM {link} l
                  JOIN {kind_table} t ON t.id = l.{col}
                 WHERE l.video_id IN ({fav_ids_sql})
                   AND t.deleted_at IS NULL AND t.disabled = false
                 GROUP BY t.slug, t.name
                 ORDER BY n DESC, t.name
                 LIMIT 12
                """,
                uid,
                site,
            )
            return [dict(r) for r in rows]

        top_categories = await top("categories", "video_categories", "category_id")
        top_pornstars = await top("pornstars", "video_pornstars", "pornstar_id")
        top_studios = await top("studios", "video_studios", "studio_id")

        counts = await conn.fetchrow(
            f"""
            SELECT
              (SELECT COUNT(*) FROM ({fav_ids_sql}) x)::int AS favourites,
              (SELECT COUNT(*) FROM video_reactions WHERE user_id = $1 AND reaction_type = 'like')::int AS likes,
              (SELECT COUNT(*) FROM video_reactions WHERE user_id = $1 AND reaction_type = 'dislike')::int AS dislikes,
              (SELECT COUNT(*) FROM video_plays WHERE user_id = $1 AND site = $2 AND COALESCE(duration_watched, 0) = 0)::int AS plays,
              (SELECT COUNT(DISTINCT video_id) FROM video_plays WHERE user_id = $1 AND site = $2)::int AS videos_played,
              (SELECT COALESCE(SUM(duration_watched), 0) FROM video_plays WHERE user_id = $1 AND site = $2)::bigint AS watch_seconds,
              (SELECT COALESCE(SUM(v.duration_seconds), 0) FROM videos v WHERE v.id IN ({fav_ids_sql}))::bigint AS favourites_runtime,
              (SELECT AVG(v.duration_seconds) FROM videos v WHERE v.id IN ({fav_ids_sql}) AND v.duration_seconds > 0)::float AS avg_fav_duration
            """,
            uid,
            site,
        )

        by_month = await conn.fetch(
            """
            WITH months AS (
                SELECT generate_series(date_trunc('month', now() AT TIME ZONE $3) - interval '11 months',
                                       date_trunc('month', now() AT TIME ZONE $3), interval '1 month') AS m
            )
            SELECT to_char(m.m, 'YYYY-MM') AS month,
                   (SELECT COUNT(*) FROM favourites f
                     WHERE f.user_id = $1
                       AND date_trunc('month', f.created_at AT TIME ZONE $3) = m.m
                       AND EXISTS (SELECT 1 FROM video_sites vs WHERE vs.video_id = f.video_id AND vs.site = $2))::int AS favourites,
                   (SELECT COALESCE(SUM(p.duration_watched), 0) FROM video_plays p
                     WHERE p.user_id = $1 AND p.site = $2
                       AND date_trunc('month', p.created_at AT TIME ZONE $3) = m.m)::int AS watch_seconds
              FROM months m
             ORDER BY m.m
            """,
            uid,
            site,
            tzname,
        )

        rhythm = await conn.fetch(
            """
            SELECT EXTRACT(ISODOW FROM created_at AT TIME ZONE $3)::int AS dow,
                   EXTRACT(HOUR FROM created_at AT TIME ZONE $3)::int AS hour,
                   COALESCE(SUM(duration_watched), 0)::int AS secs,
                   COUNT(*) FILTER (WHERE COALESCE(duration_watched, 0) = 0)::int AS starts
              FROM video_plays
             WHERE user_id = $1 AND site = $2
             GROUP BY 1, 2
            """,
            uid,
            site,
            tzname,
        )

        durations = await conn.fetch(
            f"""
            SELECT CASE
                     WHEN v.duration_seconds IS NULL OR v.duration_seconds <= 0 THEN 'unknown'
                     WHEN v.duration_seconds < 300 THEN '< 5 min'
                     WHEN v.duration_seconds < 600 THEN '5–10 min'
                     WHEN v.duration_seconds < 1200 THEN '10–20 min'
                     WHEN v.duration_seconds < 1800 THEN '20–30 min'
                     WHEN v.duration_seconds < 3600 THEN '30–60 min'
                     ELSE '60+ min'
                   END AS bucket,
                   COUNT(*)::int AS n
              FROM videos v
             WHERE v.id IN ({fav_ids_sql})
             GROUP BY 1
            """,
            uid,
            site,
        )

        release_years = await conn.fetch(
            f"""
            SELECT EXTRACT(YEAR FROM v.uploaded_at)::int AS year, COUNT(*)::int AS n
              FROM videos v
             WHERE v.id IN ({fav_ids_sql}) AND v.uploaded_at IS NOT NULL
             GROUP BY 1 ORDER BY 1
            """,
            uid,
            site,
        )

        longest = await conn.fetchrow(
            f"""
            SELECT v.slug, v.title, v.duration_seconds FROM videos v
             WHERE v.id IN ({fav_ids_sql}) AND v.duration_seconds > 0
             ORDER BY v.duration_seconds DESC LIMIT 1
            """,
            uid,
            site,
        )
        first_fav = await conn.fetchrow(
            """
            SELECT v.slug, v.title, f.created_at FROM favourites f
              JOIN videos v ON v.id = f.video_id
             WHERE f.user_id = $1 AND v.disabled_at IS NULL
               AND EXISTS (SELECT 1 FROM video_sites vs WHERE vs.video_id = f.video_id AND vs.site = $2)
             ORDER BY f.created_at ASC LIMIT 1
            """,
            uid,
            site,
        )
        most_replayed = await conn.fetchrow(
            """
            SELECT v.slug, v.title, COUNT(*)::int AS starts
              FROM video_plays p JOIN videos v ON v.id = p.video_id
             WHERE p.user_id = $1 AND p.site = $2 AND COALESCE(p.duration_watched, 0) = 0 AND v.disabled_at IS NULL
             GROUP BY v.slug, v.title
             ORDER BY starts DESC LIMIT 1
            """,
            uid,
            site,
        )
        oldest_release = await conn.fetchrow(
            f"""
            SELECT v.slug, v.title, v.uploaded_at FROM videos v
             WHERE v.id IN ({fav_ids_sql}) AND v.uploaded_at IS NOT NULL
             ORDER BY v.uploaded_at ASC LIMIT 1
            """,
            uid,
            site,
        )
        play_days = await conn.fetch(
            """
            SELECT DISTINCT (created_at AT TIME ZONE $3)::date AS d
              FROM video_plays WHERE user_id = $1 AND site = $2
            """,
            uid,
            site,
            tzname,
        )

    heat = [[0 for _ in range(24)] for _ in range(7)]
    by_hour = [0] * 24
    by_dow = [0] * 7
    night = total_secs = 0
    for r in rhythm:
        d = max(1, min(7, int(r["dow"]))) - 1
        h = max(0, min(23, int(r["hour"])))
        weight = int(r["secs"]) or int(r["starts"])
        heat[d][h] += weight
        by_hour[h] += weight
        by_dow[d] += weight
        total_secs += weight
        if h < 5:
            night += weight

    def ref(row: Any, extra: str | None = None) -> Optional[dict[str, Any]]:
        if not row:
            return None
        out = {"slug": row["slug"], "title": row["title"]}
        if extra:
            out[extra] = _iso(row[extra])
        return out

    member_since = user.get("created_at")
    member_days = (datetime.now(timezone.utc) - member_since).days if isinstance(member_since, datetime) else None
    weekday_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    top_dow = max(range(7), key=lambda i: by_dow[i]) if total_secs else None
    top_hour = max(range(24), key=lambda i: by_hour[i]) if total_secs else None

    return {
        "tz": tzname,
        "counts": {**dict(counts), "member_days": member_days},
        "top": {"categories": top_categories, "pornstars": top_pornstars, "studios": top_studios},
        "by_month": [dict(r) for r in by_month],
        "rhythm": {"heat": heat, "by_hour": by_hour, "by_weekday": by_dow, "weekday_labels": weekday_names},
        "durations": [dict(r) for r in durations],
        "release_years": [dict(r) for r in release_years],
        "facts": {
            "longest_favourite": ref(longest, "duration_seconds"),
            "first_favourite": ref(first_fav, "created_at"),
            "most_replayed": ref(most_replayed, "starts"),
            "oldest_release": ref(oldest_release, "uploaded_at"),
            "longest_streak_days": longest_streak([r["d"] for r in play_days]),
            "active_days": len(play_days),
            "night_owl_share": round(night / total_secs, 3) if total_secs else 0.0,
            "top_weekday": weekday_names[top_dow] if top_dow is not None else None,
            "top_hour": top_hour,
        },
    }
