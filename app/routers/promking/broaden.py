"""
"Broaden Your Interests" — similar-but-never-seen videos for the Favorites tab.

Pipeline (operator plan, revised after review):

1. Offline index. Exact top-K nearest neighbours for pornstars (K=50) and
   studios (K=30), stored in `entity_neighbors`. An entity's feature vector is
   the TF-IDF of the categories on its videos, plus a hashed block of the
   other entity kind (a pornstar's studios, a studio's pornstars) at half
   weight; similarity is cosine. Rebuilt only when a hash of the link tables
   changes, so scene ingestion (not just new entities) refreshes it. Triggered
   ten minutes after a scheduled fetch run, by a daily safety check, and once
   after startup; the hash check makes the extra calls no-ops.
2. Seeds. The viewer's anchors are their top positive pornstars and studios
   (taste affinities from favourites, likes and watches). Each anchor gives up
   to 3 unseen neighbours, preferring a middle similarity band (0.55–0.85)
   over near-clones, damped by catalogue size so prolific entities don't
   crowd out the long tail, then picked with MMR so the 10 + 10 seeds differ
   from each other.
3. Candidates. One batched query: the top 5 scenes per seed on this site,
   anti-joined against everything the viewer favourited, liked or played.
4. Rerank. Seed strength, the viewer's category affinity, popularity and
   freshness; then at most 1 scene per seed and 2 per studio. 20 videos.
5. Serving. Stale-while-revalidate per (viewer, site): the cached list is
   returned at once and rebuilt in the background after 24 h or 10 new
   favourite/like/play events.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, Query

from .ai.hydrate import hydrate_videos_by_ids
from .ai.taste import _compute_taxonomy_affinities, _gather_signals
from .auth import get_current_promking_user
from .db import get_admin_pool, get_pool
from .settings_routes import resolve_pornstar_gender
from .videos import build_gender_clause
from .viewers import require_admin
from ._models import Site

log = logging.getLogger(__name__)
router = APIRouter(prefix="/viewers", tags=["promking:viewers"])

# ── tunables (all echoed in the debug payload) ─────────────────────────────

K_NEIGHBORS = {"pornstars": 50, "studios": 30}
MIN_ENTITY_VIDEOS = 3
CATEGORY_DIMS = 500
HASH_DIMS = 256
CROSS_WEIGHT = 0.5

ANCHORS = {"pornstars": 8, "studios": 6}
SEEDS_PER_KIND = 10
SEEDS_PER_ANCHOR = 3
BAND_LO, BAND_HI = 0.55, 0.85
MIN_IN_BAND = 3
POP_DAMPING = 0.35
MMR_LAMBDA = 0.7
SCENES_PER_SEED = 5
SHELF_SIZE = 20
MAX_PER_SEED = 1
MAX_PER_STUDIO = 2
RERANK_WEIGHTS = {"seed": 0.45, "category": 0.25, "popularity": 0.2, "freshness": 0.1}

CACHE_TTL_S = 24 * 3600
CACHE_EVENT_DELTA = 10

KIND_SPEC = {
    # kind: (link table, id column, cross link table, cross id column)
    "pornstars": ("video_pornstars", "pornstar_id", "video_studios", "studio_id"),
    "studios": ("video_studios", "studio_id", "video_pornstars", "pornstar_id"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS entity_neighbors (
    kind text NOT NULL,
    entity_id integer NOT NULL,
    neighbor_id integer NOT NULL,
    sim real NOT NULL,
    rank smallint NOT NULL,
    PRIMARY KEY (kind, entity_id, neighbor_id)
);
CREATE INDEX IF NOT EXISTS entity_neighbors_rank_idx ON entity_neighbors (kind, entity_id, rank);
CREATE TABLE IF NOT EXISTS entity_neighbor_builds (
    kind text PRIMARY KEY,
    feature_hash text NOT NULL,
    entity_count integer NOT NULL DEFAULT 0,
    edge_count integer NOT NULL DEFAULT 0,
    dims integer NOT NULL DEFAULT 0,
    duration_ms integer NOT NULL DEFAULT 0,
    built_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS viewer_broaden_cache (
    user_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    site site NOT NULL,
    video_ids integer[] NOT NULL,
    debug jsonb NOT NULL DEFAULT '{}'::jsonb,
    signal_count integer NOT NULL DEFAULT 0,
    built_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, site)
);
"""
_schema_ready = False
_schema_lock = asyncio.Lock()
_build_lock = asyncio.Lock()
_inflight: set[tuple[int, str]] = set()
_bg_tasks: set[asyncio.Task] = set()


