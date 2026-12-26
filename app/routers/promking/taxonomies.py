"""Pornstars / studios / categories catalog operations."""
from __future__ import annotations

from dataclasses import dataclass
import asyncio
import os
from pathlib import Path as FsPath
import re
import time

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from fastapi.responses import Response
from fastapi.concurrency import run_in_threadpool
import httpx
import urllib.request
import urllib.parse
import io
from PIL import Image, ImageOps

import asyncpg
from .db import get_pool
from .follows import ensure_follows_schema, move_follows
from .settings_routes import resolve_pornstar_gender
from .taxonomy.fuzzy_queue import compute_fuzzy_replace_queue
from .visibility import countable_video_sql
from ._models import (
    BatchTaxonomyDeleteRequest,
    BatchTaxonomyDeleteResponse,
    BatchTaxonomyDisableRequest,
    BatchTaxonomyDisableResponse,
    BatchTaxonomyUndesirableRequest,
    BatchTaxonomyGenderUpdateRequest,
    BatchTaxonomyGenderUpdateResponse,
    BatchTaxonomyMergeRequest,
    BatchTaxonomyMergeResponse,
    BatchTaxonomyRenameRequest,
    BatchTaxonomyReplaceRequest,
    BatchTaxonomyReplaceResponse,
    BatchTaxonomySlugUpdateRequest,
    BatchTaxonomyUpdateResponse,
    FuzzyReplaceQueueResponse,
    Site,
    TaxonomyConflict,
    TaxonomyKind,
    TermRef,
    UpdatedTaxonomyTerm,
    WriteTaxonomyKind,
)

router = APIRouter(prefix="/taxonomies", tags=["promking:taxonomies"])

# --- "Hot" ranking tunables -------------------------------------------------
# sort=hot (alias: trending) ranks terms by the recency-weighted popularity of
# their videos, then applies a deterministic per-(term, time-bucket) jitter so a
# low-traffic, mostly-static catalog still rotates instead of parking the same
# handful of terms in the sidebar forever. It is intentionally NOT the default
# sort — admin lists and A→Z directories still want name ASC.
HOT_DECAY_SECONDS = 21 * 86400   # a video's weight decays ~1/e once it is 21 days old
HOT_ROTATE_SECONDS = 6 * 3600    # the jitter reshuffles membership every 6 hours
HOT_JITTER = 0.5                 # ±25% multiplicative wobble (0.75‥1.25) on the score
HOT_CACHE_TTL_SECONDS = 600.0    # 10-minute fresh TTL (with stale-while-revalidate)
HOT_TOP_POOL_LIMIT = 100         # shared pool size when offset=0 and limit<=100

_hot_terms_cache: dict[str, tuple[float, list[dict]]] = {}
_hot_terms_locks: dict[str, asyncio.Lock] = {}
_hot_terms_refreshing: set[str] = set()


def _format_term_refs(items: list[dict], request: Request) -> list[TermRef]:
    return [TermRef(**dict(item)) for item in items]


@dataclass(frozen=True)
class TaxonomyTableConfig:
    public_kind: str
    table: str
    join_table: str
    term_column: str
    has_gender: bool = False
    has_image: bool = False

_TABLES: dict[str, TaxonomyTableConfig] = {
    "pornstars": TaxonomyTableConfig("pornstars", "pornstars", "video_pornstars", "pornstar_id", True, True),
    "studios": TaxonomyTableConfig("studios", "studios", "video_studios", "studio_id", False, True),
    "categories": TaxonomyTableConfig("categories", "categories", "video_categories", "category_id"),
}


def get_table_config(kind: TaxonomyKind | WriteTaxonomyKind) -> TaxonomyTableConfig:
    table_config = _TABLES.get(kind)
    if not table_config:
        raise HTTPException(status_code=404, detail="unknown taxonomy")
    return table_config


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "term"


_AVATAR_HIT_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days
_AVATAR_MISS_TTL_SECONDS = 60 * 60 * 6       # 6 hours
_CATALOG_BASE = os.environ.get("PROMKING_CATALOG_URL", "http://100.71.101.21:8750").rstrip("/")
_CATALOG_PROJECT = "vaultwares-api"


def _avatar_cache_dir() -> FsPath:
    env_dir = (os.environ.get("PROMKING_AVATAR_CACHE_DIR") or "").strip()
    if env_dir:
        return FsPath(env_dir)
    return FsPath.home() / ".cache" / "promking-avatars"


def _to_webp_avatar(raw_bytes: bytes, size: int = 240) -> bytes:
    img = Image.open(io.BytesIO(raw_bytes))
    img = ImageOps.exif_transpose(img)
    img.thumbnail((size, size), Image.Resampling.LANCZOS)
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    out = io.BytesIO()
    img.save(out, format="WEBP", quality=85, method=4)
    return out.getvalue()


