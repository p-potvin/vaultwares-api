import httpx
import asyncio
import json
import os
import re
import logging
from fastapi import APIRouter, BackgroundTasks, Query, HTTPException
from pydantic import BaseModel
from typing import Literal
from .db import get_pool
from .taxonomies import slugify

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tpdb", tags=["promking:tpdb"])

TPDB_BATCH_BACKFILL_LIMIT = 25

# Scene, performer and studio lookups go to our own scene catalog (vault-raggae's gateway on the workstation, over the
# tailnet), which holds both outside catalogs' scenes, performers and studios with their images (operator, Fri 27 Nov
# 2026: "if vaultwares-api is still querying TPDB/Stash it needs to be pointed at our local catalog"). No outside
# request is made. When the workstation does not answer, the lookup fails like a failed request did (nothing is
# marked missing, so the next call tries again).
CATALOG_BASE = os.environ.get("PROMKING_CATALOG_URL", "http://100.71.101.21:8750").rstrip("/")
CATALOG_PROJECT = "vaultwares-api"
_CATALOG_ROUTES = {"scenes": "/v1/scenes", "performers": "/v1/performers", "sites": "/v1/studios"}
PEOPLE_POOL = 20          # names asked for to pick the best match from (same name, then image, then most scenes)
_DOMAIN = re.compile(r"\.(com|net|xxx|org|tv|nl|fr|de|es|it|co\.uk|uk|cz|ru|jp|eu|info|porn|sex|club|me|io)$", re.I)


def _norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _gender(value: str | None) -> str:
    g = (value or "").lower()
    if "trans" in g:
        return "trans"
    if "female" in g:
        return "female"
    if "male" in g:
        return "male"
    return "unknown" if not g else "other"


def _as_scene(item: dict) -> dict:
    """A catalog scene in the shape the matching code reads (site, performers, tags, details)."""
    return {
        "id": f"{item.get('source')}:{item.get('id')}",
        "title": item.get("title"),
        "date": item.get("date"),
        "duration": item.get("duration"),
        "details": item.get("details") or item.get("description"),
        "url": item.get("url"),
        "image": item.get("image"),
        "site": {"name": item.get("studio_name")} if item.get("studio_name") else None,
        "performers": [{"name": p.get("name"), "gender": p.get("gender")} for p in item.get("performers") or []
                       if p.get("name")],
        "tags": [{"name": t if isinstance(t, str) else (t or {}).get("name")} for t in item.get("tags") or []],
        "source": item.get("source"),
    }


async def _enrich_scene_details(client: httpx.AsyncClient, scene: dict) -> dict:
    """Fetch full scene record from local catalog when list result omits `details`."""
    if scene.get("details"):
        return scene
    scene_id = str(scene.get("id") or "")
    if ":" not in scene_id:
        return scene
    source, raw_id = scene_id.split(":", 1)
    if not source or not raw_id:
        return scene
    try:
        resp = await client.get(
            f"{CATALOG_BASE}/v1/scenes/{source}/{raw_id}",
            headers={"X-VW-Project": CATALOG_PROJECT},
            timeout=10.0,
        )
        if resp.status_code == 200:
            full = resp.json()
            details = full.get("details") or full.get("description")
            if details:
                scene["details"] = details
    except Exception:
        pass
    return scene


def _as_person(item: dict, kind: str) -> dict:
    if kind == "performers":
        return {"name": item.get("name"), "gender": _gender(item.get("gender")), "image": item.get("image"),
                "aliases": item.get("aliases") or [], "source": item.get("source")}
    return {"name": item.get("name"), "logo": item.get("image"), "image": item.get("image"),
            "source": item.get("source")}