async def ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    async with _schema_lock:
        if not _schema_ready:
            await conn.execute(SCHEMA)
            _schema_ready = True


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


# ── 1. offline neighbour index ─────────────────────────────────────────────

async def feature_hash(conn) -> str:
    """Cheap fingerprint of everything the vectors are built from."""
    row = await conn.fetchrow(
        """
        SELECT
          (SELECT COUNT(*) FROM video_pornstars)  AS vp_n, (SELECT COALESCE(SUM(pornstar_id::bigint + video_id), 0) FROM video_pornstars) AS vp_s,
          (SELECT COUNT(*) FROM video_studios)    AS vs_n, (SELECT COALESCE(SUM(studio_id::bigint + video_id), 0) FROM video_studios) AS vs_s,
          (SELECT COUNT(*) FROM video_categories) AS vc_n, (SELECT COALESCE(SUM(category_id::bigint + video_id), 0) FROM video_categories) AS vc_s,
          (SELECT COUNT(*) FROM videos WHERE disabled_at IS NULL) AS v_n,
          (SELECT COUNT(*) FROM pornstars WHERE deleted_at IS NULL AND disabled = false) AS p_n,
          (SELECT COUNT(*) FROM studios WHERE deleted_at IS NULL AND disabled = false) AS s_n,
          (SELECT COUNT(*) FROM categories WHERE deleted_at IS NULL AND disabled = false) AS c_n
        """
    )
    raw = "|".join(str(row[k]) for k in row.keys())
    return hashlib.md5(raw.encode()).hexdigest()


def hashed_bucket(entity_id: int, dims: int = HASH_DIMS) -> int:
    return (int(entity_id) * 2654435761) % dims


