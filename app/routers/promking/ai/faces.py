"""Tailnet-only ColONEL-KFC facial recognition proxy & performer resolver."""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Optional
from urllib.parse import quote, urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

from .._models import Site
from ..db import get_pool
from ..settings_routes import resolve_pornstar_gender
from ..videos import build_gender_clause
from . import raggae_client
from .tailnet import require_tailnet

router = APIRouter(prefix="/faces", tags=["promking:ai:faces"])

MAX_IMAGE_BYTES = 15 * 1024 * 1024
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/webp"}


def _norm_key(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _is_safe_public_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return False
    try:
        addr = ipaddress.ip_address(host)
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
            return False
    except ValueError:
        pass
    return True


async def _extract_image_bytes(request: Request) -> tuple[bytes, str, Optional[Site], Optional[int], int]:
    """Return (image_bytes, content_type, site, video_id, k)."""
    ct = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    qp = request.query_params
    site_raw = qp.get("site")
    site: Optional[Site] = site_raw if site_raw in ("pkt", "fxv", "oneporn", "sexyprn") else None
    vid_raw = qp.get("video_id")
    video_id = int(vid_raw) if vid_raw and vid_raw.isdigit() else None
    k_raw = qp.get("k")
    k = max(1, min(int(k_raw), 10)) if k_raw and k_raw.isdigit() else 5

    if ct in ALLOWED_IMAGE_TYPES:
        body = await request.body()
        if not body:
            raise HTTPException(status_code=400, detail="Empty image body")
        if len(body) > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="Image exceeds 15 MB limit")
        return body, ct, site, video_id, k

    if ct.startswith("multipart/form-data"):
        form = await request.form()
        upload = form.get("file") or form.get("image")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="Missing 'file' field in multipart upload")
        data = await upload.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="Image exceeds 15 MB limit")
        up_ct = (getattr(upload, "content_type", None) or "image/jpeg").lower()
        if up_ct not in ALLOWED_IMAGE_TYPES:
            up_ct = "image/jpeg"
        f_site = form.get("site")
        if isinstance(f_site, str) and f_site in ("pkt", "fxv", "oneporn", "sexyprn"):
            site = f_site  # type: ignore[assignment]
        f_vid = form.get("video_id")
        if isinstance(f_vid, str) and f_vid.isdigit():
            video_id = int(f_vid)
        return data, up_ct, site, video_id, k

    if ct == "application/json":
        payload = await request.json()
        if not isinstance(payload, dict) or not payload.get("image_url"):
            raise HTTPException(status_code=400, detail="Expected image_url in JSON payload")
        image_url = str(payload["image_url"]).strip()
        if not _is_safe_public_url(image_url):
            raise HTTPException(status_code=400, detail="Unsupported image_url")
        p_site = payload.get("site")
        if p_site in ("pkt", "fxv", "oneporn", "sexyprn"):
            site = p_site
        if payload.get("video_id") is not None:
            video_id = int(payload["video_id"])
        if payload.get("k") is not None:
            k = max(1, min(int(payload["k"]), 10))
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                resp = await client.get(image_url)
                if resp.status_code >= 400:
                    raise HTTPException(status_code=400, detail=f"Failed to fetch image URL ({resp.status_code})")
                if len(resp.content) > MAX_IMAGE_BYTES:
                    raise HTTPException(status_code=413, detail="Remote image exceeds 15 MB limit")
                r_ct = (resp.headers.get("content-type") or "image/jpeg").split(";")[0].strip().lower()
                if r_ct not in ALLOWED_IMAGE_TYPES:
                    r_ct = "image/jpeg"
                return resp.content, r_ct, site, video_id, k
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not download image_url: {exc}") from exc

    raise HTTPException(status_code=400, detail="Send image bytes, multipart form, or JSON {image_url}")