async def _catalog_request(client: httpx.AsyncClient, kind: str, params: dict) -> dict:
    """``kind`` (scenes | performers | sites) looked up in the catalog; returns ``{"data": [...]}`` as TPDB did.

    People are asked ``PEOPLE_POOL`` at a time and ordered exact name first, then by scene count, so ``limit: 1``
    takes the right person rather than the first namesake."""
    q = (params.get("q") or "").strip()
    limit = int(params.get("limit") or 10)
    if kind == "sites":
        q = _DOMAIN.sub("", q)            # "SexMex.xxx" is listed as "Sex Mex"
    if not q:
        return {"data": []}
    if kind == "scenes":
        items = await _catalog_get(client, kind, q, limit)
        return {"data": [_as_scene(i) for i in items[:limit]]}
    # the catalog's q is a substring search ("Tiny" also finds "Tiny Texie"): only the same name counts, so a
    # namesake's picture is never taken; the one with an image and the most scenes first. The substring search
    # needs the catalog's spelling, so the name's variants are asked in turn ("AliceBlack" -> "Alice Black").
    want = _norm(q)
    for variant in _variants(q):
        items = await _catalog_get(client, kind, variant, max(limit, PEOPLE_POOL))
        items = [i for i in items
                 if _norm(_DOMAIN.sub("", i.get("name") or "") if kind == "sites" else i.get("name")) == want]
        if items:
            items.sort(key=lambda i: (not i.get("image"), -(i.get("scenes") or 0)))
            return {"data": [_as_person(i, kind) for i in items[:limit]]}
    return {"data": []}


async def _catalog_get(client: httpx.AsyncClient, kind: str, q: str, limit: int) -> list[dict]:
    resp = await client.get(f"{CATALOG_BASE}{_CATALOG_ROUTES[kind]}", params={"q": q, "limit": limit},
                            headers={"X-VW-Project": CATALOG_PROJECT}, timeout=15.0)
    resp.raise_for_status()
    return resp.json().get("items") or []


def _variants(name: str) -> list[str]:
    """The name as given, then with separators as spaces ("Indecentes-Voisines"), then camel case split
    ("AliceBlack", "HouseholdFantasy"), then both, then a possessive on words ending in s ("Jays POV" ->
    "Jay's POV": every such word, then each alone); each asked once."""
    spaced = re.sub(r"[._\-]+", " ", name).strip()
    camel = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=[0-9])", " ", name).strip()
    both = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=[0-9])", " ", spaced).strip()
    words = both.split()
    # words of 3+ letters ending in a single s (not "ss"), without an apostrophe already
    s_words = [i for i, w in enumerate(words) if len(w) > 2 and w[-1] in "sS" and w[-2] not in "sS'" and "'" not in w]
    possessive = []
    if s_words:
        possessive.append(" ".join(w[:-1] + "'" + w[-1] if i in s_words else w for i, w in enumerate(words)))
        if len(s_words) > 1:
            possessive += [" ".join(w[:-1] + "'" + w[-1] if i == k else w for i, w in enumerate(words))
                           for k in s_words[:3]]
    out: list[str] = []
    for v in (name.strip(), spaced, camel, both, *possessive):
        v = re.sub(r"\s+", " ", v)
        if v and v not in out:
            out.append(v)
    return out

import re
from .taxonomy.dictionaries import KNOWN_STUDIOS, clean_title_for_search


