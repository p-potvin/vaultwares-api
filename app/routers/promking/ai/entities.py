"""Tailnet-only pornstar embedding export and semantic pornstar search.

Studios are never embedded (operator, Fri 04 Dec 2026): they are matched by name only (keyword search), and their
names stay in each video's document.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, Query

from .._models import Site
from ..db import get_pool
from ..settings_routes import resolve_pornstar_gender
from ..videos import build_gender_clause
from . import raggae_client
from .docs import ALL_SITES, build_pornstar_doc, pick_refs
from .tailnet import require_tailnet

router = APIRouter(tags=["promking:ai:entities"])

Kind = Literal["pornstar"]

# Prod DB: every export page is one read-only transaction with a hard statement timeout,
# paged by id, so it never holds more than AccessShare locks for long.
EXPORT_STATEMENT_TIMEOUT = "20s"

# Scene jsonb is an object (catalogue match) or a JSON string (older raw TPDB rows); normalise it once.
_SCENE_JSON = """
    CASE WHEN jsonb_typeof(vrs.data) = 'object' THEN vrs.data
         WHEN jsonb_typeof(vrs.data) = 'string' AND pg_input_is_valid(vrs.data #>> '{}', 'jsonb')
              THEN (vrs.data #>> '{}')::jsonb
    END
"""
_NORM = "lower(regexp_replace({0}, '[^[:alnum:]]', '', 'g'))"

_ENTITY_SQL: dict[str, str] = {
    "pornstar": f"""
WITH ents AS (
    SELECT p.id, p.name, p.gender::text AS gender, p.description
      FROM pornstars p
     WHERE p.id > $1 AND p.deleted_at IS NULL AND p.disabled = false
       AND p.merged_into_id IS NULL AND p.undesirable = false
       AND coalesce(p.gender::text, 'unknown') <> 'male'   -- male performers are shown nowhere: never embedded
     ORDER BY p.id
     LIMIT $2
), ev AS (
    SELECT e.id AS eid, v.id AS vid, v.title, v.views
      FROM ents e
      JOIN video_pornstars vp ON vp.pornstar_id = e.id
      JOIN videos v ON v.id = vp.video_id AND v.disabled_at IS NULL AND v.is_onlyfans = false
), sd AS (
    SELECT ev.eid, {_SCENE_JSON} AS d
      FROM ev JOIN vault_raggae_scenes vrs ON vrs.video_id = ev.vid
), cats AS (
    SELECT eid, array_agg(name ORDER BY n DESC, name) FILTER (WHERE rk <= 12) AS names FROM (
        SELECT ev.eid, c.name, count(*) n, row_number() OVER (PARTITION BY ev.eid ORDER BY count(*) DESC, c.name) rk
          FROM ev JOIN video_categories vc ON vc.video_id = ev.vid
          JOIN categories c ON c.id = vc.category_id AND c.deleted_at IS NULL AND c.disabled = false
         GROUP BY ev.eid, c.name) x GROUP BY eid
), studs AS (
    SELECT eid, array_agg(name ORDER BY n DESC, name) FILTER (WHERE rk <= 6) AS names FROM (
        SELECT ev.eid, s.name, count(*) n, row_number() OVER (PARTITION BY ev.eid ORDER BY count(*) DESC, s.name) rk
          FROM ev JOIN video_studios vs ON vs.video_id = ev.vid
          JOIN studios s ON s.id = vs.studio_id AND s.deleted_at IS NULL AND s.disabled = false
         GROUP BY ev.eid, s.name) x GROUP BY eid
), costars AS (
    SELECT eid, array_agg(name ORDER BY n DESC, name) FILTER (WHERE rk <= 6) AS names FROM (
        SELECT ev.eid, p2.name, count(*) n, row_number() OVER (PARTITION BY ev.eid ORDER BY count(*) DESC, p2.name) rk
          FROM ev JOIN video_pornstars vp2 ON vp2.video_id = ev.vid AND vp2.pornstar_id <> ev.eid
          JOIN pornstars p2 ON p2.id = vp2.pornstar_id AND p2.deleted_at IS NULL AND p2.disabled = false
         GROUP BY ev.eid, p2.name) x GROUP BY eid
), tags AS (
    SELECT eid, array_agg(tag ORDER BY n DESC, tag) FILTER (WHERE rk <= 20) AS names FROM (
        SELECT sd.eid, t->>'name' AS tag, count(*) n,
               row_number() OVER (PARTITION BY sd.eid ORDER BY count(*) DESC, t->>'name') rk
          FROM sd CROSS JOIN LATERAL jsonb_array_elements(
                 CASE WHEN jsonb_typeof(sd.d->'tags') = 'array' THEN sd.d->'tags' ELSE '[]'::jsonb END) t
         WHERE coalesce(t->>'name', '') <> ''
         GROUP BY sd.eid, t->>'name') x GROUP BY eid
), refs AS (
    SELECT sd.eid, coalesce(sd.d->>'source', 'tpdb') AS src,
           coalesce(pf->'parent'->>'id', pf->>'id') AS rid, count(*) AS n
      FROM sd JOIN ents e ON e.id = sd.eid
      CROSS JOIN LATERAL jsonb_array_elements(
             CASE WHEN jsonb_typeof(sd.d->'performers') = 'array' THEN sd.d->'performers' ELSE '[]'::jsonb END) pf
     WHERE {_NORM.format("pf->>'name'")} = {_NORM.format("e.name")}
     GROUP BY 1, 2, 3
), titles AS (
    SELECT eid, array_agg(title ORDER BY rk) FILTER (WHERE rk <= 5) AS names FROM (
        SELECT eid, title, row_number() OVER (PARTITION BY eid ORDER BY views DESC NULLS LAST, vid) rk FROM ev) x
     GROUP BY eid
)
SELECT e.id, e.name, e.gender, e.description,
       (SELECT count(*) FROM ev WHERE ev.eid = e.id) AS video_count,
       cats.names AS categories, studs.names AS studios, costars.names AS costars,
       tags.names AS tags, titles.names AS titles,
       (SELECT coalesce(jsonb_agg(jsonb_build_object('src', src, 'rid', rid, 'n', n)), '[]'::jsonb)
          FROM refs WHERE refs.eid = e.id) AS refs
  FROM ents e
  LEFT JOIN cats ON cats.eid = e.id
  LEFT JOIN studs ON studs.eid = e.id
  LEFT JOIN costars ON costars.eid = e.id
  LEFT JOIN tags ON tags.eid = e.id
  LEFT JOIN titles ON titles.eid = e.id
 ORDER BY e.id
""",
}


def entity_export_item(kind: str, row: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Turn one export row into a vault-raggae entity upsert item (None when it has no active videos)."""
    if kind != "pornstar" or int(row.get("video_count") or 0) <= 0:
        return None
    text = build_pornstar_doc(
        name=row["name"],
        gender=row.get("gender"),
        description=row.get("description"),
        studios=row.get("studios") or [],
        categories=row.get("categories") or [],
        tags=row.get("tags") or [],
        costars=row.get("costars") or [],
        titles=row.get("titles") or [],
    )
    return {
        "kind": kind,
        "entity_id": int(row["id"]),
        "name": row["name"],
        "video_count": int(row["video_count"]),
        "sites": list(ALL_SITES),
        "refs": pick_refs(row.get("refs") or []),
        "text": text,
    }


@router.get("/export-entity-docs")
async def ai_export_entity_docs(
    kind: Kind = Query(...),
    cursor_id: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    _ip: str = Depends(require_tailnet),
):
    """Export pornstar documents for vault-raggae (which enriches them from its StashDB/TPDB scene catalogue)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            await conn.execute(f"SET LOCAL statement_timeout = '{EXPORT_STATEMENT_TIMEOUT}'")
            await conn.execute("SET LOCAL lock_timeout = '2s'")
            rows = await conn.fetch(_ENTITY_SQL[kind], cursor_id, limit)

    items: list[dict[str, Any]] = []
    next_cursor = cursor_id
    for r in rows:
        next_cursor = max(next_cursor, int(r["id"]))
        item = entity_export_item(kind, dict(r))
        if item:
            items.append(item)
    return {"kind": kind, "items": items, "next_cursor": next_cursor, "has_more": len(rows) == limit}


@router.get("/entities/search")
async def ai_entity_search(
    site: Site = Query(...),
    q: str = Query(..., min_length=1),
    limit: int = Query(12, ge=1, le=48),
    _ip: str = Depends(require_tailnet),
):
    """Semantic pornstar search ("redhead with tattoos", "petite czech blonde"). Studios: keyword search only."""
    kinds = ["pornstar"]
    try:
        status_code, data = await raggae_client.post_json(
            "/v1/promking/entities/search",
            {"q": q.strip(), "kinds": kinds, "k": limit * 2, "site": site},
            timeout=6.0,
        )
    except raggae_client.RaggaeOfflineError:
        return {"query": q, "degraded": True, "items": []}
    if status_code != 200 or not isinstance(data, dict):
        return {"query": q, "degraded": True, "items": []}

    hits = data.get("results") or []
    by_kind: dict[str, list[int]] = {}
    for h in hits:
        by_kind.setdefault(str(h.get("kind")), []).append(int(h["entity_id"]))

    rows: dict[tuple[str, int], dict[str, Any]] = {}
    pool = await get_pool()
    async with pool.acquire() as conn:
        if by_kind.get("pornstar"):
            gender = await resolve_pornstar_gender(site)
            clause, extra = build_gender_clause(gender, "p.gender", 2)
            where = f"AND {clause}" if clause else ""
            for r in await conn.fetch(
                f"""SELECT p.id, p.name, p.slug, p.image_url, p.gender::text AS gender
                      FROM pornstars p
                     WHERE p.id = ANY($1::int[]) AND p.deleted_at IS NULL AND p.disabled = false
                       AND p.undesirable = false {where}""",
                by_kind["pornstar"], *extra,
            ):
                rows[("pornstar", int(r["id"]))] = dict(r)

    items: list[dict[str, Any]] = []
    for h in hits:
        key = (str(h.get("kind")), int(h["entity_id"]))
        row = rows.get(key)
        if row:
            items.append({**row, "kind": key[0], "similarity": round(float(h.get("similarity") or 0.0), 4)})
        if len(items) >= limit:
            break
    return {"query": q, "degraded": False, "items": items}
