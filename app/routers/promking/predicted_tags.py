"""Predicted categories: tags the vision lab's probes give a video, kept apart from the human tags.

Plan: Prom-King/shared-tube ``docs/video-understanding-plan.md`` §6 step 2 ("write predicted tags back, flagged,
through a vaultwares-api batch endpoint; never over human categories").

Why a table of its own instead of a flag on ``video_categories``: every public listing hides a video that has a
disabled or undesirable category, and admin edits replace a video's ``video_categories`` wholesale. A wrong
prediction must never hide (or un-hide) a video, and an admin edit must never be undone by the next lab run, so
predictions live in ``video_predicted_categories`` and are read on purpose where they help (the search text, the
video page's "suggested tags").

Rules the writes keep:
  * a label maps to an **existing** category (name or slug, merges followed); predictions never create categories,
    and never land on a disabled, undesirable or deleted one;
  * a pair a human already tagged is skipped (the human tag wins);
  * a prediction an admin rejected stays rejected: later runs don't bring it back.

The table is created here on first use (``CREATE TABLE IF NOT EXISTS``), like ``search_clicks``; the Drizzle schema
in shared-tube declares the same table.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any, Iterable

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query

from ._models import (
    BatchError,
    BatchPredictedTagsRequest,
    BatchPredictedTagsResponse,
    PredictedTermRef,
    RevertPredictedTagsRequest,
)
from .db import get_pool
from .viewers import require_admin

router = APIRouter(prefix="/videos", tags=["promking:videos"])

PREDICTED_SCHEMA = """
CREATE TABLE IF NOT EXISTS video_predicted_categories (
    video_id integer NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    category_id integer NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    score real NOT NULL,
    model text NOT NULL,
    rejected_at timestamp with time zone,
    created_at timestamp with time zone NOT NULL DEFAULT now(),
    updated_at timestamp with time zone NOT NULL DEFAULT now(),
    PRIMARY KEY (video_id, category_id)
);
CREATE INDEX IF NOT EXISTS video_predicted_categories_category_idx ON video_predicted_categories (category_id);
CREATE INDEX IF NOT EXISTS video_predicted_categories_updated_idx ON video_predicted_categories (updated_at);
"""

_schema_ready = False
_schema_lock = asyncio.Lock()


async def ensure_schema(conn: asyncpg.Connection) -> None:
    global _schema_ready
    if _schema_ready:
        return
    async with _schema_lock:
        if not _schema_ready:
            await conn.execute(PREDICTED_SCHEMA)
            _schema_ready = True


def slugify(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", label.strip().lower()).strip("-")


def resolve_labels(labels: Iterable[str], rows: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Label -> category id, from ``categories`` rows (id, name, slug, merged_into_id, disabled, undesirable,
    deleted_at). Matches the name case-insensitively, then the slug; follows ``merged_into_id`` (up to 5 hops);
    a label whose category ends up disabled, undesirable or deleted is left out."""
    by_id: dict[int, dict[str, Any]] = {}
    by_name: dict[str, int] = {}
    by_slug: dict[str, int] = {}
    for r in rows:
        cid = int(r["id"])
        by_id[cid] = r
        if not r.get("merged_into_id") and not r.get("deleted_at"):
            by_name.setdefault(str(r["name"]).strip().lower(), cid)
            by_slug.setdefault(str(r["slug"]), cid)
    for r in by_id.values():  # merged-away names still resolve, through their target
        by_name.setdefault(str(r["name"]).strip().lower(), int(r["id"]))
        by_slug.setdefault(str(r["slug"]), int(r["id"]))

    out: dict[str, int] = {}
    for label in labels:
        key = label.strip().lower()
        cid = by_name.get(key) or by_slug.get(slugify(label))
        for _ in range(5):
            row = by_id.get(cid) if cid is not None else None
            if row is None or not row.get("merged_into_id"):
                break
            cid = int(row["merged_into_id"])
        row = by_id.get(cid) if cid is not None else None
        if row is None or row.get("disabled") or row.get("undesirable") or row.get("deleted_at"):
            continue
        out[label] = int(cid)
    return out


async def _category_rows(conn: asyncpg.Connection, labels: list[str]) -> list[dict[str, Any]]:
    """Categories a label can name, plus every merge target on their chains."""
    rows = [dict(r) for r in await conn.fetch(
        """
        SELECT id, name, slug, merged_into_id, disabled, undesirable, deleted_at
          FROM categories
         WHERE lower(name) = ANY($1::text[]) OR slug = ANY($2::text[])
        """,
        [l.strip().lower() for l in labels],
        [slugify(l) for l in labels],
    )]
    seen = {r["id"] for r in rows}
    todo = {r["merged_into_id"] for r in rows if r["merged_into_id"]} - seen
    for _ in range(5):
        if not todo:
            break
        more = [dict(r) for r in await conn.fetch(
            "SELECT id, name, slug, merged_into_id, disabled, undesirable, deleted_at FROM categories "
            "WHERE id = ANY($1::int[])",
            list(todo),
        )]
        rows.extend(more)
        seen |= {r["id"] for r in more}
        todo = {r["merged_into_id"] for r in more if r["merged_into_id"]} - seen
    return rows