def generate_candidate_scene_queries(
    title: str,
    studio_hint: str | None = None,
    performer_hints: list[str] | None = None,
) -> list[str]:
    """Generate candidate search strings to query TPDB /scenes endpoint.

    TPDB indexes scenes by their pure release title (e.g. "Shower Power",
    "Room Service"), whereas tube sites prepend studio and performer names
    (e.g. "Brazzers - Nicole Aniston - Shower Power 1080p").
    """
    candidates: list[str] = []
    cleaned = clean_title_for_search(title)
    if cleaned:
        candidates.append(cleaned)

    # Hyphen segment breakdown
    if " - " in title:
        parts = [p.strip() for p in title.split(" - ") if p.strip()]
        if len(parts) >= 2:
            last = clean_title_for_search(parts[-1])
            if last and last not in candidates:
                candidates.append(last)
        if len(parts) >= 3:
            mid_last = clean_title_for_search(f"{parts[-2]} {parts[-1]}")
            if mid_last and mid_last not in candidates:
                candidates.append(mid_last)

    # Strip studio hint from title
    stripped = cleaned
    if studio_hint:
        st_pat = re.compile(re.escape(studio_hint), re.IGNORECASE)
        stripped = st_pat.sub("", stripped).strip()
    for s in KNOWN_STUDIOS:
        if s in stripped.lower():
            st_pat = re.compile(r"\b" + re.escape(s) + r"\b", re.IGNORECASE)
            stripped = st_pat.sub("", stripped).strip()

    # Strip performers from title
    pure_title = stripped
    if performer_hints:
        for p in performer_hints:
            p_pat = re.compile(re.escape(p), re.IGNORECASE)
            pure_title = p_pat.sub("", pure_title).strip()

    pure_title = re.sub(r"\s+", " ", pure_title).strip()
    if pure_title and len(pure_title) >= 4 and pure_title not in candidates:
        candidates.append(pure_title)

    return candidates


def scene_terms(scene: dict) -> dict:
    """Categories, performers and studios (site, then its network) of a catalog scene."""
    studios = []
    site = scene.get("site")
    if site and site.get("name"):
        studios.append(site["name"])
        network = site.get("network")
        if network and network.get("name") and network["name"] != site["name"]:
            studios.append(network["name"])
    return {
        "categories": [t["name"] for t in scene.get("tags") or [] if t.get("name")],
        "performers": [p["name"] for p in scene.get("performers") or [] if p.get("name")],
        "studios": studios,
    }


#: Shortest normalised title accepted without a performer on both sides.
MIN_BARE_TITLE = 15


def _numbers(norm_title: str) -> list[int]:
    return sorted(int(n) for n in re.findall(r"\d+", norm_title))


def score_scene(item: dict, title: str, query: str, performer_hints: list[str], studio_hint: str | None,
                duration_hint: int | None) -> tuple[int, int]:
    """(title score, evidence score) of one catalog scene for a video.

    Title: 10 when the normalised titles are equal, 5 when one contains the other (8+ characters, the shorter at least
    half the longer), else 0. Evidence: +25 per hinted performer credited on the scene (at most two), +20 when the
    studio matches, +10 when the durations agree within 5 % (at least 60 s). Without performer hints, +15 per scene
    performer named in the title.

    With no performer evidence the title must be the video's whole title and at least ``MIN_BARE_TITLE`` characters:
    a short or partial title ("1st Visit", "Part 1", "Lisa") recurs within one studio, so studio and duration alone
    cannot tell its scenes apart. A contained title must carry the same numbers unless the durations agree, and durations more than twice apart
    (when both are known) refuse the scene."""
    t_item = _norm(item.get("title"))
    full = _norm(title)
    perf_names = [_norm(p.get("name")) for p in item.get("performers") or []]
    people = set(perf_names) | {_norm(h) for h in performer_hints or [] if h}
    dur = item.get("duration")
    dur_agrees = bool(duration_hint and dur and abs(int(duration_hint) - int(dur)) <= max(60, 0.05 * int(dur)))

    perf_ev = 0
    if performer_hints:
        hits = sum(1 for h in {_norm(h) for h in performer_hints if h} if h and h in perf_names)
        perf_ev = 25 * min(hits, 2)
    else:
        perf_ev = 15 * min(sum(1 for p in perf_names if len(p) >= 5 and p in full), 2)

    t_score = 0
    for t in {full, _norm(query)}:
        if t and t_item == t:
            t_score = 10
        elif t_score < 5 and t and t_item and min(len(t), len(t_item)) >= 8 and (t in t_item or t_item in t):
            short, long_ = sorted((t, t_item), key=len)
            # a title that is only a performer's name ("Sandra Soul") is contained in many titles: no credit;
            # nor when the numbers differ ("Round 3 ..." vs "...", "... Part 2") unless the durations agree (an
            # episode code like "S7:E5" or a studio code on the same scene)
            if short not in people and len(short) * 2 >= len(long_) and (
                    dur_agrees or _numbers(t) == _numbers(t_item)):
                t_score = 5
    if not perf_ev and not (t_item == full and len(full) >= MIN_BARE_TITLE):
        t_score = 0
    if duration_hint and dur and not 0.5 <= int(duration_hint) / int(dur) <= 2:
        t_score = 0    # a clip of a scene, a compilation or a whole movie is not that scene

    evidence = perf_ev
    site = _norm((item.get("site") or {}).get("name"))
    hint = _norm(studio_hint)
    if site and hint and (site == hint or (min(len(site), len(hint)) >= 5 and (site in hint or hint in site))):
        evidence += 20
    if dur_agrees:
        evidence += 10
    return t_score, evidence