async def _resolve_pornstars(
    candidates: list[str],
    site: Optional[Site],
) -> dict[str, dict[str, Any]]:
    """Map identity/name strings -> promking pornstars rows + top videos."""
    norm_wanted = {_norm_key(c): c for c in candidates if _norm_key(c)}
    if not norm_wanted:
        return {}

    effective_gender = await resolve_pornstar_gender(site)
    params: list[Any] = [list(norm_wanted.keys())]
    gender_frag, gender_params = build_gender_clause(effective_gender, "p.gender", 2)
    params.extend(gender_params)
    gender_sql = f" AND {gender_frag}" if gender_frag else ""

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT p.id, p.name, p.slug, p.image_url,
                   regexp_replace(lower(p.name), '[^a-z0-9]', '', 'g') AS norm_name,
                   (
                     SELECT COUNT(*)::int
                     FROM video_pornstars vp
                     JOIN videos v ON v.id = vp.video_id
                     WHERE vp.pornstar_id = p.id AND v.disabled_at IS NULL
                   ) AS video_count
              FROM pornstars p
             WHERE p.deleted_at IS NULL
               AND p.disabled = false
               AND regexp_replace(lower(p.name), '[^a-z0-9]', '', 'g') = ANY($1::text[])
               {gender_sql}
             ORDER BY video_count DESC, p.id ASC
            """,
            *params,
        )

        by_norm: dict[str, dict[str, Any]] = {}
        matched_ids: list[int] = []
        for r in rows:
            nk = str(r["norm_name"])
            if nk not in by_norm:
                p_dict = {
                    "id": int(r["id"]),
                    "name": r["name"],
                    "slug": r["slug"],
                    "image_url": r["image_url"],
                    "video_count": int(r["video_count"] or 0),
                    "top_videos": [],
                }
                by_norm[nk] = p_dict
                matched_ids.append(int(r["id"]))

        if matched_ids:
            vid_rows = await conn.fetch(
                """
                SELECT vp.pornstar_id, v.id, v.slug, v.title, v.thumbnail_url,
                       v.duration_seconds, v.views
                  FROM video_pornstars vp
                  JOIN videos v ON v.id = vp.video_id
                 WHERE vp.pornstar_id = ANY($1::int[])
                   AND v.disabled_at IS NULL
                 ORDER BY v.views DESC NULLS LAST, v.created_at DESC
                """,
                matched_ids,
            )
            by_pid: dict[int, list[dict[str, Any]]] = {}
            for vr in vid_rows:
                pid = int(vr["pornstar_id"])
                lst = by_pid.setdefault(pid, [])
                if len(lst) < 4:
                    lst.append({
                        "id": int(vr["id"]),
                        "slug": vr["slug"],
                        "title": vr["title"],
                        "thumbnail_url": vr["thumbnail_url"],
                        "duration_seconds": vr["duration_seconds"],
                        "views": int(vr["views"] or 0),
                    })
            for p_dict in by_norm.values():
                p_dict["top_videos"] = by_pid.get(p_dict["id"], [])

    return by_norm


@router.post("/who")
async def faces_who(
    request: Request,
    _ip: str = Depends(require_tailnet),
):
    img_bytes, content_type, site, video_id, k = await _extract_image_bytes(request)

    cast_names: list[str] = []
    credited_ids: set[int] = set()
    if video_id is not None:
        pool = await get_pool()
        async with pool.acquire() as conn:
            c_rows = await conn.fetch(
                """
                SELECT p.id, p.name
                  FROM video_pornstars vp
                  JOIN pornstars p ON p.id = vp.pornstar_id
                 WHERE vp.video_id = $1 AND p.deleted_at IS NULL AND p.disabled = false
                """,
                video_id,
            )
            cast_names = [str(r["name"]) for r in c_rows if r["name"]]
            credited_ids = {int(r["id"]) for r in c_rows}

    gallery_key = "gallery"
    params: dict[str, Any] = {"gallery": gallery_key, "k": k}
    if cast_names:
        params["cast"] = ",".join(cast_names)

    try:
        status_code, data = await raggae_client.post_bytes(
            "/v1/faces/who",
            img_bytes,
            content_type,
            params=params,
            timeout=30.0,
        )
    except raggae_client.RaggaeOfflineError:
        return {"online": False, "error": "workstation_offline", "faces": []}

    if status_code != 200 or not isinstance(data, dict):
        detail = (data or {}).get("detail") if isinstance(data, dict) else None
        return {
            "online": False,
            "error": detail or f"raggae_http_{status_code}",
            "faces": [],
        }

    # Collect all candidate identities/names across all detected faces
    candidate_names: list[str] = []
    for f in data.get("faces") or []:
        for h in (f.get("gallery") or []) + ([f["best"]] if f.get("best") else []):
            if h.get("name"):
                candidate_names.append(str(h["name"]))
            if h.get("identity"):
                candidate_names.append(str(h["identity"]))

    resolved = await _resolve_pornstars(candidate_names, site)

    def _enrich_hit(hit: dict[str, Any] | None) -> dict[str, Any] | None:
        if not hit:
            return None
        p_info = resolved.get(_norm_key(hit.get("name"))) or resolved.get(_norm_key(hit.get("identity")))
        p_id = p_info["id"] if p_info else None
        identity = hit.get("identity")
        return {
            "identity": identity,
            # The gallery's own face crop, for matches with no pornstar picture (A-24).
            "identity_thumb_url": (
                f"/api/promking/ai/faces/identity-thumb?gallery={quote(str(gallery_key), safe='')}&identity={quote(str(identity), safe='')}"
                if identity
                else None
            ),
            "name": (p_info["name"] if p_info else hit.get("name")) or identity,
            "score": hit.get("score"),
            "threshold": hit.get("threshold"),
            "match": bool(hit.get("match")),
            "likely": bool(hit.get("likely")),
            "in_cast": bool(hit.get("in_cast")) or (p_id in credited_ids if p_id else False),
            "pornstar": (
                {
                    "id": p_info["id"],
                    "name": p_info["name"],
                    "slug": p_info["slug"],
                    "image_url": p_info["image_url"],
                    "video_count": p_info["video_count"],
                }
                if p_info
                else None
            ),
            "top_videos": p_info["top_videos"] if p_info else [],
        }

    enriched_faces = []
    for f in data.get("faces") or []:
        enriched_faces.append({
            "bbox": f.get("bbox") or [],
            "prob": f.get("prob"),
            "best": _enrich_hit(f.get("best")),
            "matches": [m for m in (_enrich_hit(h) for h in (f.get("gallery") or [])) if m is not None],
        })

    return {
        "online": True,
        "width": data.get("width"),
        "height": data.get("height"),
        "ms": data.get("ms"),
        "faces": enriched_faces,
    }


class LinkCastRequest(BaseModel):
    video_id: int
    pornstar_id: int


@router.get("/identity-thumb")
async def faces_identity_thumb(
    identity: str = Query(..., min_length=1, max_length=200),
    gallery: str = Query("gallery", pattern="^(gallery|celebrities)$"),
    _ip: str = Depends(require_tailnet),
):
    """Proxy for vault-raggae's identity face crop (tailnet-only, like the rest of /ai)."""
    try:
        status_code, body, ctype = await raggae_client.get_raw(
            "/v1/faces/identity-thumb", params={"gallery": gallery, "identity": identity}
        )
    except raggae_client.RaggaeOfflineError:
        raise HTTPException(status_code=503, detail="face gallery offline")
    if status_code != 200 or not ctype.startswith("image/"):
        raise HTTPException(status_code=404 if status_code in (400, 404) else 502, detail="no thumbnail")
    return Response(content=body, media_type=ctype, headers={"Cache-Control": "public, max-age=86400"})


@router.post("/link-cast")
async def link_cast(
    payload: LinkCastRequest,
    _ip: str = Depends(require_tailnet),
):
    pool = await get_pool()
    async with pool.acquire() as conn:
        v_ok = await conn.fetchval("SELECT id FROM videos WHERE id = $1", payload.video_id)
        p_ok = await conn.fetchval("SELECT id FROM pornstars WHERE id = $1 AND deleted_at IS NULL", payload.pornstar_id)
        if not v_ok or not p_ok:
            raise HTTPException(status_code=404, detail="Video or pornstar not found")
        await conn.execute(
            "INSERT INTO video_pornstars (video_id, pornstar_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            payload.video_id,
            payload.pornstar_id,
        )
    return {"ok": True, "video_id": payload.video_id, "pornstar_id": payload.pornstar_id}