@router.post("/batch/predicted-categories", response_model=BatchPredictedTagsResponse)
async def batch_set_predicted_categories(
    payload: BatchPredictedTagsRequest, _admin: dict = Depends(require_admin)
) -> BatchPredictedTagsResponse:
    """Writes the vision lab's predicted categories for a batch of videos (idempotent; safe to re-run)."""
    items = {item.video_id: item for item in payload.items}
    labels = sorted({t.label for item in payload.items for t in item.tags})
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_schema(conn)
        async with conn.transaction():
            found = {
                r["id"] for r in await conn.fetch("SELECT id FROM videos WHERE id = ANY($1::int[])", list(items))
            }
            label_to_cat = resolve_labels(labels, await _category_rows(conn, labels)) if labels else {}
            human = {
                (r["video_id"], r["category_id"])
                for r in await conn.fetch(
                    "SELECT video_id, category_id FROM video_categories WHERE video_id = ANY($1::int[])",
                    list(found),
                )
            }
            unmatched: dict[str, int] = {}
            pairs: dict[tuple[int, int], float] = {}
            skipped_human = 0
            for vid in found:
                for tag in items[vid].tags:
                    cid = label_to_cat.get(tag.label)
                    if cid is None:
                        unmatched[tag.label] = unmatched.get(tag.label, 0) + 1
                        continue
                    if (vid, cid) in human:
                        skipped_human += 1
                        continue
                    pairs[(vid, cid)] = max(pairs.get((vid, cid), 0.0), float(tag.score))

            vids = [p[0] for p in pairs]
            cids = [p[1] for p in pairs]
            removed = 0
            if payload.replace and found:
                status = await conn.execute(
                    """
                    DELETE FROM video_predicted_categories AS p
                     WHERE p.video_id = ANY($1::int[]) AND p.model = $2 AND p.rejected_at IS NULL
                       AND NOT EXISTS (SELECT 1 FROM unnest($3::int[], $4::int[]) AS x(v, c)
                                        WHERE x.v = p.video_id AND x.c = p.category_id)
                    """,
                    list(found), payload.model, vids, cids,
                )
                removed = int(status.split()[-1])
            written = 0
            if pairs:
                status = await conn.execute(
                    """
                    INSERT INTO video_predicted_categories (video_id, category_id, score, model)
                    SELECT x.v, x.c, x.s, $4 FROM unnest($1::int[], $2::int[], $3::real[]) AS x(v, c, s)
                    ON CONFLICT (video_id, category_id) DO UPDATE
                       SET score = EXCLUDED.score, model = EXCLUDED.model, updated_at = now()
                     WHERE video_predicted_categories.rejected_at IS NULL
                       AND (video_predicted_categories.score IS DISTINCT FROM EXCLUDED.score
                            OR video_predicted_categories.model IS DISTINCT FROM EXCLUDED.model)
                    """,
                    vids, cids, [pairs[p] for p in pairs], payload.model,
                )
                written = int(status.split()[-1])
    errors = [BatchError(video_id=v, reason="video not found") for v in items if v not in found]
    return BatchPredictedTagsResponse(
        videos=len(found), written=written, removed=removed, skipped_human=skipped_human,
        unmatched_labels=unmatched, errors=errors,
    )


@router.post("/batch/predicted-categories/revert")
async def batch_revert_predicted_categories(
    payload: RevertPredictedTagsRequest, _admin: dict = Depends(require_admin)
) -> dict[str, int]:
    """Removes one model's predictions (all videos, or the listed ones). Rejections are kept."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_schema(conn)
        if payload.video_ids:
            status = await conn.execute(
                "DELETE FROM video_predicted_categories WHERE model = $1 AND rejected_at IS NULL "
                "AND video_id = ANY($2::int[])",
                payload.model, payload.video_ids,
            )
        else:
            status = await conn.execute(
                "DELETE FROM video_predicted_categories WHERE model = $1 AND rejected_at IS NULL", payload.model
            )
    return {"removed": int(status.split()[-1])}


@router.delete("/{video_id}/predicted-categories/{category_id}")
async def reject_predicted_category(
    video_id: int, category_id: int, _admin: dict = Depends(require_admin)
) -> dict[str, bool]:
    """An admin says a prediction is wrong: hidden from now on, and later lab runs don't bring it back."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_schema(conn)
        status = await conn.execute(
            "UPDATE video_predicted_categories SET rejected_at = now(), updated_at = now() "
            "WHERE video_id = $1 AND category_id = $2 AND rejected_at IS NULL",
            video_id, category_id,
        )
    if status.split()[-1] == "0":
        raise HTTPException(status_code=404, detail="no such prediction")
    return {"ok": True}