#: Accept a scene only with a related title and independent evidence (a performer, the studio, or the duration);
#: a title alone ("Amateur", "Pretty") matches too many scenes.
MIN_EVIDENCE = 20


async def fetch_tpdb_tags(
    title: str,
    performer_hints: list[str] | None = None,
    studio_hint: str | None = None,
    duration_hint: int | None = None,
) -> dict | None:
    """Match an imported video to one scene of the local catalog (vault-raggae, StashDB + TPDB).

    Every candidate query (clean title, last " - " segment, title without studio / performer names) is searched; each
    result is scored (``score_scene``) and the best one is kept when its title is related, its evidence reaches
    ``MIN_EVIDENCE``, and no other scene ties it. Returns ``{"categories", "performers", "studios", "_scene"}`` or
    None. Nothing is cached here: the fetcher stores the matched scene with its video id, and a title that matched
    nothing is simply asked again next time (the catalog is ours, so a retry costs nothing outside)."""
    if not title:
        return None
    hints = [h for h in (performer_hints or []) if h]
    candidates = generate_candidate_scene_queries(title, studio_hint, hints)
    if not candidates:
        return None

    scored: dict[str, tuple[int, int, dict]] = {}
    try:
        async with httpx.AsyncClient() as client:
            for q in candidates:
                data = await _catalog_request(client, "scenes", {"q": q, "limit": 10})
                for item in (data or {}).get("data", []):
                    sid = str(item.get("id") or "")
                    if not sid:
                        continue
                    t_score, evidence = score_scene(item, title, q, hints, studio_hint, duration_hint)
                    if sid not in scored or (t_score + evidence) > sum(scored[sid][:2]):
                        scored[sid] = (t_score, evidence, item)
                best = max((s[0] + s[1] for s in scored.values() if s[0] and s[1] >= MIN_EVIDENCE), default=0)
                if best >= 45:     # title + performer + studio: no need to ask the next query
                    break
            accepted = [s for s in scored.values() if s[0] and s[1] >= MIN_EVIDENCE]
            if not accepted:
                return None
            top = max(s[0] + s[1] for s in accepted)
            winners = [s for s in accepted if s[0] + s[1] == top]
            if len(winners) > 1:
                # the same scene in both outside catalogs (StashDB + TPDB) is not a tie: keep the StashDB record
                same = {(_norm(w[2].get("title")), _norm((w[2].get("site") or {}).get("name")),
                         str(w[2].get("date") or "")[:10]) for w in winners}
                if len(same) == 1:
                    winners = sorted(winners, key=lambda w: 0 if w[2].get("source") == "stashdb" else 1)[:1]
            if len(winners) > 1:
                logger.info("catalog match ambiguous for %r: %d scenes score %d", title, len(winners), top)
                return None
            scene = await _enrich_scene_details(client, winners[0][2])
    except Exception as e:
        logger.warning(f"catalog scene match failed for '{title}': {e}")
        return None

    return {**scene_terms(scene), "_scene": scene}