def build_vectors(
    entity_ids: list[int],
    cat_rows: list[tuple[int, int, int]],
    cross_rows: list[tuple[int, int, int]],
    entity_video_counts: dict[int, int],
):
    """Feature matrix (L2-normalised rows) for the given entities.

    cat_rows / cross_rows are (entity_id, feature_id, count) triples.
    """
    import numpy as np

    index = {e: i for i, e in enumerate(entity_ids)}
    n = len(entity_ids)

    cat_freq: dict[int, int] = {}
    for e, c, _cnt in cat_rows:
        if e in index:
            cat_freq[c] = cat_freq.get(c, 0) + 1
    top_cats = sorted(cat_freq, key=lambda c: cat_freq[c], reverse=True)[:CATEGORY_DIMS]
    cat_col = {c: i for i, c in enumerate(top_cats)}

    cats = np.zeros((n, len(top_cats)), dtype=np.float32)
    for e, c, cnt in cat_rows:
        i = index.get(e)
        j = cat_col.get(c)
        if i is None or j is None:
            continue
        cats[i, j] = cnt / max(1, entity_video_counts.get(e, 1))
    if top_cats:
        df = np.array([cat_freq[c] for c in top_cats], dtype=np.float32)
        cats *= np.log(n / (1.0 + df)).clip(min=0.0)[None, :]

    cross = np.zeros((n, HASH_DIMS), dtype=np.float32)
    for e, x, cnt in cross_rows:
        i = index.get(e)
        if i is None:
            continue
        cross[i, hashed_bucket(x)] += cnt

    def _l2(m):
        norms = np.linalg.norm(m, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return m / norms

    mat = np.hstack([_l2(cats), CROSS_WEIGHT * _l2(cross)])
    return _l2(mat).astype(np.float32)


def top_k_neighbors(mat, entity_ids: list[int], k: int, block: int = 512) -> list[tuple[int, int, float, int]]:
    """Exact cosine top-k per row (self excluded), in row blocks to cap memory."""
    import numpy as np

    n = mat.shape[0]
    if n < 2:
        return []
    k = min(k, n - 1)
    ids = np.asarray(entity_ids)
    edges: list[tuple[int, int, float, int]] = []
    for start in range(0, n, block):
        stop = min(n, start + block)
        sims = mat[start:stop] @ mat.T
        sims[np.arange(stop - start), np.arange(start, stop)] = -1.0
        part = np.argpartition(-sims, k, axis=1)[:, :k]
        for r in range(stop - start):
            cols = part[r]
            order = cols[np.argsort(-sims[r, cols])]
            for rank, c in enumerate(order, start=1):
                s = float(sims[r, c])
                if s <= 0:
                    break
                edges.append((int(ids[start + r]), int(ids[c]), round(s, 5), rank))
    return edges


async def _build_kind(kind: str, fhash: str) -> dict[str, Any]:
    link, col, cross_link, cross_col = KIND_SPEC[kind]
    started = time.monotonic()
    pool = await get_admin_pool()
    async with pool.acquire() as conn:
        counts = await conn.fetch(
            f"""
            SELECT l.{col} AS e, COUNT(*)::int AS n
              FROM {link} l
              JOIN videos v ON v.id = l.video_id AND v.disabled_at IS NULL
              JOIN {kind} t ON t.id = l.{col} AND t.deleted_at IS NULL AND t.disabled = false
             GROUP BY 1 HAVING COUNT(*) >= $1
            """,
            MIN_ENTITY_VIDEOS,
        )
        entity_video_counts = {int(r["e"]): int(r["n"]) for r in counts}
        entity_ids = sorted(entity_video_counts)
        cat_rows = await conn.fetch(
            f"""
            SELECT l.{col} AS e, vc.category_id AS f, COUNT(*)::int AS n
              FROM {link} l
              JOIN video_categories vc ON vc.video_id = l.video_id
              JOIN videos v ON v.id = l.video_id AND v.disabled_at IS NULL
              JOIN categories c ON c.id = vc.category_id AND c.deleted_at IS NULL AND c.disabled = false
             WHERE l.{col} = ANY($1::int[])
             GROUP BY 1, 2
            """,
            entity_ids,
        )
        cross_rows = await conn.fetch(
            f"""
            SELECT l.{col} AS e, x.{cross_col} AS f, COUNT(*)::int AS n
              FROM {link} l
              JOIN {cross_link} x ON x.video_id = l.video_id
              JOIN videos v ON v.id = l.video_id AND v.disabled_at IS NULL
             WHERE l.{col} = ANY($1::int[])
             GROUP BY 1, 2
            """,
            entity_ids,
        )

    cat_t = [(int(r["e"]), int(r["f"]), int(r["n"])) for r in cat_rows]
    cross_t = [(int(r["e"]), int(r["f"]), int(r["n"])) for r in cross_rows]

    def _compute():
        mat = build_vectors(entity_ids, cat_t, cross_t, entity_video_counts)
        return mat.shape[1], top_k_neighbors(mat, entity_ids, K_NEIGHBORS[kind])

    dims, edges = await asyncio.to_thread(_compute)

    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM entity_neighbors WHERE kind = $1", kind)
            if edges:
                await conn.copy_records_to_table(
                    "entity_neighbors",
                    records=[(kind, e, nb, s, r) for e, nb, s, r in edges],
                    columns=["kind", "entity_id", "neighbor_id", "sim", "rank"],
                )
            duration_ms = int((time.monotonic() - started) * 1000)
            await conn.execute(
                """
                INSERT INTO entity_neighbor_builds (kind, feature_hash, entity_count, edge_count, dims, duration_ms, built_at)
                VALUES ($1, $2, $3, $4, $5, $6, now())
                ON CONFLICT (kind) DO UPDATE SET
                    feature_hash = excluded.feature_hash, entity_count = excluded.entity_count,
                    edge_count = excluded.edge_count, dims = excluded.dims,
                    duration_ms = excluded.duration_ms, built_at = now()
                """,
                kind, fhash, len(entity_ids), len(edges), dims, duration_ms,
            )
    return {"kind": kind, "entities": len(entity_ids), "edges": len(edges), "dims": dims, "duration_ms": duration_ms}


async def maybe_rebuild_neighbors(force: bool = False) -> dict[str, Any]:
    """Rebuild whichever kinds are out of date. Safe to call often."""
    if _build_lock.locked():
        return {"status": "busy"}
    async with _build_lock:
        pool = await get_admin_pool()
        async with pool.acquire() as conn:
            await ensure_schema(conn)
            fhash = await feature_hash(conn)
            stored = {r["kind"]: r["feature_hash"] for r in await conn.fetch("SELECT kind, feature_hash FROM entity_neighbor_builds")}
        results = []
        for kind in KIND_SPEC:
            if not force and stored.get(kind) == fhash:
                results.append({"kind": kind, "status": "unchanged"})
                continue
            try:
                results.append({**await _build_kind(kind, fhash), "status": "rebuilt"})
            except Exception as exc:  # keep the other kind going
                log.exception("entity neighbour build failed for %s", kind)
                results.append({"kind": kind, "status": "failed", "error": str(exc)[:300]})
        log.info("entity neighbour index: %s", results)
        return {"status": "done", "feature_hash": fhash, "kinds": results}


def request_neighbor_rebuild() -> None:
    """Fire-and-forget hash-checked rebuild (startup, post-fetch, daily)."""
    _spawn(maybe_rebuild_neighbors(force=False))


# ── 2. seed selection ──────────────────────────────────────────────────────

def damp_popularity(sim: float, scene_count: int) -> float:
    return sim / (1.0 + POP_DAMPING * math.log1p(max(0, scene_count)))


def band_filter(neighbours: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prefer the middle band; top up from just below it, then from above."""
    in_band = [n for n in neighbours if BAND_LO <= n["sim"] <= BAND_HI]
    if len(in_band) >= MIN_IN_BAND:
        return in_band
    below = [n for n in neighbours if n["sim"] < BAND_LO]
    above = [n for n in neighbours if n["sim"] > BAND_HI]
    return in_band + below[: MIN_IN_BAND - len(in_band)] + above


def mmr_select(
    candidates: list[dict[str, Any]],
    pair_sim: dict[tuple[int, int], float],
    k: int,
    per_anchor: int = SEEDS_PER_ANCHOR,
    lam: float = MMR_LAMBDA,
) -> list[dict[str, Any]]:
    """Maximal marginal relevance over candidate seeds (score already normalised 0..1)."""
    chosen: list[dict[str, Any]] = []
    per: dict[int, int] = {}
    pool = list(candidates)
    while pool and len(chosen) < k:
        best, best_val = None, -1e9
        for c in pool:
            if per.get(c["anchor_id"], 0) >= per_anchor:
                continue
            redundancy = max(
                (pair_sim.get((c["id"], s["id"]), pair_sim.get((s["id"], c["id"]), 0.0)) for s in chosen),
                default=0.0,
            )
            val = lam * c["score_norm"] - (1 - lam) * redundancy
            if val > best_val:
                best, best_val = c, val
        if best is None:
            break
        best["mmr"] = round(best_val, 4)
        chosen.append(best)
        per[best["anchor_id"]] = per.get(best["anchor_id"], 0) + 1
        pool = [c for c in pool if c["id"] != best["id"]]
    return chosen


def cap_diversity(items: list[dict[str, Any]], size: int = SHELF_SIZE) -> list[dict[str, Any]]:
    """At most MAX_PER_SEED scenes per seed entity and MAX_PER_STUDIO per studio."""
    out: list[dict[str, Any]] = []
    per_seed: dict[str, int] = {}
    per_studio: dict[str, int] = {}
    for it in items:
        seed = it["_seed"]
        studio = it.get("_studio")
        if per_seed.get(seed, 0) >= MAX_PER_SEED:
            continue
        if studio and per_studio.get(studio, 0) >= MAX_PER_STUDIO:
            continue
        out.append(it)
        per_seed[seed] = per_seed.get(seed, 0) + 1
        if studio:
            per_studio[studio] = per_studio.get(studio, 0) + 1
        if len(out) >= size:
            break
    return out


async def _seen_sets(conn, user_id: int) -> tuple[set[int], set[int], set[int]]:
    """(video ids, pornstar ids, studio ids) the viewer has favourited, liked or played."""
    vids = {
        int(r["video_id"])
        for r in await conn.fetch(
            """
            SELECT video_id FROM favourites WHERE user_id = $1
            UNION SELECT video_id FROM video_reactions WHERE user_id = $1
            UNION SELECT video_id FROM video_plays WHERE user_id = $1
            """,
            user_id,
        )
    }
    if not vids:
        return vids, set(), set()
    ps = {int(r["pornstar_id"]) for r in await conn.fetch("SELECT DISTINCT pornstar_id FROM video_pornstars WHERE video_id = ANY($1::int[])", list(vids))}
    ss = {int(r["studio_id"]) for r in await conn.fetch("SELECT DISTINCT studio_id FROM video_studios WHERE video_id = ANY($1::int[])", list(vids))}
    return vids, ps, ss


async def _signal_count(conn, user_id: int) -> int:
    return int(
        await conn.fetchval(
            """
            SELECT (SELECT COUNT(*) FROM favourites WHERE user_id = $1)
                 + (SELECT COUNT(*) FROM video_reactions WHERE user_id = $1)
                 + (SELECT COUNT(*) FROM video_plays WHERE user_id = $1 AND COALESCE(duration_watched, 0) = 0)
            """,
            user_id,
        )
        or 0
    )


async def _pick_seeds(conn, kind: str, anchors: list[dict[str, Any]], known: set[int], site: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if not anchors:
        return [], []
    link, col, _x, _y = KIND_SPEC[kind]
    anchor_ids = [a["id"] for a in anchors]
    weight = {a["id"]: a["score"] for a in anchors}

    gender_sql, gender_params = "", []
    if kind == "pornstars":
        frag, gender_params = build_gender_clause(await resolve_pornstar_gender(site), "t.gender", 4)
        gender_sql = f" AND {frag}" if frag else ""

    rows = await conn.fetch(
        f"""
        SELECT n.entity_id AS anchor_id, n.neighbor_id AS id, n.sim, n.rank, t.slug, t.name,
               (SELECT COUNT(*) FROM {link} l
                  JOIN video_sites vs ON vs.video_id = l.video_id AND vs.site = $3
                  JOIN videos v ON v.id = l.video_id AND v.disabled_at IS NULL
                 WHERE l.{col} = n.neighbor_id)::int AS scenes
          FROM entity_neighbors n
          JOIN {kind} t ON t.id = n.neighbor_id AND t.deleted_at IS NULL AND t.disabled = false
         WHERE n.kind = $1 AND n.entity_id = ANY($2::int[]){gender_sql}
         ORDER BY n.entity_id, n.rank
        """,
        kind,
        anchor_ids,
        site,
        *gender_params,
    )
    by_anchor: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        nid = int(r["id"])
        if nid in known or nid in weight or int(r["scenes"]) < 2:
            continue
        by_anchor.setdefault(int(r["anchor_id"]), []).append({
            "id": nid, "slug": r["slug"], "name": r["name"], "sim": float(r["sim"]),
            "rank": int(r["rank"]), "scenes": int(r["scenes"]), "anchor_id": int(r["anchor_id"]),
        })

    pool: dict[int, dict[str, Any]] = {}
    for aid, neigh in by_anchor.items():
        for n in band_filter(neigh)[: SEEDS_PER_ANCHOR * 3]:
            n["score"] = damp_popularity(n["sim"], n["scenes"]) * math.sqrt(max(0.05, weight.get(aid, 0.0)))
            if n["id"] not in pool or pool[n["id"]]["score"] < n["score"]:
                pool[n["id"]] = n
    cands = sorted(pool.values(), key=lambda c: c["score"], reverse=True)
    if not cands:
        return [], []
    top = cands[0]["score"] or 1.0
    for c in cands:
        c["score_norm"] = c["score"] / top

    ids = [c["id"] for c in cands]
    pair_rows = await conn.fetch(
        "SELECT entity_id, neighbor_id, sim FROM entity_neighbors WHERE kind = $1 AND entity_id = ANY($2::int[]) AND neighbor_id = ANY($2::int[])",
        kind,
        ids,
    )
    pair_sim = {(int(r["entity_id"]), int(r["neighbor_id"])): float(r["sim"]) for r in pair_rows}
    names = {a["id"]: a["name"] for a in anchors}
    seeds = mmr_select(cands, pair_sim, SEEDS_PER_KIND)
    for s in seeds:
        s["anchor_name"] = names.get(s["anchor_id"])
    return seeds, cands[:40]


# ── 3–4. candidates + rerank ───────────────────────────────────────────────

async def build_shelf(user_id: int, site: str) -> dict[str, Any]:
    started = time.monotonic()
    sig = await _gather_signals(user_id, None, f"user:{user_id}")
    tax = await _compute_taxonomy_affinities(sig["pos_weights"], sig["neg_ids"])
    cat_aff = {slug: info["score"] for slug, info in (tax.get("categories") or {}).items()}

    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_schema(conn)
        built = {r["kind"]: dict(r) for r in await conn.fetch("SELECT * FROM entity_neighbor_builds")}
        seen_vids, seen_p, seen_s = await _seen_sets(conn, user_id)
        signals = await _signal_count(conn, user_id)

        anchors: dict[str, list[dict[str, Any]]] = {}
        for kind in KIND_SPEC:
            aff = tax.get(kind) or {}
            top = sorted((v for v in aff.values() if v["score"] > 0), key=lambda v: v["score"], reverse=True)[: ANCHORS[kind] * 3]
            if not top:
                anchors[kind] = []
                continue
            # Anchors follow the site's performer-gender setting too, so the
            # "Because you like …" line never names someone the site hides.
            g_sql, g_params = "", []
            if kind == "pornstars":
                frag, g_params = build_gender_clause(await resolve_pornstar_gender(site), "gender", 2)
                g_sql = f" AND {frag}" if frag else ""
            idrows = await conn.fetch(
                f"SELECT id, slug FROM {kind} WHERE slug = ANY($1::text[]){g_sql}",
                [t["slug"] for t in top],
                *g_params,
            )
            idmap = {r["slug"]: int(r["id"]) for r in idrows}
            anchors[kind] = [{"id": idmap[t["slug"]], "slug": t["slug"], "name": t["name"], "score": t["score"]} for t in top if t["slug"] in idmap][: ANCHORS[kind]]

        seeds_p, pool_p = await _pick_seeds(conn, "pornstars", anchors["pornstars"], seen_p, site)
        seeds_s, pool_s = await _pick_seeds(conn, "studios", anchors["studios"], seen_s, site)

        cand_rows = []
        if seeds_p or seeds_s:
            cand_rows = await conn.fetch(
                """
                WITH links AS (
                    SELECT 'p'::text AS kind, l.pornstar_id AS eid, l.video_id FROM video_pornstars l WHERE l.pornstar_id = ANY($1::int[])
                    UNION ALL
                    SELECT 's'::text, l.studio_id, l.video_id FROM video_studios l WHERE l.studio_id = ANY($2::int[])
                ), ranked AS (
                    SELECT l.kind, l.eid, v.id, COALESCE(v.views, 0) AS views,
                           ROW_NUMBER() OVER (PARTITION BY l.kind, l.eid ORDER BY v.views DESC NULLS LAST, v.id DESC) AS rn
                      FROM links l
                      JOIN videos v ON v.id = l.video_id AND v.disabled_at IS NULL AND v.is_onlyfans = false
                     WHERE EXISTS (SELECT 1 FROM video_sites vs WHERE vs.video_id = v.id AND vs.site = $3)
                       AND NOT (v.id = ANY($4::int[]))
                )
                SELECT kind, eid, id, views FROM ranked WHERE rn <= $5
                """,
                [s["id"] for s in seeds_p],
                [s["id"] for s in seeds_s],
                site,
                list(seen_vids),
                SCENES_PER_SEED,
            )
        cand_ids = list(dict.fromkeys(int(r["id"]) for r in cand_rows))
        cat_rows = await conn.fetch(
            """
            SELECT vc.video_id, array_agg(c.slug) AS slugs
              FROM video_categories vc JOIN categories c ON c.id = vc.category_id
             WHERE vc.video_id = ANY($1::int[]) GROUP BY vc.video_id
            """,
            cand_ids,
        ) if cand_ids else []

    video_cats = {int(r["video_id"]): list(r["slugs"] or []) for r in cat_rows}
    seed_index = {("p", s["id"]): s for s in seeds_p} | {("s", s["id"]): s for s in seeds_s}
    hydrated = await hydrate_videos_by_ids(cand_ids, site=site)

    max_log_views = max((math.log1p(int(r["views"])) for r in cand_rows), default=1.0) or 1.0
    now = datetime.now(timezone.utc)
    scored: dict[int, dict[str, Any]] = {}
    for r in cand_rows:
        vid = int(r["id"])
        row = hydrated.get(vid)
        seed = seed_index.get((r["kind"], int(r["eid"])))
        if not row or not seed:
            continue
        cats = video_cats.get(vid, [])
        pos = [cat_aff[c] for c in cats if cat_aff.get(c, 0) > 0]
        neg = [cat_aff[c] for c in cats if cat_aff.get(c, 0) < 0]
        cat_score = (sum(pos) / len(pos) if pos else 0.0) + (sum(neg) / len(neg) if neg else 0.0)
        pop = math.log1p(int(r["views"])) / max_log_views
        rel = row.get("uploaded_at") or row.get("created_at")
        age_days = (now - rel).total_seconds() / 86400 if isinstance(rel, datetime) else 365.0
        fresh = math.exp(-max(0.0, age_days) / 365.0)
        parts = {
            "seed": seed["score_norm"],
            "category": max(-1.0, min(1.0, cat_score)),
            "popularity": pop,
            "freshness": fresh,
        }
        total = sum(RERANK_WEIGHTS[k] * v for k, v in parts.items())
        prev = scored.get(vid)
        if prev and prev["_score"] >= total:
            continue
        studios = row.get("studios") or []
        scored[vid] = {
            "id": vid,
            "_score": total,
            "_seed": f"{r['kind']}:{seed['id']}",
            "_studio": studios[0]["slug"] if studios else None,
            "parts": {k: round(v, 4) for k, v in parts.items()},
            "seed": {"kind": "pornstar" if r["kind"] == "p" else "studio", "slug": seed["slug"], "name": seed["name"],
                     "sim": seed["sim"], "via": seed.get("anchor_name")},
        }

    ranked = sorted(scored.values(), key=lambda x: x["_score"], reverse=True)
    shelf = cap_diversity(ranked)
    elapsed = int((time.monotonic() - started) * 1000)

    def _seed_view(s: dict[str, Any]) -> dict[str, Any]:
        return {k: s.get(k) for k in ("id", "slug", "name", "sim", "rank", "scenes", "score", "score_norm", "mmr", "anchor_name")}

    debug = {
        "built_ms": elapsed,
        "index": {k: {kk: (vv.isoformat() if isinstance(vv, datetime) else vv) for kk, vv in v.items()} for k, v in built.items()},
        "anchors": anchors,
        "seeds": {"pornstars": [_seed_view(s) for s in seeds_p], "studios": [_seed_view(s) for s in seeds_s]},
        "seed_pool": {"pornstars": [_seed_view(s) for s in pool_p], "studios": [_seed_view(s) for s in pool_s]},
        "candidates": len(cand_ids),
        "seen": {"videos": len(seen_vids), "pornstars": len(seen_p), "studios": len(seen_s)},
        "picks": [{"id": it["id"], "score": round(it["_score"], 4), "parts": it["parts"], "seed": it["seed"]} for it in shelf],
        "params": {
            "k_neighbors": K_NEIGHBORS, "anchors": ANCHORS, "seeds_per_kind": SEEDS_PER_KIND,
            "seeds_per_anchor": SEEDS_PER_ANCHOR, "band": [BAND_LO, BAND_HI], "pop_damping": POP_DAMPING,
            "mmr_lambda": MMR_LAMBDA, "scenes_per_seed": SCENES_PER_SEED, "max_per_seed": MAX_PER_SEED,
            "max_per_studio": MAX_PER_STUDIO, "rerank_weights": RERANK_WEIGHTS,
            "cache_ttl_s": CACHE_TTL_S, "cache_event_delta": CACHE_EVENT_DELTA,
        },
        "reason": None if shelf else ("no-anchors" if not (anchors["pornstars"] or anchors["studios"]) else ("no-index" if not built else "no-candidates")),
    }

    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO viewer_broaden_cache (user_id, site, video_ids, debug, signal_count, built_at)
            VALUES ($1, $2, $3, $4, $5, now())
            ON CONFLICT (user_id, site) DO UPDATE SET
                video_ids = excluded.video_ids, debug = excluded.debug,
                signal_count = excluded.signal_count, built_at = now()
            """,
            user_id, site, [it["id"] for it in shelf], debug, signals,
        )
    return {"video_ids": [it["id"] for it in shelf], "debug": debug, "signal_count": signals, "built_at": now}


async def _refresh(user_id: int, site: str) -> None:
    key = (user_id, site)
    try:
        await build_shelf(user_id, site)
    except Exception:
        log.exception("broaden shelf refresh failed for user %s", user_id)
    finally:
        _inflight.discard(key)


def is_stale(built_at: Optional[datetime], cached_signals: int, current_signals: int, now: Optional[datetime] = None) -> bool:
    if built_at is None:
        return True
    now = now or datetime.now(timezone.utc)
    return (now - built_at).total_seconds() > CACHE_TTL_S or (current_signals - cached_signals) >= CACHE_EVENT_DELTA


# ── 5. endpoints ───────────────────────────────────────────────────────────

@router.get("/me/broaden")
async def my_broaden_shelf(
    site: Site = Query(...),
    debug: bool = Query(False),
    user: dict = Depends(get_current_promking_user),
):
    uid = int(user["id"])
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_schema(conn)
        row = await conn.fetchrow(
            "SELECT video_ids, debug, signal_count, built_at FROM viewer_broaden_cache WHERE user_id = $1 AND site = $2",
            uid, site,
        )
        has_index = bool(await conn.fetchval("SELECT EXISTS (SELECT 1 FROM entity_neighbor_builds)"))
        signals = await _signal_count(conn, uid)
        seen = await conn.fetch(
            """
            SELECT video_id FROM favourites WHERE user_id = $1
            UNION SELECT video_id FROM video_reactions WHERE user_id = $1
            UNION SELECT video_id FROM video_plays WHERE user_id = $1
            """,
            uid,
        )
    seen_ids = {int(r["video_id"]) for r in seen}

    if not has_index:
        request_neighbor_rebuild()
        return {"status": "warming", "items": [], "built_at": None, "stale": True, "refreshing": False,
                "message": "The similarity index is being built. Check back in a few minutes."}

    refreshing = False
    if row is None:
        built = await build_shelf(uid, site)
        ids, dbg, built_at = built["video_ids"], built["debug"], built["built_at"]
        stale = False
    else:
        ids, dbg, built_at = list(row["video_ids"] or []), row["debug"] or {}, row["built_at"]
        stale = is_stale(built_at, int(row["signal_count"] or 0), signals)
        if stale and (uid, site) not in _inflight:
            _inflight.add((uid, site))
            _spawn(_refresh(uid, site))
            refreshing = True

    hydrated = await hydrate_videos_by_ids([i for i in ids if i not in seen_ids], site=site)
    picks = {p["id"]: p for p in (dbg.get("picks") or [])}
    items = []
    for vid in ids:
        r = hydrated.get(vid)
        if not r:
            continue
        card = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in r.items()}
        p = picks.get(vid) or {}
        seed = p.get("seed") or {}
        card["broaden"] = {"seed": seed, "score": p.get("score"), "parts": p.get("parts")}
        if seed.get("name"):
            card["reason"] = f"Because you like {seed['via']}" if seed.get("via") else f"New: {seed['name']}"
        items.append(card)

    out = {
        "status": "ok" if items else (dbg.get("reason") or "empty"),
        "items": items,
        "built_at": built_at.isoformat() if isinstance(built_at, datetime) else built_at,
        "stale": stale,
        "refreshing": refreshing,
    }
    if debug:
        out["debug"] = dbg
    return out


@router.get("/admin/broaden/index")
async def broaden_index_status(_admin: dict = Depends(require_admin)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_schema(conn)
        rows = await conn.fetch("SELECT * FROM entity_neighbor_builds ORDER BY kind")
        current = await feature_hash(conn)
    return {
        "current_feature_hash": current,
        "builds": [
            {**{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in dict(r).items()}, "up_to_date": r["feature_hash"] == current}
            for r in rows
        ],
        "building": _build_lock.locked(),
    }


@router.post("/admin/broaden/index/rebuild")
async def broaden_index_rebuild(force: bool = Query(False), _admin: dict = Depends(require_admin)):
    return await maybe_rebuild_neighbors(force=force)