@router.get("/avatar/pornstar/{slug}")
async def get_pornstar_avatar(slug: str = Path(...)):
    """Serve a locally cached 240px WebP avatar for a pornstar without exposing external URLs."""
    if not re.match(r"^[a-z0-9-]{1,120}$", slug, re.I):
        raise HTTPException(status_code=400, detail="Invalid slug")

    cache_dir = _avatar_cache_dir()
    hit_path = cache_dir / f"{slug}.webp"
    miss_path = cache_dir / f"{slug}.miss"

    now = time.time()
    if miss_path.exists() and (now - miss_path.stat().st_mtime) < _AVATAR_MISS_TTL_SECONDS:
        raise HTTPException(status_code=404, detail="Avatar not found")
    if hit_path.exists() and (now - hit_path.stat().st_mtime) < _AVATAR_HIT_TTL_SECONDS:
        data = await asyncio.to_thread(hit_path.read_bytes)
        return Response(
            content=data,
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=604800, immutable"},
        )

    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT name, image_url FROM pornstars WHERE slug = $1 AND deleted_at IS NULL",
            slug,
        )
    if not row:
        raise HTTPException(status_code=404, detail="Pornstar not found")

    name = (row["name"] or "").strip()
    db_image_url = (row["image_url"] or "").strip()
    raw_bytes: bytes | None = None

    def _norm(val: str | None) -> str:
        return re.sub(r"[^a-z0-9]", "", (val or "").lower())

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        # 1. Prefer local catalog (vault-raggae) performer picture / permanent archive
        catalog_image: str | None = None
        local_picture: str | None = None
        if name:
            try:
                r = await client.get(
                    f"{_CATALOG_BASE}/v1/performers",
                    params={"q": name, "limit": 10},
                    headers={"X-VW-Project": _CATALOG_PROJECT},
                    timeout=8.0,
                )
                if r.status_code == 200:
                    items = r.json().get("items") or []
                    want = _norm(name)
                    exact = [i for i in items if _norm(i.get("name")) == want] or items
                    exact.sort(key=lambda i: (not i.get("local_picture"), not i.get("image"), -(i.get("scenes") or 0)))
                    if exact:
                        local_picture = exact[0].get("local_picture")
                        catalog_image = exact[0].get("image")
            except Exception:
                pass

        if local_picture:
            try:
                r = await client.get(
                    f"{_CATALOG_BASE}/v1/img",
                    params={"path": local_picture, "w": 240},
                    headers={"X-VW-Project": _CATALOG_PROJECT},
                )
                if r.status_code == 200 and r.content:
                    raw_bytes = r.content
            except Exception:
                pass

        remote_candidate = catalog_image or db_image_url
        if raw_bytes is None and remote_candidate and remote_candidate.startswith(("http://", "https://")):
            try:
                r = await client.get(
                    f"{_CATALOG_BASE}/v1/img",
                    params={"u": remote_candidate, "w": 240},
                    headers={"X-VW-Project": _CATALOG_PROJECT},
                )
                if r.status_code == 200 and r.content:
                    raw_bytes = r.content
            except Exception:
                pass

            if raw_bytes is None and db_image_url.startswith(("http://", "https://")):
                try:
                    r = await client.get(
                        db_image_url,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                    )
                    if r.status_code == 200 and r.content:
                        raw_bytes = r.content
                except Exception:
                    pass

    try:
        await asyncio.to_thread(cache_dir.mkdir, parents=True, exist_ok=True)
    except Exception:
        pass

    if not raw_bytes:
        try:
            await asyncio.to_thread(miss_path.write_bytes, b"")
        except Exception:
            pass
        raise HTTPException(status_code=404, detail="Avatar unavailable")

    try:
        webp_bytes = await run_in_threadpool(_to_webp_avatar, raw_bytes, 240)
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to process avatar image")

    try:
        await asyncio.to_thread(hit_path.write_bytes, webp_bytes)
    except Exception:
        pass

    return Response(
        content=webp_bytes,
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=604800, immutable"},
    )