async def verify_performer(name: str) -> dict | None:
    """Verify an unknown performer name against TPDB.

    Returns dict with canonical name, gender, and image_url if verified,
    or None if not found on TPDB.
    """
    clean_name = name.strip()
    if not clean_name:
        return None

    url = "performers"
    params = {"q": clean_name, "limit": 1}

    try:
        async with httpx.AsyncClient() as client:
            data = await _catalog_request(client, url, params)
        items = data.get("data", [])
        if not items:
            return None
        match = items[0]
        canonical = match.get("name") or clean_name
        image = match.get("face") or match.get("thumbnail") or match.get("image")
        gender = (match.get("gender") or "unknown").lower()
        if gender not in ("female", "male", "trans", "other"):
            gender = "unknown"
        return {
            "name": canonical,
            "gender": gender,
            "image_url": image,
            "aliases": match.get("aliases", []),
        }
    except Exception as e:
        logger.warning(f"TPDB performer verification failed for '{name}': {e}")
        return None


# --- Catalog link backfill ---------------------------------------------------------------------------------------
# Videos imported while the fetcher only matched when a term bucket was empty (until Fri 04 Dec 2026) have no scene.
# The backfill exports them (``GET /tpdb/unlinked``), matches them on the workstation against the local catalog with
# the same rules as ``score_scene``, and posts the links back (``POST /tpdb/link-scenes``), one short write per row.

class SceneLink(BaseModel):
    video_id: int
    scene: dict


class SceneLinkRequest(BaseModel):
    links: list[SceneLink]
    dry_run: bool = False


class SceneLinkResponse(BaseModel):
    linked: int
    already: int
    filled_description: int
    duplicates: list[dict]
    missing_videos: list[int]


LINK_SCENE_SQL = """
INSERT INTO vault_raggae_scenes (tpdb_id, title, video_id, data)
VALUES ($1, $2, $3, $4)
ON CONFLICT (tpdb_id) DO UPDATE
  SET data = EXCLUDED.data,
      title = EXCLUDED.title,
      video_id = CASE
          WHEN vault_raggae_scenes.video_id IS NULL
            OR NOT EXISTS (SELECT 1 FROM videos o WHERE o.id = vault_raggae_scenes.video_id AND o.disabled_at IS NULL)
          THEN EXCLUDED.video_id
          ELSE vault_raggae_scenes.video_id END
RETURNING video_id
"""


