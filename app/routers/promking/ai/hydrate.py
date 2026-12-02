"""Shared Postgres hydration for Prom-King AI video result lists."""

from __future__ import annotations

import json
from typing import Any

from ..db import get_pool
from ..settings_routes import resolve_pornstar_gender
from ..videos import build_gender_clause


def _parse_json_field(val: Any, default: Any) -> Any:
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return default
    return val if val is not None else default


async def hydrate_videos_by_ids(
    video_ids: list[int],
    *,
    site: str | None = None,
    onlyfans: str = "false",
    extra_where: list[str] | None = None,
    extra_params: list[Any] | None = None,
) -> dict[int, dict[str, Any]]:
    """Hydrate active, non-disabled, gender-compliant VideoListItem dicts keyed by video.id."""
    if not video_ids:
        return {}

    unique_ids = list(dict.fromkeys(int(v) for v in video_ids))
    effective_gender = await resolve_pornstar_gender(site)
    params: list[Any] = [unique_ids]
    where = [
        "videos.id = ANY($1::int[])",
        "videos.disabled_at IS NULL",
        "videos.id NOT IN (SELECT vp.video_id FROM video_pornstars vp JOIN pornstars p ON p.id = vp.pornstar_id WHERE p.disabled = true)",
        "videos.id NOT IN (SELECT vs.video_id FROM video_studios vs JOIN studios s ON s.id = vs.studio_id WHERE s.disabled = true)",
        "videos.id NOT IN (SELECT vc.video_id FROM video_categories vc JOIN categories c ON c.id = vc.category_id WHERE c.disabled = true)",
    ]
    if onlyfans == "false":
        where.append("videos.is_onlyfans = false")
    elif onlyfans == "true":
        where.append("videos.is_onlyfans = true")

    if extra_where:
        for frag in extra_where:
            where.append(frag)
    if extra_params:
        params.extend(extra_params)

    gender_frag, gender_params = build_gender_clause(effective_gender, "a.gender", len(params) + 1)
    params.extend(gender_params)
    pornstar_gender_clause = f" AND {gender_frag}" if gender_frag else ""

    sql = f"""
        SELECT videos.id, videos.source, videos.title, videos.slug,
               videos.thumbnail_url, videos.preview_url, videos.duration_seconds,
               videos.views, COALESCE(videos.upstream_likes, 0)::int AS likes,
               COALESCE(videos.upstream_dislikes, 0)::int AS dislikes,
               videos.uploaded_at, videos.created_at, videos.disabled_at, videos.qualities,
               videos.is_onlyfans,
               false AS is_disabled,
               onlyfans_media.thumbnail_url AS of_thumb,
               onlyfans_media.preview_video_url AS of_preview,
               onlyfans_media.sprite_url AS of_sprite,
               onlyfans_media.sprite_vtt_url AS of_sprite_vtt,
               onlyfans_media.tile_width AS of_tile_width,
               onlyfans_media.tile_height AS of_tile_height,
               onlyfans_media.tile_count AS of_tile_count,
               onlyfans_media.tiles_per_row AS of_tiles_per_row,
               onlyfans_media.interval_seconds AS of_interval_seconds,
               (
                 SELECT coalesce(jsonb_agg(jsonb_build_object('id', a.id, 'name', a.name, 'slug', a.slug, 'disabled', a.disabled)), '[]'::jsonb)
                 FROM video_pornstars va
                 JOIN pornstars a ON a.id = va.pornstar_id
                 WHERE va.video_id = videos.id AND a.deleted_at IS NULL AND a.disabled = false{pornstar_gender_clause}
               ) AS pornstars_json,
               (
                 SELECT coalesce(jsonb_agg(jsonb_build_object('id', s.id, 'name', s.name, 'slug', s.slug, 'disabled', s.disabled)), '[]'::jsonb)
                 FROM video_studios vs
                 JOIN studios s ON s.id = vs.studio_id
                 WHERE vs.video_id = videos.id AND s.deleted_at IS NULL AND s.disabled = false
               ) AS studios_json
        FROM videos
        LEFT JOIN onlyfans_media ON onlyfans_media.video_id = videos.id
        WHERE {' AND '.join(where)}
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql, *params)

    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        d = dict(r)
        d["qualities"] = _parse_json_field(d.get("qualities"), None)
        d["pornstars"] = _parse_json_field(d.pop("pornstars_json", None), [])
        d["studios"] = _parse_json_field(d.pop("studios_json", None), [])
        of_thumb = d.pop("of_thumb", None)
        of_preview = d.pop("of_preview", None)
        of_sprite = d.pop("of_sprite", None)
        of_sprite_vtt = d.pop("of_sprite_vtt", None)
        of_tw = d.pop("of_tile_width", None)
        of_th = d.pop("of_tile_height", None)
        of_tc = d.pop("of_tile_count", None)
        of_tpr = d.pop("of_tiles_per_row", None)
        of_int = d.pop("of_interval_seconds", None)
        if d.get("is_onlyfans"):
            d["onlyfans_media"] = {
                "thumbnail_url": of_thumb,
                "preview_video_url": of_preview,
                "sprite_url": of_sprite,
                "sprite_vtt_url": of_sprite_vtt,
                "tile_width": of_tw,
                "tile_height": of_th,
                "tile_count": of_tc,
                "tiles_per_row": of_tpr,
                "interval_seconds": of_int,
            }
        out[int(d["id"])] = d
    return out