@router.get("/{kind}", response_model=list[TermRef])
async def list_terms(
    request: Request,
    kind: TaxonomyKind = Path(...),
    site: Site | None = Query(None, description="Deprecated, ignored. Taxonomies are global."),
    limit: int = Query(100, ge=1, le=50000),
    offset: int = Query(0, ge=0),
    q: str | None = Query(None, description="Keyword filter on the name (ILIKE)."),
    gender: str | None = Query(
        None,
        description=(
            "Filter pornstars by gender (defaults to site setting 'female,null'). "
            "Accepts 'female', 'female,null', 'male', 'null', 'has', 'all', etc."
        ),
    ),
    sort: str = Query("default", description="Sort order: 'default', 'name_asc', 'name_desc', 'videos_asc', 'videos_desc', 'id_asc', 'id_desc', 'newest', 'hot' (alias 'trending')"),
    include_disabled: bool = Query(False, description="If true, includes disabled terms"),
    disabled: str | None = Query(None, description="Filter by disabled status: 'all', 'true'/'disabled', 'false'/'enabled'"),
    letter: str | None = Query(None, description="Filter by first letter (A-Z or 0-9)"),
) -> list[TermRef]:
    table_config = get_table_config(kind)
    table, join_table, term_column = (
        table_config.table,
        table_config.join_table,
        table_config.term_column,
    )
    effective_gender = gender
    if effective_gender is None and table_config.has_gender:
        effective_gender = await resolve_pornstar_gender(site)

    select_cols = f"{table}.id, {table}.name, {table}.slug, {table}.description, {table}.disabled, {table}.undesirable"
    group_cols = f"{table}.id, {table}.name, {table}.slug, {table}.description, {table}.disabled, {table}.undesirable"
    if table_config.has_gender:
        select_cols += f", {table}.gender"
        group_cols += f", {table}.gender"
    if table_config.has_image:
        select_cols += f", {table}.image_url"
        group_cols += f", {table}.image_url"

    extra_where: list[str] = []
    extra_params: list = []

    def add_param(value) -> str:
        extra_params.append(value)
        # placeholders are filled later relative to the base param count
        return f"__p{len(extra_params)}__"

    if q:
        extra_where.append(f"{table}.name ILIKE {add_param(f'%{q}%')}")

    if letter:
        let = letter.upper()
        if let == "0-9":
            extra_where.append(f"{table}.name ~ '^[0-9]'")
        elif len(let) == 1 and let.isalpha():
            extra_where.append(f"UPPER(LEFT({table}.name, 1)) = {add_param(let)}")

    if disabled is not None:
        d_str = str(disabled).strip().lower()
        if d_str in ("true", "1", "disabled"):
            extra_where.append(f"({table}.disabled = true OR {table}.undesirable = true)")
        elif d_str in ("false", "0", "enabled"):
            extra_where.append(f"({table}.disabled = false AND {table}.undesirable = false)")
        elif d_str in ("all", "none"):
            pass
    elif not include_disabled:
        extra_where.append(f"({table}.disabled = false AND {table}.undesirable = false)")

    if effective_gender and table_config.has_gender and effective_gender.lower() != "all":
        token = effective_gender.lower()
        if token == "null":
            extra_where.append(f"({table}.gender IS NULL OR {table}.gender::text = 'unknown')")
        elif token == "has":
            extra_where.append(f"({table}.gender IS NOT NULL AND {table}.gender::text <> 'unknown')")
        else:
            values = [v.strip() for v in token.split(",") if v.strip()]
            include_null = "null" in values
            concrete = [v for v in values if v != "null"]
            clauses: list[str] = []
            if concrete:
                clauses.append(f"{table}.gender::text = ANY({add_param(concrete)}::text[])")
            if include_null:
                clauses.append(f"({table}.gender IS NULL OR {table}.gender::text = 'unknown')")
            if clauses:
                extra_where.append("(" + " OR ".join(clauses) + ")")

    # Counts (and the sorts that use them) follow what the sites list, except in
    # admin views that include disabled terms.
    public_counts = not include_disabled and (
        disabled is None or str(disabled).strip().lower() in ("false", "0", "enabled")
    )

    # Determine sorting order
    if sort == "default":
        sort_order = f"{table}.name ASC"
    elif sort == "name_asc":
        sort_order = f"{table}.name ASC"
    elif sort == "name_desc":
        sort_order = f"{table}.name DESC"
    elif sort == "videos_desc":
        sort_order = f"COUNT(DISTINCT videos.id) DESC, {table}.name ASC"
    elif sort == "videos_asc":
        sort_order = f"COUNT(DISTINCT videos.id) ASC, {table}.name ASC"
    elif sort == "newest":
        sort_order = f"MAX(videos.created_at) DESC NULLS LAST, {table}.id DESC, {table}.name ASC"
    elif sort == "id_asc":
        sort_order = f"{table}.id ASC"
    elif sort == "id_desc":
        sort_order = f"{table}.id DESC"
    elif sort == "hot":
        bucket = int(time.time() // HOT_ROTATE_SECONDS)
        # Bind as str: the seed is used as `$N::text` inside md5(), so Postgres
        # infers the param type as text and asyncpg rejects a bare int (500).
        bucket_ph = add_param(str(bucket))
        jitter_lo = 1.0 - HOT_JITTER / 2.0
        sort_order = (
            "("
            "COALESCE(COUNT(DISTINCT videos.id) FILTER (WHERE videos.created_at >= NOW() - INTERVAL '14 days'), 0)::double precision * 1000.0"
            " + COUNT(DISTINCT videos.id)::double precision * 10.0"
            f" + LEAST(COALESCE(SUM((videos.views + 1) * exp(-GREATEST(EXTRACT(EPOCH FROM (now() - videos.created_at)), 0) / {HOT_DECAY_SECONDS}.0)), 0), 500000.0) / 1000.0"
            ") * ("
            f"{jitter_lo} + {HOT_JITTER} * ("
            f"('x' || substr(md5({table}.id::text || '-' || {bucket_ph}::text), 1, 8))::bit(32)::bigint::double precision"
            " / 4294967295.0)"
            f") DESC, {table}.name ASC"
        )
    elif sort == "trending":
        # User #10: deterministic Trending = most videos recently (14d), then most videos overall.
        sort_order = (
            "COALESCE(COUNT(DISTINCT videos.id) FILTER (WHERE videos.created_at >= NOW() - INTERVAL '14 days'), 0) DESC, "
            "COUNT(DISTINCT videos.id) DESC, "
            "COALESCE(SUM(videos.views), 0) DESC, "
            f"{table}.name ASC"
        )
    else:
        sort_order = f"{table}.name ASC"

    cache_key = None
    use_shared_top_pool = False
    is_cacheable_sort = sort in ("hot", "trending", "newest", "videos_desc")
    is_public_filter = not q and not include_disabled and disabled in (None, "false", "0", "enabled")
    if is_cacheable_sort and is_public_filter:
        bucket_now = int(time.time() // HOT_ROTATE_SECONDS) if sort == "hot" else 0
        if offset == 0 and limit <= HOT_TOP_POOL_LIMIT:
            use_shared_top_pool = True
            cache_key = f"{sort}:{kind}:top{HOT_TOP_POOL_LIMIT}:0:{effective_gender}:{include_disabled}:{disabled}:{letter}:{bucket_now}"
        else:
            cache_key = f"{sort}:{kind}:{limit}:{offset}:{effective_gender}:{include_disabled}:{disabled}:{letter}:{bucket_now}"
        cache_ttl = HOT_CACHE_TTL_SECONDS if sort == "hot" else 120.0

        async def _compute_hot_items() -> list[dict]:
            query_limit = HOT_TOP_POOL_LIMIT if use_shared_top_pool else limit
            query_offset = 0 if use_shared_top_pool else offset
            sql_hot = f"""
                SELECT {select_cols}, COUNT(DISTINCT videos.id)::int AS video_count
                FROM {table}
                LEFT JOIN {join_table} ON {join_table}.{term_column} = {table}.id
                LEFT JOIN videos ON videos.id = {join_table}.video_id AND {countable_video_sql('videos', public_counts, whole_catalog=True)}
                WHERE {table}.deleted_at IS NULL
                {''.join(f' AND {clause}' for clause in extra_where)}
                GROUP BY {group_cols}
                ORDER BY {sort_order}
                LIMIT $1 OFFSET $2
            """
            base_params_hot = [query_limit, query_offset]
            for index, _ in enumerate(extra_params, start=len(base_params_hot) + 1):
                sql_hot = sql_hot.replace(f"__p{index - len(base_params_hot)}__", f"${index}", 1)
            pool_hot = await get_pool()
            async with pool_hot.acquire() as conn_hot:
                rows_hot = await conn_hot.fetch(sql_hot, *base_params_hot, *extra_params)
            items = [dict(r) for r in rows_hot]
            _hot_terms_cache[cache_key] = (time.time(), items)
            return items

        cached = _hot_terms_cache.get(cache_key)
        if cached:
            cached_ts, cached_items = cached
            if time.time() - cached_ts >= cache_ttl and cache_key not in _hot_terms_refreshing:
                _hot_terms_refreshing.add(cache_key)

                async def _bg_refresh(key: str) -> None:
                    try:
                        await _compute_hot_items()
                    except Exception:
                        pass
                    finally:
                        _hot_terms_refreshing.discard(key)

                asyncio.create_task(_bg_refresh(cache_key))
            sliced = cached_items[:limit] if use_shared_top_pool else cached_items
            return _format_term_refs(sliced, request)

        lock = _hot_terms_locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            cached = _hot_terms_cache.get(cache_key)
            if cached:
                _, cached_items = cached
            else:
                cached_items = await _compute_hot_items()
            sliced = cached_items[:limit] if use_shared_top_pool else cached_items
            return _format_term_refs(sliced, request)

    pool = await get_pool()
    async with pool.acquire() as conn:
        if sort in ("hot", "trending", "newest", "videos_desc", "videos_asc"):
            sql = f"""
                SELECT {select_cols}, COUNT(DISTINCT videos.id)::int AS video_count
                FROM {table}
                LEFT JOIN {join_table} ON {join_table}.{term_column} = {table}.id
                LEFT JOIN videos ON videos.id = {join_table}.video_id AND {countable_video_sql('videos', public_counts, whole_catalog=not q)}
                WHERE {table}.deleted_at IS NULL
                {''.join(f' AND {clause}' for clause in extra_where)}
                GROUP BY {group_cols}
                ORDER BY {sort_order}
                LIMIT $1 OFFSET $2
            """
        else:
            sql = f"""
                WITH page AS (
                    SELECT {select_cols}
                    FROM {table}
                    WHERE {table}.deleted_at IS NULL
                    {''.join(f' AND {clause}' for clause in extra_where)}
                    ORDER BY {sort_order}
                    LIMIT $1 OFFSET $2
                )
                SELECT page.*,
                       COALESCE((
                           SELECT COUNT(DISTINCT j.video_id)
                           FROM {join_table} j
                           JOIN videos v ON v.id = j.video_id AND {countable_video_sql('v', public_counts)}
                           WHERE j.{term_column} = page.id
                       ), 0)::int AS video_count
                FROM page
            """
        base_params = [limit, offset]

        # Renumber extra placeholders sequentially after the base ones.
        for index, _ in enumerate(extra_params, start=len(base_params) + 1):
            sql = sql.replace(f"__p{index - len(base_params)}__", f"${index}", 1)

        rows = await conn.fetch(sql, *base_params, *extra_params)

    return _format_term_refs([dict(r) for r in rows], request)


@router.get("/{kind}/by-slug/{slug}", response_model=TermRef)
async def get_term_by_slug(
    request: Request,
    kind: TaxonomyKind = Path(...),
    slug: str = Path(...),
    include_disabled: bool = Query(True),
) -> TermRef:
    """
    Resolve exactly one term by slug. 404 when it doesn't exist or is deleted.
    """
    config = get_table_config(kind)
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT id, name, slug, description, disabled, undesirable"
            f"{', gender' if config.has_gender else ''}"
            f"{', image_url' if config.has_image else ''} "
            f"FROM {config.table} WHERE slug = $1 AND deleted_at IS NULL{' AND disabled = false AND undesirable = false' if not include_disabled else ''}",
            slug,
        )
        video_count = 0
        if row is not None:
            video_count = int(
                await conn.fetchval(
                    f"SELECT COUNT(DISTINCT j.video_id) FROM {config.join_table} j JOIN videos v ON v.id = j.video_id AND {countable_video_sql('v', not row['disabled'])} WHERE j.{config.term_column} = $1",
                    row["id"],
                )
                or 0
            )
            aliases = await _merged_alias_names(conn, config.table, row["id"], row["name"])
    if row is None:
        raise HTTPException(status_code=404, detail=f"No {kind[:-1]} with slug '{slug}'")

    image_url = row["image_url"] if config.has_image else None

    return TermRef(
        id=row["id"],
        name=row["name"],
        slug=row["slug"],
        description=row["description"],
        gender=row["gender"] if config.has_gender else None,
        image_url=image_url,
        disabled=bool(row["disabled"]),
        undesirable=bool(row["undesirable"]),
        video_count=video_count,
        aliases=aliases,
    )


async def _merged_alias_names(conn, table: str, term_id: int, primary_name: str) -> list[str]:
    """Names of the terms merged into ``term_id``, for an "also known as" line.

    A merge leaves the merged-away term as a tombstone whose ``merged_into_id`` points at the
    primary (batch/merge keeps those links flat). Names equal to the primary's, ignoring case,
    and repeats are dropped; the rest are sorted case-insensitively.
    """
    rows = await conn.fetch(
        f"SELECT name FROM {table} WHERE merged_into_id = $1 AND id <> $1",
        term_id,
    )
    seen = {primary_name.strip().casefold()}
    out: list[str] = []
    for r in rows:
        name = (r["name"] or "").strip()
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        out.append(name)
    return sorted(out, key=str.casefold)
@router.get("/{kind}/by-slug/{slug}/similar", response_model=list[TermRef])
async def get_similar_terms(
    kind: TaxonomyKind = Path(...),
    slug: str = Path(...),
    limit: int = Query(8, ge=1, le=24),
) -> list[TermRef]:
    """
    Performers (or studios) like this one, for the last section of a term page.

    Uses `entity_neighbors` (built by broaden.py) first; when a term has no
    neighbours yet, falls back to co-occurrence: performers who share the most
    videos with this one (co-stars), or studios that share the most performers.
    Only enabled, non-undesirable terms with at least one live video.
    """
    if kind not in ("pornstars", "studios"):
        raise HTTPException(status_code=404, detail="similar terms exist for pornstars and studios only")
    config = get_table_config(kind)
    t = config.table
    pool = await get_pool()
    async with pool.acquire() as conn:
        term_id = await conn.fetchval(
            f"SELECT id FROM {t} WHERE slug = $1 AND deleted_at IS NULL", slug
        )
        if term_id is None:
            raise HTTPException(status_code=404, detail=f"No {kind[:-1]} with slug '{slug}'")
        gender_col = "x.gender::text AS gender," if config.has_gender else "NULL::text AS gender,"
        live_count = (
            f"(SELECT COUNT(DISTINCT j.video_id) FROM {config.join_table} j "
            f"JOIN videos v ON v.id = j.video_id AND {countable_video_sql('v')} "
            f"WHERE j.{config.term_column} = x.id)"
        )
        rows = await conn.fetch(
            f"""
            SELECT x.id, x.name, x.slug, x.description, x.image_url, {gender_col}
                   x.disabled, x.undesirable, {live_count} AS video_count
              FROM entity_neighbors n
              JOIN {t} x ON x.id = n.neighbor_id
             WHERE n.kind = $1 AND n.entity_id = $2
               AND x.deleted_at IS NULL AND x.disabled = false AND x.undesirable = false
             ORDER BY n.rank
             LIMIT $3
            """,
            kind,
            term_id,
            limit * 2,
        )
        if not rows:
            if kind == "pornstars":
                shared = """
                    SELECT o.pornstar_id AS id, COUNT(*) AS shared
                      FROM video_pornstars me
                      JOIN video_pornstars o ON o.video_id = me.video_id AND o.pornstar_id <> me.pornstar_id
                     WHERE me.pornstar_id = $1
                     GROUP BY o.pornstar_id
                """
            else:
                shared = """
                    SELECT os.studio_id AS id, COUNT(DISTINCT vp2.pornstar_id) AS shared
                      FROM video_studios ms
                      JOIN video_pornstars vp ON vp.video_id = ms.video_id
                      JOIN video_pornstars vp2 ON vp2.pornstar_id = vp.pornstar_id
                      JOIN video_studios os ON os.video_id = vp2.video_id AND os.studio_id <> ms.studio_id
                     WHERE ms.studio_id = $1
                     GROUP BY os.studio_id
                """
            rows = await conn.fetch(
                f"""
                WITH s AS ({shared})
                SELECT x.id, x.name, x.slug, x.description, x.image_url, {gender_col}
                       x.disabled, x.undesirable, {live_count} AS video_count
                  FROM s JOIN {t} x ON x.id = s.id
                 WHERE x.deleted_at IS NULL AND x.disabled = false AND x.undesirable = false
                 ORDER BY s.shared DESC, x.name
                 LIMIT $2
                """,
                term_id,
                limit * 2,
            )
    items = [TermRef(**dict(r)) for r in rows if int(r["video_count"] or 0) > 0]
    return items[:limit]


@router.get("/{kind}/count")
async def count_terms(
    kind: TaxonomyKind = Path(...),
    site: Site | None = Query(None, description="Deprecated, ignored. Taxonomies are global."),
    q: str | None = Query(None),
    gender: str | None = Query(None),
    include_disabled: bool = Query(False),
    disabled: str | None = Query(None, description="Filter by disabled status: 'all', 'true'/'disabled', 'false'/'enabled'"),
    letter: str | None = Query(None, description="Filter by first letter (A-Z or 0-9)"),
) -> dict:
    """
    Count rows matching the same filters as list_terms. Cheap path the admin
    uses to render proper pagination + a 'matching X of Y' counter.

    `site` is accepted and ignored, exactly as list_terms does. It used to be
    honoured here while list_terms ignored it, so the count and the list it
    paginates disagreed: count(site=fxv) said 9,972 pornstars while the list
    returned all 17,057. The admin pager computed ceil(9972/50)=200 pages over
    342 pages of data and simply stopped near 10k — though a hand-typed offset
    still returned rows, because the rows were always there. A count that
    doesn't match its list is not a count.
    """
    table_config = get_table_config(kind)
    # Only `table` is needed now that the site join is gone.
    table = table_config.table
    effective_gender = gender
    if effective_gender is None and table_config.has_gender:
        effective_gender = await resolve_pornstar_gender(site)

    extra_where: list[str] = []
    extra_params: list = []

    def add_param(value) -> str:
        extra_params.append(value)
        return f"__p{len(extra_params)}__"

    if q:
        extra_where.append(f"{table}.name ILIKE {add_param(f'%{q}%')}")
    if letter:
        let = letter.upper()
        if let == "0-9":
            extra_where.append(f"{table}.name ~ '^[0-9]'")
        elif len(let) == 1 and let.isalpha():
            extra_where.append(f"UPPER(LEFT({table}.name, 1)) = {add_param(let)}")
    if disabled is not None:
        d_str = str(disabled).strip().lower()
        if d_str in ("true", "1", "disabled"):
            extra_where.append(f"({table}.disabled = true OR {table}.undesirable = true)")
        elif d_str in ("false", "0", "enabled"):
            extra_where.append(f"({table}.disabled = false AND {table}.undesirable = false)")
        elif d_str in ("all", "none"):
            pass
    elif not include_disabled:
        extra_where.append(f"({table}.disabled = false AND {table}.undesirable = false)")
    if effective_gender and table_config.has_gender and effective_gender.lower() != "all":
        token = effective_gender.lower()
        if token == "null":
            extra_where.append(f"({table}.gender IS NULL OR {table}.gender::text = 'unknown')")
        elif token == "has":
            extra_where.append(f"({table}.gender IS NOT NULL AND {table}.gender::text <> 'unknown')")
        else:
            values = [v.strip() for v in token.split(",") if v.strip()]
            include_null = "null" in values
            concrete = [v for v in values if v != "null"]
            clauses: list[str] = []
            if concrete:
                clauses.append(f"{table}.gender::text = ANY({add_param(concrete)}::text[])")
            if include_null:
                clauses.append(f"({table}.gender IS NULL OR {table}.gender::text = 'unknown')")
            if clauses:
                extra_where.append("(" + " OR ".join(clauses) + ")")

    pool = await get_pool()
    async with pool.acquire() as conn:
        # No site branch: list_terms has none either, and the pager needs the two
        # to agree. See the docstring.
        sql = f"""
            SELECT COUNT(*) AS total
            FROM {table}
            WHERE {table}.deleted_at IS NULL
            {''.join(f' AND {clause}' for clause in extra_where)}
        """
        base_params: list = []
        for index, _ in enumerate(extra_params, start=len(base_params) + 1):
            sql = sql.replace(f"__p{index - len(base_params)}__", f"${index}", 1)
        total = await conn.fetchval(sql, *base_params, *extra_params)
    return {"total": int(total or 0)}


@router.get("/{kind}/fuzzy-queue", response_model=FuzzyReplaceQueueResponse)
async def get_fuzzy_replace_queue(
    kind: TaxonomyKind = Path(...),
    tier: str = Query("all", description="Filter by tier: 'all', '2b', '3', '4a', '4b'"),
    gender_compatible_only: bool = Query(True),
    multi_video_targets_only: bool = Query(False),
    search: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> FuzzyReplaceQueueResponse:
    """List candidate 1-video replacement pairs across fuzzy tiers 2b, 3, 4a, and 4b."""
    if kind != "pornstars":
        raise HTTPException(status_code=400, detail="fuzzy-queue is only supported for pornstars")
    if tier not in ("all", "2b", "3", "4a", "4b"):
        raise HTTPException(status_code=422, detail="tier must be one of: all, 2b, 3, 4a, 4b")

    config = get_table_config(kind)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT p.id,
                   p.name,
                   p.slug,
                   p.gender::text AS gender,
                   p.image_url,
                   p.disabled,
                   p.undesirable,
                   COUNT(vp.video_id)::int AS video_count
            FROM {config.table} p
            LEFT JOIN {config.join_table} vp ON vp.{config.term_column} = p.id
            WHERE p.deleted_at IS NULL
            GROUP BY p.id
            ORDER BY video_count DESC, p.id ASC
            """
        )

    result = await run_in_threadpool(
        compute_fuzzy_replace_queue,
        [dict(r) for r in rows],
        tier=tier,
        gender_compatible_only=gender_compatible_only,
        multi_video_targets_only=multi_video_targets_only,
        search=search,
        limit=limit,
        offset=offset,
    )
    return FuzzyReplaceQueueResponse(**result)


@router.post("/{kind}", response_model=TermRef, status_code=201)
async def create_term(
    kind: WriteTaxonomyKind = Path(...),
    payload: dict = None,  # noqa: RUF013 — dict allows the tiny shape below without a new pydantic model
) -> TermRef:
    """
    Create-or-return a single term. Idempotent on (kind, slug) — repeated
    calls with the same name yield the existing row. Powers the "create on
    demand" affordance in the admin video-detail overlay: when the operator
    types a pornstar name that isn't in the DB yet, the panel offers to
    create it and attach in one shot instead of bouncing them to the batch
    UI.

    Payload shape: `{"name": "Juniper Ren", "gender": "female"?}` (gender
    only respected on pornstars). Fields beyond name/gender are ignored.
    """
    config = get_table_config(kind)
    payload = payload or {}
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 200:
        raise HTTPException(status_code=422, detail="name is required (≤200 chars)")
    slug = slugify(name)
    gender_col = ""
    gender_val = None
    if config.has_gender:
        raw = payload.get("gender")
        if raw in ("female", "male", "unknown", None):
            gender_val = raw
            gender_col = ", gender"

    pool = await get_pool()
    async with pool.acquire() as conn:
        # Idempotent upsert on slug. If someone typed a slightly different
        # capitalisation of an existing term, return the existing row rather
        # than duplicating.
        existing = await conn.fetchrow(
            f"SELECT id, name, slug, disabled, undesirable{', gender' if config.has_gender else ''} "
            f"FROM {config.table} WHERE slug = $1 AND deleted_at IS NULL",
            slug,
        )
        if existing:
            return TermRef(
                id=existing["id"],
                name=existing["name"],
                slug=existing["slug"],
                gender=existing["gender"] if config.has_gender else None,
                disabled=bool(existing["disabled"]),
                undesirable=bool(existing["undesirable"]),
            )
        if config.has_gender:
            row = await conn.fetchrow(
                f"INSERT INTO {config.table} (name, slug{gender_col}) "
                f"VALUES ($1, $2, $3) RETURNING id, name, slug, disabled, undesirable, gender",
                name, slug, gender_val,
            )
        else:
            row = await conn.fetchrow(
                f"INSERT INTO {config.table} (name, slug) VALUES ($1, $2) RETURNING id, name, slug, disabled, undesirable",
                name, slug,
            )
    return TermRef(
        id=row["id"],
        name=row["name"],
        slug=row["slug"],
        gender=row["gender"] if config.has_gender else None,
        disabled=bool(row["disabled"]),
        undesirable=bool(row.get("undesirable", False)),
    )


@router.post("/{kind}/batch/rename", response_model=BatchTaxonomyUpdateResponse)
async def batch_rename_terms(
    payload: BatchTaxonomyRenameRequest,
    kind: WriteTaxonomyKind = Path(...),
) -> BatchTaxonomyUpdateResponse:
    config = get_table_config(kind)
    count = 0
    conflicts: list[TaxonomyConflict] = []
    updated: list[UpdatedTaxonomyTerm] = []
    pool = await get_pool()
    async with pool.acquire() as conn:
        for item in payload.renames:
            next_slug = slugify(item.new_slug) if item.new_slug else slugify(item.new_name)
            # Release any soft-deleted tombstone holding the target slug (slug is the
            # only unique column). Only the slug is suffixed: a merge tombstone's
            # name is the alias the fetcher matches on to follow merged_into_id,
            # so renaming it would orphan the alias.
            deleted_rows = await conn.fetch(
                f"SELECT id FROM {config.table} WHERE slug = $1 AND id <> $2 AND deleted_at IS NOT NULL",
                next_slug,
                item.term_id,
            )
            for dr in deleted_rows:
                await conn.execute(
                    f"UPDATE {config.table} SET slug = LEFT(slug, 140) || '-del-' || id WHERE id = $1 AND deleted_at IS NOT NULL",
                    dr["id"],
                )
            existing = await conn.fetchrow(
                f"SELECT id FROM {config.table} WHERE (lower(name) = lower($1) OR slug = $2) AND id <> $3 AND deleted_at IS NULL",
                item.new_name,
                next_slug,
                item.term_id,
            )
            if existing:
                conflicts.append(TaxonomyConflict(term_id=item.term_id, reason="name or slug already exists"))
                continue
            try:
                row = await conn.fetchrow(
                    f"UPDATE {config.table} SET name = $1, slug = $2 WHERE id = $3 AND deleted_at IS NULL RETURNING id, name, slug",
                    item.new_name,
                    next_slug,
                    item.term_id,
                )
                if row:
                    count += 1
                    updated.append(UpdatedTaxonomyTerm(term_id=row["id"], name=row["name"], slug=row["slug"]))
                else:
                    conflicts.append(TaxonomyConflict(term_id=item.term_id, reason="term not found"))
            except asyncpg.UniqueViolationError:
                conflicts.append(TaxonomyConflict(term_id=item.term_id, reason="name or slug violates unique constraint"))
    if count > 0:
        _hot_terms_cache.clear()
    return BatchTaxonomyUpdateResponse(count=count, conflicts=conflicts, updated=updated)


@router.post("/{kind}/batch/slug-update", response_model=BatchTaxonomyUpdateResponse)
async def batch_update_slugs(
    payload: BatchTaxonomySlugUpdateRequest,
    kind: WriteTaxonomyKind = Path(...),
) -> BatchTaxonomyUpdateResponse:
    config = get_table_config(kind)
    count = 0
    errors: list[TaxonomyConflict] = []
    updated: list[UpdatedTaxonomyTerm] = []
    pool = await get_pool()
    async with pool.acquire() as conn:
        for item in payload.updates:
            next_slug = slugify(item.new_slug)
            # Free any archived row still holding this slug so an active rename/slug change succeeds.
            deleted_rows = await conn.fetch(
                f"SELECT id FROM {config.table} WHERE slug = $1 AND id <> $2 AND deleted_at IS NOT NULL",
                next_slug,
                item.term_id,
            )
            for dr in deleted_rows:
                await conn.execute(
                    f"UPDATE {config.table} SET slug = LEFT(slug, 140) || '-del-' || id WHERE id = $1 AND deleted_at IS NOT NULL",
                    dr["id"],
                )
            existing = await conn.fetchrow(
                f"SELECT id FROM {config.table} WHERE slug = $1 AND id <> $2 AND deleted_at IS NULL",
                next_slug,
                item.term_id,
            )
            if existing:
                errors.append(TaxonomyConflict(term_id=item.term_id, reason="slug already exists"))
                continue
            try:
                row = await conn.fetchrow(
                    f"UPDATE {config.table} SET slug = $1 WHERE id = $2 AND deleted_at IS NULL RETURNING id, name, slug",
                    next_slug,
                    item.term_id,
                )
                if row:
                    count += 1
                    updated.append(UpdatedTaxonomyTerm(term_id=row["id"], name=row["name"], slug=row["slug"]))
                else:
                    errors.append(TaxonomyConflict(term_id=item.term_id, reason="term not found"))
            except asyncpg.UniqueViolationError:
                errors.append(TaxonomyConflict(term_id=item.term_id, reason="slug violates unique constraint"))
    if count > 0:
        _hot_terms_cache.clear()
    return BatchTaxonomyUpdateResponse(count=count, errors=errors, updated=updated)


@router.post("/{kind}/batch/merge", response_model=BatchTaxonomyMergeResponse)
async def batch_merge_terms(
    payload: BatchTaxonomyMergeRequest,
    kind: WriteTaxonomyKind = Path(...),
) -> BatchTaxonomyMergeResponse:
    config = get_table_config(kind)
    merge_from = [term_id for term_id in payload.merge_from if term_id != payload.primary_id]
    if not merge_from:
        return BatchTaxonomyMergeResponse(merged_count=0, video_recount=0)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_follows_schema(conn)
    async with pool.acquire() as conn, conn.transaction():
        primary = await conn.fetchrow(
            f"SELECT id, undesirable FROM {config.table} WHERE id = $1 AND deleted_at IS NULL",
            payload.primary_id,
        )
        if not primary:
            raise HTTPException(status_code=404, detail="primary term not found")
        if primary.get("undesirable"):
            raise HTTPException(status_code=400, detail="Cannot merge into an undesirable term.")
        video_recount = await conn.fetchval(
            f"SELECT COUNT(DISTINCT video_id) FROM {config.join_table} WHERE {config.term_column} = ANY($1::int[])",
            merge_from,
        )
        await conn.execute(
            f"""
            INSERT INTO {config.join_table} (video_id, {config.term_column})
            SELECT video_id, $1
            FROM {config.join_table}
            WHERE {config.term_column} = ANY($2::int[])
            ON CONFLICT DO NOTHING
            """,
            payload.primary_id,
            merge_from,
        )
        await conn.execute(
            f"DELETE FROM {config.join_table} WHERE {config.term_column} = ANY($1::int[])",
            merge_from,
        )
        deleted_rows = await conn.fetch(
            f"""
            UPDATE {config.table}
               SET deleted_at = now(),
                   merged_into_id = $2
             WHERE id = ANY($1::int[])
               AND deleted_at IS NULL
             RETURNING id
            """,
            merge_from,
            payload.primary_id,
        )
        # Aliases already merged into any of the merged-away terms must follow
        # to the new primary; otherwise they point at a tombstone and the fetcher
        # (which resolves one hop) attaches new videos to a deleted term.
        await conn.execute(
            f"UPDATE {config.table} SET merged_into_id = $2 WHERE merged_into_id = ANY($1::int[])",
            merge_from,
            payload.primary_id,
        )
        await move_follows(conn, kind, merge_from, [payload.primary_id])
    _hot_terms_cache.clear()
    return BatchTaxonomyMergeResponse(
        merged_count=len(deleted_rows),
        video_recount=int(video_recount or 0),
    )


@router.post("/{kind}/batch/replace", response_model=BatchTaxonomyReplaceResponse)
async def batch_replace_terms(
    payload: BatchTaxonomyReplaceRequest,
    kind: WriteTaxonomyKind = Path(...),
) -> BatchTaxonomyReplaceResponse:
    """
    Replace source terms with one or more target terms and hard-delete the source rows.
    Unlike merge, this leaves no deleted_at/merged_into_id tombstone so future scrapes
    can recreate a term if a replacement turns out to be a false positive.
    """
    config = get_table_config(kind)
    replaced_count = 0
    video_recount = 0
    errors: list[TaxonomyConflict] = []

    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_follows_schema(conn)
        async with conn.transaction():
            for pair in payload.pairs:
                raw_targets = list(pair.target_ids) if pair.target_ids else (
                    [pair.target_id] if pair.target_id is not None else []
                )
                targets: list[int] = []
                for tid in raw_targets:
                    if tid != pair.source_id and tid not in targets:
                        targets.append(tid)

                if not targets:
                    errors.append(TaxonomyConflict(term_id=pair.source_id, reason="no valid target_id supplied"))
                    continue

                source_row = await conn.fetchrow(
                    f"SELECT id FROM {config.table} WHERE id = $1 AND deleted_at IS NULL",
                    pair.source_id,
                )
                if not source_row:
                    errors.append(TaxonomyConflict(term_id=pair.source_id, reason="source term not found"))
                    continue

                target_rows = await conn.fetch(
                    f"SELECT id, undesirable FROM {config.table} WHERE id = ANY($1::int[]) AND deleted_at IS NULL",
                    targets,
                )
                found_targets = {int(r["id"]): bool(r.get("undesirable")) for r in target_rows}
                missing = [tid for tid in targets if tid not in found_targets]
                if missing:
                    errors.append(TaxonomyConflict(term_id=pair.source_id, reason=f"target term(s) not found: {missing}"))
                    continue
                if any(found_targets[tid] for tid in targets):
                    errors.append(TaxonomyConflict(term_id=pair.source_id, reason="Cannot replace into an undesirable term."))
                    continue

                pair_videos = await conn.fetchval(
                    f"SELECT COUNT(DISTINCT video_id) FROM {config.join_table} WHERE {config.term_column} = $1",
                    pair.source_id,
                )
                video_recount += int(pair_videos or 0)

                await conn.execute(
                    f"""
                    INSERT INTO {config.join_table} (video_id, {config.term_column})
                    SELECT vp.video_id, t_id
                    FROM {config.join_table} vp
                    CROSS JOIN unnest($2::int[]) AS t_id
                    WHERE vp.{config.term_column} = $1
                    ON CONFLICT DO NOTHING
                    """,
                    pair.source_id,
                    targets,
                )
                await conn.execute(
                    f"DELETE FROM {config.join_table} WHERE {config.term_column} = $1",
                    pair.source_id,
                )
                await conn.execute(
                    f"UPDATE {config.table} SET merged_into_id = $2 WHERE merged_into_id = $1",
                    pair.source_id,
                    targets[0],
                )
                await move_follows(conn, kind, [pair.source_id], targets)
                await conn.execute(
                    f"DELETE FROM {config.table} WHERE id = $1",
                    pair.source_id,
                )
                replaced_count += 1

    if replaced_count > 0:
        _hot_terms_cache.clear()
    return BatchTaxonomyReplaceResponse(
        replaced_count=replaced_count,
        video_recount=video_recount,
        errors=errors,
    )


@router.post("/{kind}/batch/delete", response_model=BatchTaxonomyDeleteResponse)
async def batch_delete_terms(
    payload: BatchTaxonomyDeleteRequest,
    kind: WriteTaxonomyKind = Path(...),
) -> BatchTaxonomyDeleteResponse:
    config = get_table_config(kind)
    pool = await get_pool()
    async with pool.acquire() as conn:
        videos_orphaned = await conn.fetchval(
            f"SELECT COUNT(DISTINCT video_id) FROM {config.join_table} WHERE {config.term_column} = ANY($1::int[])",
            payload.term_ids,
        )
        rows = await conn.fetch(
            f"UPDATE {config.table} SET deleted_at = now() WHERE id = ANY($1::int[]) AND deleted_at IS NULL RETURNING id",
            payload.term_ids,
        )
    _hot_terms_cache.clear()
    return BatchTaxonomyDeleteResponse(deleted_count=len(rows), videos_orphaned=int(videos_orphaned or 0))


@router.post("/{kind}/batch/disable", response_model=BatchTaxonomyDisableResponse)
async def batch_disable_terms(
    payload: BatchTaxonomyDisableRequest,
    kind: WriteTaxonomyKind = Path(...),
) -> BatchTaxonomyDisableResponse:
    config = get_table_config(kind)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"UPDATE {config.table} SET disabled = true WHERE id = ANY($1::int[]) AND deleted_at IS NULL AND disabled = false RETURNING id",
            payload.term_ids,
        )
    _hot_terms_cache.clear()
    return BatchTaxonomyDisableResponse(count=len(rows))


@router.post("/{kind}/batch/enable", response_model=BatchTaxonomyDisableResponse)
async def batch_enable_terms(
    payload: BatchTaxonomyDisableRequest,
    kind: WriteTaxonomyKind = Path(...),
) -> BatchTaxonomyDisableResponse:
    config = get_table_config(kind)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"UPDATE {config.table} SET disabled = false WHERE id = ANY($1::int[]) AND deleted_at IS NULL AND disabled = true RETURNING id",
            payload.term_ids,
        )
    _hot_terms_cache.clear()
    return BatchTaxonomyDisableResponse(count=len(rows))


@router.post("/{kind}/batch/undesirable", response_model=BatchTaxonomyDisableResponse)
async def batch_undesirable_terms(
    payload: BatchTaxonomyUndesirableRequest,
    kind: WriteTaxonomyKind = Path(...),
) -> BatchTaxonomyDisableResponse:
    config = get_table_config(kind)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                f"UPDATE {config.table} SET undesirable = $1 WHERE id = ANY($2::int[]) AND deleted_at IS NULL RETURNING id",
                payload.undesirable,
                payload.term_ids,
            )
            if payload.undesirable:
                await conn.execute(
                    f"DELETE FROM {config.join_table} WHERE {config.term_column} = ANY($1::int[])",
                    payload.term_ids,
                )
    _hot_terms_cache.clear()
    return BatchTaxonomyDisableResponse(count=len(rows))


@router.post("/pornstars/batch/gender-update", response_model=BatchTaxonomyGenderUpdateResponse)
async def batch_update_pornstar_gender(
    payload: BatchTaxonomyGenderUpdateRequest,
) -> BatchTaxonomyGenderUpdateResponse:
    config = get_table_config("pornstars")
    count = 0
    errors: list[TaxonomyConflict] = []
    pool = await get_pool()
    async with pool.acquire() as conn:
        for item in payload.updates:
            row = await conn.fetchrow(
                f"UPDATE {config.table} SET gender = $1 WHERE id = $2 AND deleted_at IS NULL RETURNING id",
                item.gender,
                item.pornstar_id,
            )
            if row:
                count += 1
            else:
                errors.append(TaxonomyConflict(term_id=item.pornstar_id, reason="pornstar not found"))
    if count > 0:
        _hot_terms_cache.clear()
    return BatchTaxonomyGenderUpdateResponse(count=count, errors=errors)


@router.get("/image/resize", include_in_schema=True)
async def resize_image(
    request: Request,
    url: str = Query(..., description="The absolute URL of the image to resize"),
    w: int = Query(150, ge=1, le=2000),
    h: int = Query(150, ge=1, le=2000),
):
    user_agent = request.headers.get("user-agent", "").lower()
    is_mobile = "mobile" in user_agent or "android" in user_agent or "iphone" in user_agent
    
    target_w = w
    target_h = h
    if is_mobile:
        target_w = min(w, 120)
        target_h = min(h, 120)

    def _fetch():
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        )
        with urllib.request.urlopen(req, timeout=10.0) as r:
            return r.read()

    try:
        img_data = await run_in_threadpool(_fetch)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to fetch image: {str(e)}")

    def _process_image() -> tuple[bytes, str]:
        img = Image.open(io.BytesIO(img_data))
        # Keep transparency / RGBA if needed, or convert to RGB
        if img.mode in ("RGBA", "LA", "P"):
            img.thumbnail((target_w, target_h), Image.Resampling.LANCZOS)
            output_format = "PNG"
            media_type = "image/png"
        else:
            img.thumbnail((target_w, target_h), Image.Resampling.LANCZOS)
            output_format = "JPEG"
            media_type = "image/jpeg"

        out_buf = io.BytesIO()
        img.save(out_buf, format=output_format, quality=85)
        return out_buf.getvalue(), media_type

    try:
        out_bytes, media_type = await run_in_threadpool(_process_image)
        return Response(content=out_bytes, media_type=media_type, headers={
            "Cache-Control": "public, max-age=604800, immutable"
        })
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error processing image: {str(e)}")