@router.get("/unlinked")
async def list_unlinked_videos(cursor_id: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=2000)) -> dict:
    """Active videos with no catalog scene, id order, with the hints the matcher needs. Read-only."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            await conn.execute("SET LOCAL statement_timeout = '20s'")
            await conn.execute("SET LOCAL lock_timeout = '2s'")
            rows = await conn.fetch(
                """
                SELECT v.id, v.title, v.duration_seconds, v.uploaded_at::date AS uploaded,
                       COALESCE((SELECT array_agg(s.name) FROM video_studios vs JOIN studios s ON s.id = vs.studio_id
                                  WHERE vs.video_id = v.id), '{}') AS studios,
                       COALESCE((SELECT array_agg(p.name) FROM video_pornstars vp JOIN pornstars p ON p.id = vp.pornstar_id
                                  WHERE vp.video_id = v.id), '{}') AS stars
                  FROM videos v
                 WHERE v.id > $1 AND v.disabled_at IS NULL
                   AND NOT EXISTS (SELECT 1 FROM vault_raggae_scenes s WHERE s.video_id = v.id)
                 ORDER BY v.id
                 LIMIT $2
                """,
                cursor_id, limit,
            )
    items = [{"id": r["id"], "title": r["title"], "dur": r["duration_seconds"],
              "up": r["uploaded"].isoformat() if r["uploaded"] else None,
              "studios": list(r["studios"]), "stars": list(r["stars"])} for r in rows]
    return {"items": items, "next_cursor": items[-1]["id"] if len(items) == limit else None}


@router.post("/link-scenes", response_model=SceneLinkResponse)
async def link_scenes(payload: SceneLinkRequest) -> SceneLinkResponse:
    """Store matched catalog scenes for existing videos (same rule as the fetcher: a scene stays with the active
    video that has it; a second active video is reported as a duplicate, not linked). A video with no description
    takes the scene's synopsis. Each row is its own short transaction."""
    if len(payload.links) > 500:
        raise HTTPException(status_code=400, detail="at most 500 links per call")
    linked = already = filled = 0
    duplicates: list[dict] = []
    missing: list[int] = []
    pool = await get_pool()
    async with pool.acquire() as conn:
        for link in payload.links:
            scene = link.scene or {}
            sid = str(scene.get("id") or "")
            if ":" not in sid:
                continue
            exists = await conn.fetchval("SELECT 1 FROM videos WHERE id = $1 AND disabled_at IS NULL", link.video_id)
            if not exists:
                missing.append(link.video_id)
                continue
            current = await conn.fetchval("SELECT video_id FROM vault_raggae_scenes WHERE tpdb_id = $1", sid)
            if payload.dry_run:
                if current is not None and int(current) != link.video_id:
                    other_active = await conn.fetchval(
                        "SELECT 1 FROM videos WHERE id = $1 AND disabled_at IS NULL", int(current))
                    if other_active:
                        duplicates.append({"video_id": link.video_id, "scene_id": sid, "linked_to": int(current)})
                        continue
                linked += 1
                continue
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '2s'")
                to = await conn.fetchval(LINK_SCENE_SQL, sid, scene.get("title") or "", link.video_id,
                                         json.dumps(scene))
                if to is not None and int(to) != link.video_id:
                    duplicates.append({"video_id": link.video_id, "scene_id": sid, "linked_to": int(to)})
                    continue
                if current is not None and int(current) == link.video_id:
                    already += 1
                else:
                    linked += 1
                details = (scene.get("details") or "").strip()
                if details:
                    res = await conn.execute(
                        "UPDATE videos SET description = $2, updated_at = now() "
                        "WHERE id = $1 AND coalesce(btrim(description), '') = ''",
                        link.video_id, details,
                    )
                    if res.endswith(" 1"):
                        filled += 1
    return SceneLinkResponse(linked=linked, already=already, filled_description=filled,
                             duplicates=duplicates, missing_videos=missing)


class SceneUnlink(BaseModel):
    video_id: int
    scene_id: str
    details: str | None = None


class SceneUnlinkRequest(BaseModel):
    links: list[SceneUnlink]
    dry_run: bool = True


@router.post("/unlink-scenes")
async def unlink_scenes(payload: SceneUnlinkRequest) -> dict:
    """Undo backfill links: delete the scene row only while it still points at that video, and clear the description
    only when it is still the scene synopsis the backfill copied in. Dry run by default; one short write per row."""
    if len(payload.links) > 500:
        raise HTTPException(status_code=400, detail="at most 500 links per call")
    unlinked = cleared = absent = 0
    pool = await get_pool()
    async with pool.acquire() as conn:
        for link in payload.links:
            present = await conn.fetchval(
                "SELECT 1 FROM vault_raggae_scenes WHERE tpdb_id = $1 AND video_id = $2", link.scene_id, link.video_id)
            if not present:
                absent += 1
                continue
            if payload.dry_run:
                unlinked += 1
                continue
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '2s'")
                res = await conn.execute(
                    "DELETE FROM vault_raggae_scenes WHERE tpdb_id = $1 AND video_id = $2", link.scene_id, link.video_id)
                unlinked += int(res.split()[-1])
                details = (link.details or "").strip()
                if details:
                    res = await conn.execute(
                        "UPDATE videos SET description = '', updated_at = now() WHERE id = $1 AND btrim(description) = $2",
                        link.video_id, details)
                    cleared += int(res.split()[-1])
    return {"unlinked": unlinked, "cleared_description": cleared, "absent": absent, "dry_run": payload.dry_run}