#: Verdicts on predictions, for the vision lab's training (operator, Thu, 17 Dec 2026: "all tags, negatives or
#: positives, will be recycled"). verdict "rejected": an admin removed it (hard negative); "confirmed": a human tag
#: now exists on the same pair (positive); "open": neither yet. Keyset-paged on (video_id, category_id).
VERDICTS_SQL = """
SELECT p.video_id, p.category_id, c.name, c.slug, p.score, p.model, p.rejected_at, p.updated_at,
       CASE WHEN p.rejected_at IS NOT NULL THEN 'rejected'
            WHEN vc.video_id IS NOT NULL THEN 'confirmed'
            ELSE 'open' END AS verdict
  FROM video_predicted_categories p
  JOIN categories c ON c.id = p.category_id
  LEFT JOIN video_categories vc ON vc.video_id = p.video_id AND vc.category_id = p.category_id
 WHERE (p.video_id, p.category_id) > ($1::int, $2::int)
   AND ($3::timestamptz IS NULL OR p.updated_at >= $3::timestamptz)
   AND ($4::text IS NULL OR p.model = $4::text)
   AND ($5::boolean OR p.rejected_at IS NOT NULL OR vc.video_id IS NOT NULL)
 ORDER BY p.video_id, p.category_id
 LIMIT $6
"""


@router.get("/batch/predicted-categories/verdicts")
async def predicted_category_verdicts(
    after_video: int = 0,
    after_category: int = 0,
    since: datetime | None = None,
    model: str | None = None,
    include_open: bool = False,
    limit: int = Query(default=1000, ge=1, le=5000),
    _admin: dict = Depends(require_admin),
) -> dict[str, Any]:
    """Read-only: predictions with a human verdict (rejected = negative, confirmed = positive), for training.
    ``include_open`` adds the ones nobody judged yet. Page with ``next`` until it is null."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_schema(conn)
        rows = await conn.fetch(VERDICTS_SQL, after_video, after_category, since, model, include_open, limit)
    items = [{"video_id": r["video_id"], "category_id": r["category_id"], "name": r["name"], "slug": r["slug"],
              "score": round(float(r["score"]), 4), "model": r["model"], "verdict": r["verdict"],
              "rejected_at": r["rejected_at"].isoformat() if r["rejected_at"] else None,
              "updated_at": r["updated_at"].isoformat()} for r in rows]
    nxt = ({"after_video": rows[-1]["video_id"], "after_category": rows[-1]["category_id"]}
           if len(rows) == limit else None)
    return {"items": items, "next": nxt}


async def fetch_for_video(conn: asyncpg.Connection, video_id: int) -> list[PredictedTermRef]:
    """A video's live predictions for its page, best first: not rejected, not already a human tag, category
    usable. Empty (never an error) when the table doesn't exist yet, so the video page can't break on it."""
    try:
        rows = await conn.fetch(
            """
            SELECT c.id, c.name, c.slug, p.score
              FROM video_predicted_categories p
              JOIN categories c ON c.id = p.category_id
             WHERE p.video_id = $1 AND p.rejected_at IS NULL
               AND c.deleted_at IS NULL AND c.disabled = false AND c.undesirable = false
               AND NOT EXISTS (SELECT 1 FROM video_categories vc
                                WHERE vc.video_id = p.video_id AND vc.category_id = p.category_id)
             ORDER BY p.score DESC, c.name ASC
             LIMIT 12
            """,
            video_id,
        )
    except asyncpg.exceptions.UndefinedTableError:
        return []
    return [PredictedTermRef(id=r["id"], name=r["name"], slug=r["slug"], score=round(float(r["score"]), 3))
            for r in rows]


#: For bulk readers (the search-text export): a video's live predicted category names, best first.
PREDICTED_NAMES_SQL = """(SELECT array_agg(c.name ORDER BY p.score DESC)
     FROM video_predicted_categories p JOIN categories c ON c.id = p.category_id
    WHERE p.video_id = v.id AND p.rejected_at IS NULL
      AND c.deleted_at IS NULL AND c.disabled = false AND c.undesirable = false)"""


__all__ = ["router", "ensure_schema", "fetch_for_video", "resolve_labels", "PREDICTED_NAMES_SQL", "VERDICTS_SQL"]