@router.post("/clear-notfound")
async def clear_notfound_rows(dry_run: bool = Query(True)) -> dict:
    """Remove the legacy ``notfound:`` cache rows (titles that once matched nothing; the matcher no longer caches
    misses, so these only hide videos from retries). Dry run by default."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        n = await conn.fetchval("SELECT count(*) FROM vault_raggae_scenes WHERE tpdb_id LIKE 'notfound:%'")
        if dry_run or not n:
            return {"notfound_rows": int(n), "deleted": 0}
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '2s'")
            res = await conn.execute("DELETE FROM vault_raggae_scenes WHERE tpdb_id LIKE 'notfound:%'")
    return {"notfound_rows": int(n), "deleted": int(res.split()[-1])}


class TpdbResolveResponse(BaseModel):
    imageUrl: str | None


class BatchItem(BaseModel):
    type: Literal["performer", "studio"]
    name: str


class BatchRequest(BaseModel):
    items: list[BatchItem]


async def _backfill_single(type_: str, name: str, slug: str, row_id: int) -> None:
    """Background task: fetch from TPDB and update the local DB for one missing image."""
    endpoint = "performers" if type_ == "performer" else "sites"
    url = endpoint
    params = {"q": name, "limit": 1}
    table = "pornstars" if type_ == "performer" else "studios"
    try:
        async with httpx.AsyncClient() as client:
            data = await _catalog_request(client, url, params)
        if not data or not data.get("data"):
            pool = await get_pool()
            async with pool.acquire() as conn:
                await conn.execute(f"UPDATE {table} SET image_url = '' WHERE id = $1", row_id)
            return
        items = data["data"]
        match = next(
            (i for i in items if i.get("image") or i.get("thumbnail") or i.get("face") or i.get("logo") or i.get("poster")),
            items[0]
        )
        if type_ == "performer":
            image_url = match.get("face") or match.get("thumbnail") or match.get("image")
            gender = match.get("gender", "").lower()
            if gender not in ("female", "male", "trans", "other"):
                gender = "unknown"
        else:
            image_url = match.get("logo") or match.get("poster") or match.get("image") or match.get("thumbnail")
            gender = None
        if not image_url:
            pool = await get_pool()
            async with pool.acquire() as conn:
                await conn.execute(f"UPDATE {table} SET image_url = '' WHERE id = $1", row_id)
            return
        pool = await get_pool()
        async with pool.acquire() as conn:
            if type_ == "performer" and gender and gender != "unknown":
                await conn.execute(
                    f"UPDATE {table} SET image_url = $1, gender = COALESCE(gender, $2::gender) WHERE id = $3",
                    image_url, gender, row_id
                )
            else:
                await conn.execute(
                    f"UPDATE {table} SET image_url = $1 WHERE id = $2",
                    image_url, row_id
                )
    except Exception as e:
        logger.warning(f"Background backfill failed for {type_} '{name}': {e}")


@router.get("/resolve", response_model=TpdbResolveResponse)
async def resolve_tpdb_image(
    q: str = Query(...),
    type: str = Query(...)  # 'performer' or 'studio'
) -> dict:
    """
    Check local DB first for an image for the given actor/studio.
    If none, proxy to TPDB API, fetch metadata, update local DB, and return image.
    """
    if type not in ("performer", "studio"):
        raise HTTPException(status_code=400, detail="type must be performer or studio")

    table = "pornstars" if type == "performer" else "studios"
    slug = slugify(q)
    
    # 1. Check local DB
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"SELECT id, image_url, name FROM {table} WHERE slug = $1 LIMIT 1",
            slug
        )
        # If we have a local record and it already has an image (or was marked empty), return it.
        if row and row["image_url"] is not None:
            return {"imageUrl": row["image_url"] if row["image_url"] != "" else None}

    # 2. Not in local DB or missing image. Hit TPDB.
    endpoint = "performers" if type == "performer" else "sites"
    url = endpoint
    params = {"q": q, "limit": 1}

    try:
        async with httpx.AsyncClient() as client:
            data = await _catalog_request(client, url, params)
    except Exception as e:
        logger.warning(f"TPDB resolve failed for {type} '{q}': {e}")
        return {"imageUrl": None}

    if not data or not data.get("data"):
        if row:
            async with pool.acquire() as conn:
                await conn.execute(f"UPDATE {table} SET image_url = '' WHERE id = $1", row["id"])
        return {"imageUrl": None}

    # Find first item with an image
    items = data["data"]
    match = next((item for item in items if item.get("image") or item.get("thumbnail") or item.get("face") or item.get("logo") or item.get("poster")), items[0])

    if type == "performer":
        image_url = match.get("face") or match.get("thumbnail") or match.get("image")
        gender = match.get("gender", "").lower()
        if gender not in ("female", "male", "trans", "other"):
            gender = "unknown"
    else:
        image_url = match.get("logo") or match.get("poster") or match.get("image") or match.get("thumbnail")
        gender = None

    if not image_url:
        if row:
            async with pool.acquire() as conn:
                await conn.execute(f"UPDATE {table} SET image_url = '' WHERE id = $1", row["id"])
        return {"imageUrl": None}

    # 3. Update local DB if row exists
    if row:
        async with pool.acquire() as conn:
            if type == "performer" and gender and gender != "unknown":
                await conn.execute(
                    f"UPDATE {table} SET image_url = $1, gender = COALESCE(gender, $2::gender) WHERE id = $3",
                    image_url, gender, row["id"]
                )
            else:
                await conn.execute(
                    f"UPDATE {table} SET image_url = $1 WHERE id = $2",
                    image_url, row["id"]
                )

    return {"imageUrl": image_url}


@router.post("/resolve-batch")
async def resolve_tpdb_batch(
    req: BatchRequest,
    background_tasks: BackgroundTasks,
) -> dict:
    """
    Batch resolver: look up image_url for a list of performers/studios from the
    local DB and return whatever we already have. For any row that is missing an
    image, enqueue a background TPDB fetch so the next request will hit the DB.

    Response shape: { "results": { "performer:Name": url | null, ... } }
    """
    if not req.items:
        return {"results": {}}

    pool = await get_pool()

    # Split by type so we can do two bulk lookups instead of N individual queries
    performer_names = [i.name for i in req.items if i.type == "performer"]
    studio_names    = [i.name for i in req.items if i.type == "studio"]
    performer_slugs = [slugify(n) for n in performer_names]
    studio_slugs    = [slugify(n) for n in studio_names]

    async with pool.acquire() as conn:
        ps_rows = await conn.fetch(
            "SELECT id, slug, name, image_url FROM pornstars WHERE slug = ANY($1) AND deleted_at IS NULL",
            performer_slugs
        ) if performer_slugs else []
        st_rows = await conn.fetch(
            "SELECT id, slug, name, image_url FROM studios WHERE slug = ANY($1) AND deleted_at IS NULL",
            studio_slugs
        ) if studio_slugs else []

    # Index by slug for O(1) lookup
    ps_by_slug = {r["slug"]: r for r in ps_rows}
    st_by_slug = {r["slug"]: r for r in st_rows}

    results: dict[str, str | None] = {}
    backfill_count = 0
    enqueued: set[tuple[str, str]] = set()
    for item in req.items:
        key = f"{item.type}:{item.name}"
        slug = slugify(item.name)
        row = ps_by_slug.get(slug) if item.type == "performer" else st_by_slug.get(slug)

        if row and row["image_url"] is not None:
            results[key] = row["image_url"] if row["image_url"] != "" else None
        else:
            # Return None immediately; trigger background fetch if we have a DB row (and it's not marked negative)
            results[key] = None
            backfill_key = (item.type, slug)
            if row and backfill_count < TPDB_BATCH_BACKFILL_LIMIT and backfill_key not in enqueued:
                background_tasks.add_task(
                    _backfill_single,
                    item.type, item.name, slug, row["id"]
                )
                enqueued.add(backfill_key)
                backfill_count += 1

    return {"results": results}
