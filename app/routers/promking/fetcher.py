"""
Fetcher bridge — POST /run spawns the shared-tube TS CLI as a subprocess and
emits NDJSON to stdout. GET /stream/{run_id} relays those NDJSON lines as
Server-Sent Events to the admin console. Persistence (insert into `videos`)
happens here in FastAPI once the CLI emits the final `videos` event.

The CLI lives at: shared-tube/shared/src/fetcher/cli.ts
The wire format is documented at:
  Prom-King/shared-tube/docs/router-integration.md

Env vars:
  PROMKING_SHARED_TUBE_PATH   absolute path to the shared-tube checkout
                              (default: ../../Prom-King/shared-tube relative to pipelines)
  PROMKING_FETCH_HOST         user@host that runs the CLI over SSH instead of this machine. Its key there is
                              pinned to one command, which gets the CLI's own arguments.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shlex
import shutil
import random
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, Optional
from pydantic import BaseModel

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import StreamingResponse

from .db import get_admin_pool as get_pool
from ._models import FetchRunHandle, FetchRunRequest, Site
from .tpdb import fetch_tpdb_tags
from .taxonomy.classifier import TaxonomyClassifier

router = APIRouter(prefix="/fetcher", tags=["promking:fetcher"])


class CursorUpdateRequest(BaseModel):
    site: Site
    source: str
    page: int


# ─── Run registry (in-memory) ──────────────────────────────────────────────

@dataclass
class RunState:
    run_id: str
    site: str
    source: str
    pages: int
    start_page: Optional[int] = None
    # Term-scoped runs (studio/pornstar/category archive). These ignore the
    # manual cursor and walk the archive sequentially from page 1.
    term_type: Optional[str] = None
    term_name: Optional[str] = None
    term_slug: Optional[str] = None
    fetch_all: bool = False
    db_run_id: Optional[int] = None
    process: Optional[asyncio.subprocess.Process] = None
    # Subscribers receive each NDJSON line as it arrives.
    queues: list[asyncio.Queue[str]] = field(default_factory=list)
    summary: dict[str, int] = field(default_factory=dict)
    finished: bool = False
    error: Optional[str] = None
    stderr_log: Optional[str] = None
    advance_cursor: bool = True
    stop_consecutive_duplicates: Optional[int] = None
    stop_total_duplicates: Optional[int] = None


_runs: dict[str, RunState] = {}
_runs_lock = asyncio.Lock()


async def _create_fetch_run_state(
    *,
    site: str,
    source: str,
    pages: int,
    start_page: Optional[int] = None,
    term_type: Optional[str] = None,
    term_name: Optional[str] = None,
    term_slug: Optional[str] = None,
    fetch_all: bool = False,
    advance_cursor: bool = True,
    stop_consecutive_duplicates: Optional[int] = None,
    stop_total_duplicates: Optional[int] = None,
) -> tuple[RunState, datetime]:
    run_id = uuid.uuid4().hex
    state = RunState(
        run_id=run_id,
        site=site,
        source=source,
        pages=pages,
        start_page=start_page,
        term_type=term_type,
        term_name=term_name,
        term_slug=term_slug,
        fetch_all=fetch_all,
        advance_cursor=advance_cursor,
        stop_consecutive_duplicates=stop_consecutive_duplicates,
        stop_total_duplicates=stop_total_duplicates,
    )
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO fetch_runs (site, source, started_at, log)
            VALUES ($1, $2, NOW(), $3::jsonb)
            RETURNING id, started_at
            """,
            site,
            source,
            {"query": term_name or term_slug or ""},
        )
    state.db_run_id = int(row["id"])
    async with _runs_lock:
        _runs[run_id] = state
    return state, row["started_at"]


# ─── POST /fetcher/run ─────────────────────────────────────────────────────

@router.post("/cron/reload")
async def reload_cron_jobs() -> dict:
    """Re-read `settings.fetcher_cron` per site and rebuild the APScheduler
    job list. Called by the admin after saving a schedule so changes apply
    without an API restart."""
    try:
        from .cron import reload_jobs
        await reload_jobs()
        return {"ok": True}
    except Exception as exc:
        # Non-fatal: schedules will apply on next API restart anyway.
        return {"ok": False, "error": str(exc)}


@router.get("/cron/jobs")
async def list_cron_jobs() -> list[dict]:
    """
    List every scheduled fetcher job across all sites, with next-fire time
    (from APScheduler) and last-run status (from fetch_runs). The admin uses
    this to render a schedule dashboard without having to reload the tab.
    """
    from .cron import get_scheduled_jobs
    return await get_scheduled_jobs()


@router.get("/cursors")
async def get_all_cursors(site: Site = Query(...)) -> dict[str, int]:
    """Get current page cursor for each source on this site."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT value FROM settings WHERE site = $1 AND key = 'fetcher_manual_cursor'",
            site,
        )
    if row and row["value"]:
        val = json.loads(row["value"]) if isinstance(row["value"], str) else row["value"]
        if isinstance(val, dict):
            return {str(k): int(v) for k, v in val.items() if str(v).isdigit()}
    return {}


@router.put("/cursors")
async def set_cursor(payload: CursorUpdateRequest) -> dict:
    """Set the current page index for a source on this site."""
    if payload.page < 1:
        raise HTTPException(status_code=400, detail="Page must be at least 1")
    await update_manual_cursor(payload.site, payload.source, payload.page)
    return {"ok": True, "site": payload.site, "source": payload.source, "page": payload.page}


@router.post("/run", response_model=FetchRunHandle)
async def run_fetcher(req: FetchRunRequest, bg: BackgroundTasks) -> FetchRunHandle:
    # Runs started by hand always begin at the page asked for, or page 1 — never
    # at the saved back-catalog cursor — and leave that cursor untouched.
    state, started_at = await _create_fetch_run_state(
        site=req.site,
        source=req.source,
        pages=req.pages,
        start_page=getattr(req, "start_page", None) or 1,
        term_type=req.term_type,
        term_name=req.term_name,
        term_slug=req.term_slug,
        fetch_all=req.fetch_all,
        advance_cursor=False,
    )

    # Spawn the subprocess in the background.
    bg.add_task(_drive_subprocess, state)
    return FetchRunHandle(
        run_id=state.run_id,
        site=req.site,
        source=req.source,
        pages=req.pages,
        started_at=started_at,
    )


@router.post("/cancel/{run_id}")
async def cancel_run(run_id: str) -> dict:
    """Terminate the active fetcher subprocess for run_id and mark the run finished."""
    async with _runs_lock:
        state = _runs.get(run_id)
    if state is None:
        return {"ok": False, "message": "run not found"}
    if state.finished:
        return {"ok": True, "message": "run already finished"}
    state.error = "Cancelled by operator"
    if state.process and state.process.returncode is None:
        try:
            state.process.terminate()
        except Exception:
            pass
    await _finalize_run(state)
    return {"ok": True}


# ─── GET /fetcher/stream/{run_id} ──────────────────────────────────────────

@router.get("/stream/{run_id}")
async def stream_run(run_id: str) -> StreamingResponse:
    async with _runs_lock:
        state = _runs.get(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="unknown run")
    queue: asyncio.Queue[str] = asyncio.Queue()
    state.queues.append(queue)

    async def gen() -> AsyncIterator[bytes]:
        try:
            # Heartbeat so the SSE conn doesn't get nginx-reaped.
            last_beat = time.time()
            while True:
                try:
                    line = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    if state.finished and queue.empty():
                        break
                    if time.time() - last_beat > 14:
                        yield b": heartbeat\n\n"
                        last_beat = time.time()
                    continue
                last_beat = time.time()
                # Each NDJSON line becomes an SSE `data:` chunk.
                yield f"data: {line}\n\n".encode("utf-8")
                if state.finished and queue.empty():
                    break
        finally:
            try:
                state.queues.remove(queue)
            except ValueError:
                pass

    return StreamingResponse(gen(), media_type="text/event-stream")


# ─── GET /fetcher/runs ─────────────────────────────────────────────────────

@router.get("/runs")
async def recent_runs(limit: int = 25, site: Site | None = Query(None)) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        if site:
            rows = await conn.fetch(
                """
                SELECT id, site::text AS site, source, started_at, finished_at,
                       fetched, added, skipped, errors, log->>'query' AS query
                FROM fetch_runs
                WHERE site = $1
                ORDER BY started_at DESC
                LIMIT $2
                """,
                site,
                min(max(limit, 1), 200),
            )
        else:
            rows = await conn.fetch(
                """
                SELECT id, site::text AS site, source, started_at, finished_at,
                       fetched, added, skipped, errors, log->>'query' AS query
                FROM fetch_runs
                ORDER BY started_at DESC
                LIMIT $1
                """,
                min(max(limit, 1), 200),
            )
    return [dict(r) for r in rows]


# ─── subprocess driver ────────────────────────────────────────────────────

def _shared_tube_path() -> Path:
    env = os.environ.get("PROMKING_SHARED_TUBE_PATH")
    if env:
        return Path(env)
    # Default: sibling repo layout - vaultwares-api/.. / Prom-King/shared-tube
    return (
        Path(__file__).resolve().parents[3] / ".." / "Prom-King" / "shared-tube"
    ).resolve()


async def get_manual_cursor(site: str, source: str) -> int:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT value FROM settings WHERE site = $1 AND key = 'fetcher_manual_cursor'",
            site,
        )
    if row and row["value"]:
        val = json.loads(row["value"]) if isinstance(row["value"], str) else row["value"]
        if isinstance(val, dict):
            try:
                return int(val.get(source, 1))
            except Exception:
                pass
    return 1


async def update_manual_cursor(site: str, source: str, page: int) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "SELECT value FROM settings WHERE site = $1 AND key = 'fetcher_manual_cursor'",
            site,
        )
        val = {}
        if row and row["value"]:
            # asyncpg's jsonb codec (db.py) decodes to native. Keep the
            # legacy string branch for defense against any un-migrated codec.
            val = json.loads(row["value"]) if isinstance(row["value"], str) else row["value"]
            if not isinstance(val, dict):
                val = {}
        val[source] = page

        await conn.execute(
            """
            INSERT INTO settings (site, key, value, updated_at)
            VALUES ($1::text::site, 'fetcher_manual_cursor', $2::jsonb, NOW())
            ON CONFLICT (site, key) DO UPDATE
              SET value = EXCLUDED.value,
                  updated_at = NOW()
            """,
            site,
            json.dumps(val),
        )


def _expand_link_aliases(links: list[str]) -> list[str]:
    expanded = set(links)
    for l in links:
        if "fullvideos.to" in l:
            expanded.add(l.replace("fullvideos.to", "fullvideos.xxx"))
        elif "fullvideos.xxx" in l:
            expanded.add(l.replace("fullvideos.xxx", "fullvideos.to"))
        if "pxp.cool" in l:
            expanded.add(l.replace("pxp.cool", "pornxp.bz"))
            expanded.add(l.replace("pxp.cool", "pornxp.fo"))
            expanded.add(l.replace("pxp.cool", "pornxp.com"))
        elif "pornxp.bz" in l or "pornxp.fo" in l or "pornxp.com" in l:
            expanded.add(re.sub(r"pornxp\.(?:bz|fo|com)", "pxp.cool", l))
        if "www.1porn.tv" in l:
            expanded.add(l.replace("www.1porn.tv", "1porn.tv"))
        elif "1porn.tv" in l and "www.1porn.tv" not in l:
            expanded.add(l.replace("1porn.tv", "www.1porn.tv"))
    return list(expanded)


async def check_existing_links(site: str, links: list[str]) -> set[str]:
    """
    Which of `links` are already known to us globally? Videos are catalogued
    once across the unified network.
    Expands known domain aliases (fullvideos.xxx <-> fullvideos.to, pornxp.bz <-> pxp.cool)
    to match legacy rows.
    """
    if not links:
        return set()
    search_links = _expand_link_aliases(links)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT v.source_url
              FROM videos v
             WHERE v.source_url = ANY($1)
            """,
            search_links,
        )
    matched = {r["source_url"] for r in rows}
    result = set()
    for l in links:
        if l in matched:
            result.add(l)
        else:
            aliases = _expand_link_aliases([l])
            if any(a in matched for a in aliases):
                result.add(l)
    return result


async def check_existing_site_slugs(site: str, slugs: list[str]) -> set[str]:
    """Check which of candidate slugs already exist in videos globally."""
    return await check_existing_slugs(slugs)


async def check_existing_slugs(slugs: list[str]) -> set[str]:
    """Check which of candidate slugs already exist in videos table globally."""
    if not slugs:
        return set()
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT slug
              FROM videos
             WHERE slug = ANY($1)
            """,
            slugs,
        )
    return {r["slug"] for r in rows}


def filter_duplicate_candidates(
    candidates: list[dict],
    existing_urls: set[str],
    existing_slugs: set[str],
) -> list[dict]:
    """Filter candidates that are already on this site by sourceUrl or slug, or duplicate on the page."""
    unique_candidates = []
    seen_urls = set(existing_urls)
    seen_slugs = set(existing_slugs)

    for c in candidates:
        url = c.get("sourceUrl")
        slug = _slugify(c.get("title") or "")
        if not url or not slug:
            continue

        if url in seen_urls or slug in seen_slugs:
            continue

        seen_urls.add(url)
        seen_slugs.add(slug)
        unique_candidates.append(c)

    return unique_candidates


def _name_key(name: str) -> str:
    return " ".join(str(name).strip().lower().split())


def _unique_names(names: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        clean = str(name).strip()
        if not clean:
            continue
        key = _name_key(clean)
        if key in seen:
            continue
        seen.add(key)
        out.append(clean)
    return out


def _merge_validated_term_names(
    source_names: list[str],
    local_matches: dict[str, dict],
    tpdb_names: list[str],
) -> list[str]:
    """
    Keep exact local DB matches first, including old names that now point at a
    merged primary. Unmatched scraped names are not trusted unless TPDB returns
    them or a TPDB canonical replacement.
    """
    ordered: list[str] = []
    seen: set[str] = set()

    for name in _unique_names(source_names):
        match_data = local_matches.get(_name_key(name))
        if not match_data:
            continue
        canonical = match_data["name"]
        key = _name_key(canonical)
        if key not in seen:
            ordered.append(canonical)
            seen.add(key)

    for name in _unique_names(tpdb_names):
        key = _name_key(name)
        if key not in seen:
            ordered.append(name)
            seen.add(key)

    return ordered


async def _fetch_local_term_matches(conn, table: str, names: list[str]) -> dict[str, dict]:
    keys = [_name_key(name) for name in names if str(name).strip()]
    if not keys:
        return {}
    rows = await conn.fetch(
        f"""
        SELECT lower(match.name) AS source_key,
               COALESCE(primary_term.name, match.name) AS canonical_name,
               COALESCE(primary_term.disabled, match.disabled) AS disabled
          FROM {table} AS match
          LEFT JOIN {table} AS primary_term
            ON primary_term.id = match.merged_into_id
           AND primary_term.deleted_at IS NULL
         WHERE lower(match.name) = ANY($1::text[])
           AND (match.deleted_at IS NULL OR primary_term.id IS NOT NULL)
           AND COALESCE(primary_term.undesirable, match.undesirable, false) = false
        """,
        keys,
    )
    return {str(r["source_key"]): {"name": str(r["canonical_name"]), "disabled": bool(r["disabled"])} for r in rows}


async def _fetch_shared_name_words(conn, names: list[str]) -> set[str]:
    """The single-word names that are also part of another performer's longer name ("rose")."""
    words = sorted({key for key in (_name_key(name) for name in names) if key and " " not in key})
    if not words:
        return set()
    rows = await conn.fetch(
        """
        SELECT DISTINCT part
          FROM pornstars, unnest(string_to_array(lower(name), ' ')) AS part
         WHERE deleted_at IS NULL
           AND position(' ' in btrim(name)) > 0
           AND part = ANY($1::text[])
        """,
        words,
    )
    return {str(r["part"]) for r in rows}


async def _validate_video_terms(
    v: dict,
    pornstar_matches: dict[str, dict],
    studio_matches: dict[str, dict],
    category_matches: dict[str, dict],
    shared_name_words: set[str] | None = None,
) -> None:
    raw_pornstars = [str(n).strip() for n in (v.get("pornstars") or []) if str(n).strip()]
    raw_studios = [str(n).strip() for n in (v.get("studios") or []) if str(n).strip()]
    raw_categories = [str(n).strip() for n in (v.get("categories") or []) if str(n).strip()]

    # Use offline taxonomy classifier to sort all incoming terms into proper buckets
    classifier = TaxonomyClassifier(
        db_pornstars=set(pornstar_matches.keys()),
        db_studios=set(studio_matches.keys()),
        db_categories=set(category_matches.keys()),
        shared_name_words=shared_name_words,
    )
    classified_cats, classified_porn, classified_studios = classifier.classify_video_tags(
        title=v.get("title", ""),
        categories=raw_categories,
        pornstars=raw_pornstars,
        studios=raw_studios,
        # A source's tags never create a category (operator, Fri 25 Dec 2026): they filled the list with performer
        # names and single title words. New categories come from the scene catalog or the admin.
        allow_new_categories=False,
    )

    # Every imported video is matched to the scene catalog (operator, Fri 04 Dec 2026: "the fetcher is supposed to do
    # the matching on every imported video"); the scene's terms only fill the buckets the source left empty.
    missing = {"cats": not classified_cats, "porn": not classified_porn, "studios": not classified_studios}
    tpdb_data = await fetch_tpdb_tags(
        v.get("title"),
        performer_hints=classified_porn,
        studio_hint=classified_studios[0] if classified_studios else None,
        duration_hint=v.get("durationSeconds"),
    )
    if tpdb_data:
        scene = tpdb_data.get("_scene")
        v["_scene"] = scene
        if isinstance(scene, dict):
            if not v.get("description"):
                scene_desc = (scene.get("details") or scene.get("description") or "").strip()
                if scene_desc:
                    v["description"] = scene_desc
            if not v.get("uploaded_at") and isinstance(scene.get("date"), str) and len(scene["date"]) == 10:
                v["uploaded_at"] = scene["date"]
        # Route TPDB terms through classifier
        tpdb_cats = tpdb_data.get("categories", [])
        tpdb_porn = tpdb_data.get("performers", [])
        tpdb_stud = tpdb_data.get("studios", [])
        c_cats, c_porn, c_stud = classifier.classify_video_tags(
            title="",
            categories=tpdb_cats,
            pornstars=tpdb_porn,
            studios=tpdb_stud,
        )
        if missing["cats"]:
            classified_cats.extend(c for c in c_cats if c not in classified_cats)
        if missing["porn"]:
            classified_porn.extend(p for p in c_porn if p not in classified_porn)
        if missing["studios"]:
            classified_studios.extend(s for s in c_stud if s not in classified_studios)

    v["categories"] = _unique_names(classified_cats)
    v["pornstars"] = _unique_names(classified_porn)
    v["studios"] = _unique_names(classified_studios)


def _remote_fetch_command(host: str, args: list[str]) -> list[str]:
    """The CLI on another machine. Names can hold spaces and quotes, and SSH hands the far side one string."""
    if host.startswith("-"):
        raise ValueError("PROMKING_FETCH_HOST must be user@host")
    return [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
        "--",  # without it ssh reads the command's own --site=... as options, even after the host
        host,
        shlex.join(args),
    ]


async def _run_subprocess_for_page(
    state: RunState, page_num: int
) -> tuple[list[dict], dict | None]:
    fetch_host = os.environ.get("PROMKING_FETCH_HOST", "").strip()
    cwd = _shared_tube_path()
    cli = cwd / "shared" / "src" / "fetcher" / "cli.ts"
    if not fetch_host and not cli.exists():
        raise FileNotFoundError(f"fetcher CLI not found at {cli}")

    args = [
        f"--site={state.site}",
        f"--source={state.source}",
        "--pages=1",
        f"--startPage={page_num}",
        "--cacheMedia=true",
    ]
    if state.term_type:
        args.append(f"--termType={state.term_type}")
        if state.term_name:
            args.append(f"--termName={state.term_name}")
        if state.term_slug:
            args.append(f"--termSlug={state.term_slug}")
    if not fetch_host:
        args = ["--filter", "@promking/shared-tube", "fetcher:run", "--", *args]

    is_windows = platform.system() == "Windows"
    PIPE_LIMIT = 10 * 1024 * 1024  # 10 MiB
    if fetch_host:
        proc = await asyncio.create_subprocess_exec(
            *_remote_fetch_command(fetch_host, args),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=PIPE_LIMIT,
        )
    elif is_windows:
        shell_cmd = "pnpm " + " ".join(f'"{a}"' if " " in a else a for a in args)
        proc = await asyncio.create_subprocess_shell(
            shell_cmd,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=PIPE_LIMIT,
        )
    else:
        pnpm_path = shutil.which("pnpm") or "pnpm"
        proc = await asyncio.create_subprocess_exec(
            pnpm_path,
            *args,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=PIPE_LIMIT,
        )

    state.process = proc
    assert proc.stdout is not None
    assert proc.stderr is not None

    videos = []
    listing_meta: dict | None = None
    stderr_buf = []

    async def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip("\n")
            if text:
                stderr_buf.append(text)
                await _broadcast(state, json.dumps({"event": "log", "line": f"stderr (page {page_num}): {text}"}))

    stderr_task = asyncio.create_task(_drain_stderr())

    while True:
        try:
            line = await proc.stdout.readline()
        except (asyncio.LimitOverrunError, ValueError) as e:
            await _broadcast(state, json.dumps({"event": "error", "message": f"CLI stdout read failed: {e}"}))
            break
        if not line:
            break
        text = line.decode("utf-8", errors="replace").rstrip("\n")
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = {"event": "log", "line": text}
        
        event = payload.get("event")
        if event == "log":
            log_line = f"[Page {page_num}] {payload.get('line', '')}"
            await _broadcast(state, json.dumps({"event": "log", "line": log_line}))
        elif event == "start":
            await _broadcast(state, json.dumps({"event": "log", "line": f"[Page {page_num}] ▶ Scrape started for {payload.get('source')} (pages={payload.get('pages')})"}))
        elif event == "videos":
            chunk = payload.get("videos")
            if isinstance(chunk, list):
                videos.extend(chunk)
        elif event == "listing_meta":
            # First-page-only signal from the CLI: how many items the source
            # says the archive contains. Used by _drive_term_run to cap
            # pagination on sources (pornxp) that keep serving unrelated
            # content past the real end.
            total = payload.get("totalItems")
            page_size = payload.get("pageSize")
            listing_meta = {
                "total_items": int(total) if isinstance(total, (int, float)) else None,
                "page_size": int(page_size) if isinstance(page_size, (int, float)) else None,
            }

    return_code = await proc.wait()
    try:
        await asyncio.wait_for(stderr_task, timeout=5)
    except asyncio.TimeoutError:
        stderr_task.cancel()

    if return_code != 0:
        tail = "\n".join(stderr_buf[-10:]) or "(no stderr)"
        raise RuntimeError(f"fetcher exited with code {return_code}. stderr tail: {tail}")

    return videos, listing_meta


async def _drive_term_run(state: RunState) -> None:
    """
    Term-scoped run: walk the archive (studio/pornstar/category) sequentially
    from page 1. Ignores the manual cursor entirely — archives are small and
    ordered, so random offsets and duplicate-zone heuristics don't apply.
    Stops on the first empty page, after `pages` pages (unless fetch_all),
    when two consecutive pages return only rows already in the DB, or at the
    safety cap. Progress is broadcast per page so the admin can see it.
    """
    try:
        label = f"{state.term_type}:{state.term_name or state.term_slug}"
        MAX_SAFETY_PAGES = 30
        page_budget = MAX_SAFETY_PAGES if state.fetch_all else min(state.pages, MAX_SAFETY_PAGES)
        target = f"up to {page_budget} page(s)"
        await _broadcast(state, json.dumps({"event": "log", "line": f"▶ Term fetch {label} on {state.source} — {target}, cursor ignored."}))

        fetched_urls: set[str] = set()
        current_page = 1
        pages_counted = 0
        consecutive_all_known_pages = 0
        source_declared_pages: Optional[int] = None
        state.summary = {"fetched": 0, "added": 0, "skipped": 0, "errors": 0}

        while (state.fetch_all or pages_counted < page_budget) and current_page <= MAX_SAFETY_PAGES:
            progress_str = f"counted {pages_counted}/{page_budget}" if not state.fetch_all else "fetch-all"
            await _broadcast(state, json.dumps({"event": "log", "line": f"--- Fetching Page {current_page} ({progress_str}) ---"}))
            try:
                page_videos, listing_meta = await _run_subprocess_for_page(state, current_page)
            except Exception as e:
                state.error = f"Subprocess failed on page {current_page}: {e}"
                await _broadcast(state, json.dumps({"event": "error", "message": state.error}))
                break

            if listing_meta and source_declared_pages is None:
                total = listing_meta.get("total_items")
                page_size = listing_meta.get("page_size") or len(page_videos) or 36
                if total and page_size:
                    source_declared_pages = max(1, (total + page_size - 1) // page_size)
                    new_budget = min(page_budget, source_declared_pages)
                    if new_budget < page_budget:
                        await _broadcast(state, json.dumps({"event": "log", "line": f"📐 Source declares {total} videos / {page_size} per page → capping at {source_declared_pages} page(s)."}))
                        page_budget = new_budget

            if not page_videos:
                await _broadcast(state, json.dumps({"event": "log", "line": f"Page {current_page} returned 0 videos — end of archive."}))
                break

            page_new_urls: list[str] = []
            page_candidates: list[dict] = []
            for v in page_videos:
                url = v.get("sourceUrl")
                if url and url not in fetched_urls:
                    fetched_urls.add(url)
                    page_candidates.append(v)
                    page_new_urls.append(url)
            if not page_new_urls:
                await _broadcast(state, json.dumps({"event": "log", "line": f"Page {current_page} repeated earlier items — end of archive."}))
                break

            existing_on_page = await check_existing_links(state.site, page_new_urls)
            unknown_on_page = len(page_new_urls) - len(existing_on_page)
            await _broadcast(state, json.dumps({"event": "log", "line": f"Page {current_page}: {unknown_on_page} new / {len(existing_on_page)} already in DB (of {len(page_new_urls)})"}))
            
            if unknown_on_page == 0:
                consecutive_all_known_pages += 1
                state.summary["fetched"] += len(page_videos)
                state.summary["skipped"] += len(page_videos)
                if consecutive_all_known_pages >= 3:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"⚠️ 3 consecutive duplicate/empty pages — stopping run."}))
                    break
            else:
                candidates_to_persist = [v for v in page_candidates if v.get("sourceUrl") not in existing_on_page]
                candidate_slugs = [_slugify(v.get("title") or "") for v in candidates_to_persist if v.get("title")]
                existing_slugs = await check_existing_site_slugs(state.site, candidate_slugs)
                filtered_candidates = filter_duplicate_candidates(candidates_to_persist, existing_on_page, existing_slugs)
                
                if not filtered_candidates:
                    consecutive_all_known_pages += 1
                    state.summary["fetched"] += len(page_videos)
                    state.summary["skipped"] += len(page_videos)
                    if consecutive_all_known_pages >= 3:
                        await _broadcast(state, json.dumps({"event": "log", "line": f"⚠️ 3 consecutive duplicate/empty pages — stopping run."}))
                        break
                    current_page += 1
                    continue

                consecutive_all_known_pages = 0
                if filtered_candidates:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"Persisting {len(filtered_candidates)} candidate videos to database..."}))
                added_this_page, disabled_this_page = await _persist_videos(state.site, filtered_candidates)
                skipped_this_page = len(page_videos) - added_this_page

                state.summary["fetched"] += len(page_videos)
                state.summary["added"] += added_this_page
                state.summary["skipped"] += skipped_this_page

                await _broadcast(
                    state,
                    json.dumps({
                        "event": "persisted",
                        "summary": dict(state.summary),
                        "candidates": len(filtered_candidates),
                    }),
                )
                if added_this_page > 0:
                    pages_counted += 1
                    await _broadcast(state, json.dumps({"event": "log", "line": f"✨ Page {current_page}: +{added_this_page} active videos added to DB ({disabled_this_page} disabled). ({pages_counted}/{page_budget} counted pages)"}))
                else:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"Page {current_page}: 0 active videos added (filtered out as duplicates or disabled terms)."}))
            current_page += 1

    except Exception as e:
        state.error = f"Term run driver error: {e}"
        await _broadcast(state, json.dumps({"event": "error", "message": state.error}))
    finally:
        await _finalize_run(state)


async def _drive_subprocess(state: RunState) -> None:
    if state.term_type:
        await _drive_term_run(state)
        return
    try:
        start_page = state.start_page if hasattr(state, "start_page") and state.start_page is not None else await get_manual_cursor(state.site, state.source)
        current_page = max(1, start_page)
        
        await _broadcast(state, json.dumps({"event": "log", "line": f"▶ Fetching {state.source} on {state.site} starting at page {current_page} (target: {state.pages} page(s))"}))
        
        pages_counted = 0
        consecutive_all_known_pages = 0
        consecutive_duplicate_videos = 0
        total_duplicate_videos = 0
        fetched_urls = set()
        
        state.summary = {"fetched": 0, "added": 0, "skipped": 0, "errors": 0}

        MAX_SAFETY_PAGES = 500
        total_pages_fetched = 0
        
        while pages_counted < state.pages and total_pages_fetched < MAX_SAFETY_PAGES:
            await _broadcast(state, json.dumps({"event": "log", "line": f"--- Fetching Page {current_page} (Counted: {pages_counted}/{state.pages} pages, Scanned: {total_pages_fetched}) ---"}))
            try:
                page_videos, _meta = await _run_subprocess_for_page(state, current_page)
            except Exception as e:
                state.error = f"Subprocess failed on page {current_page}: {e}"
                await _broadcast(state, json.dumps({"event": "error", "message": state.error}))
                break
                
            total_pages_fetched += 1
            if not page_videos:
                await _broadcast(state, json.dumps({"event": "log", "line": f"Page {current_page} returned 0 videos. Stopping."}))
                break

            state.summary["fetched"] += len(page_videos)
                
            unique_page_videos = []
            for v in page_videos:
                url = v.get("sourceUrl")
                if url and url not in fetched_urls:
                    fetched_urls.add(url)
                    unique_page_videos.append(v)
            
            if not unique_page_videos:
                state.summary["skipped"] += len(page_videos)
                await _broadcast(state, json.dumps({"event": "log", "line": f"All videos on page {current_page} were already processed in this run."}))
                consecutive_all_known_pages += 1
                consecutive_duplicate_videos += len(page_videos)
                total_duplicate_videos += len(page_videos)
                current_page += 1
                if consecutive_all_known_pages >= 3:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"⚠️ 3 consecutive duplicate/empty pages — stopping run."}))
                    break
                if state.stop_consecutive_duplicates and consecutive_duplicate_videos >= state.stop_consecutive_duplicates:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"🛑 Reached {consecutive_duplicate_videos} consecutive duplicates (limit: {state.stop_consecutive_duplicates}) — stopping run."}))
                    break
                if state.stop_total_duplicates and total_duplicate_videos >= state.stop_total_duplicates:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"🛑 Reached {total_duplicate_videos} total duplicates (limit: {state.stop_total_duplicates}) — stopping run."}))
                    break
                continue

            urls_to_check = [v["sourceUrl"] for v in unique_page_videos if v.get("sourceUrl")]
            existing_urls = await check_existing_links(state.site, urls_to_check)
            
            new_candidates = [v for v in unique_page_videos if v.get("sourceUrl") not in existing_urls]

            if not new_candidates:
                state.summary["skipped"] += len(page_videos)
                await _broadcast(state, json.dumps({"event": "log", "line": f"Page {current_page}: all {len(unique_page_videos)} videos already in DB."}))
                consecutive_all_known_pages += 1
                consecutive_duplicate_videos += len(unique_page_videos)
                total_duplicate_videos += len(unique_page_videos)
                if consecutive_all_known_pages >= 3:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"⚠️ 3 consecutive duplicate/empty pages — stopping run."}))
                    break
                if state.stop_consecutive_duplicates and consecutive_duplicate_videos >= state.stop_consecutive_duplicates:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"🛑 Reached {consecutive_duplicate_videos} consecutive duplicates (limit: {state.stop_consecutive_duplicates}) — stopping run."}))
                    break
                if state.stop_total_duplicates and total_duplicate_videos >= state.stop_total_duplicates:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"🛑 Reached {total_duplicate_videos} total duplicates (limit: {state.stop_total_duplicates}) — stopping run."}))
                    break
            else:
                candidate_slugs = [_slugify(v.get("title") or "") for v in new_candidates if v.get("title")]
                existing_slugs = await check_existing_site_slugs(state.site, candidate_slugs)
                filtered_candidates = filter_duplicate_candidates(new_candidates, existing_urls, existing_slugs)
                
                if not filtered_candidates:
                    state.summary["skipped"] += len(page_videos)
                    await _broadcast(state, json.dumps({"event": "log", "line": f"Page {current_page}: all videos already in DB (by slug or URL)."}))
                    consecutive_all_known_pages += 1
                    consecutive_duplicate_videos += len(unique_page_videos)
                    total_duplicate_videos += len(unique_page_videos)
                    if consecutive_all_known_pages >= 3:
                        await _broadcast(state, json.dumps({"event": "log", "line": f"⚠️ 3 consecutive duplicate/empty pages — stopping run."}))
                        break
                    if state.stop_consecutive_duplicates and consecutive_duplicate_videos >= state.stop_consecutive_duplicates:
                        await _broadcast(state, json.dumps({"event": "log", "line": f"🛑 Reached {consecutive_duplicate_videos} consecutive duplicates (limit: {state.stop_consecutive_duplicates}) — stopping run."}))
                        break
                    if state.stop_total_duplicates and total_duplicate_videos >= state.stop_total_duplicates:
                        await _broadcast(state, json.dumps({"event": "log", "line": f"🛑 Reached {total_duplicate_videos} total duplicates (limit: {state.stop_total_duplicates}) — stopping run."}))
                        break
                    current_page += 1
                    continue

                consecutive_all_known_pages = 0
                consecutive_duplicate_videos = 0
                total_duplicate_videos += (len(unique_page_videos) - len(filtered_candidates))

                if filtered_candidates:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"Persisting {len(filtered_candidates)} candidate videos to database..."}))
                added_this_page, disabled_this_page = await _persist_videos(state.site, filtered_candidates)
                
                skipped_this_page = len(page_videos) - added_this_page
                state.summary["added"] += added_this_page
                state.summary["skipped"] += skipped_this_page

                await _broadcast(
                    state,
                    json.dumps({
                        "event": "persisted",
                        "summary": dict(state.summary),
                        "candidates": len(filtered_candidates),
                    }),
                )

                if added_this_page > 0:
                    pages_counted += 1
                    await _broadcast(state, json.dumps({"event": "log", "line": f"✨ Page {current_page}: +{added_this_page} active videos added to DB ({disabled_this_page} disabled). ({pages_counted}/{state.pages} counted pages)"}))
                else:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"Page {current_page}: 0 active videos added (filtered out as duplicates or disabled terms)."}))

                if state.stop_total_duplicates and total_duplicate_videos >= state.stop_total_duplicates:
                    await _broadcast(state, json.dumps({"event": "log", "line": f"🛑 Reached {total_duplicate_videos} total duplicates (limit: {state.stop_total_duplicates}) — stopping run."}))
                    break

            current_page += 1
            
        if state.advance_cursor:
            await update_manual_cursor(state.site, state.source, current_page)
            await _broadcast(state, json.dumps({"event": "log", "line": f"💾 Saved next cursor page P = {current_page} in DB settings."}))
        else:
            await _broadcast(state, json.dumps({"event": "log", "line": "💾 Manual cursor left untouched (scheduled run)."}))
        
    except Exception as e:
        state.error = f"Subprocess driver error: {e}"
        await _broadcast(state, json.dumps({"event": "error", "message": state.error}))
    finally:
        await _finalize_run(state)


async def _broadcast(state: RunState, line: str) -> None:
    for q in list(state.queues):
        try:
            q.put_nowait(line)
        except asyncio.QueueFull:
            pass


async def _finalize_run(state: RunState) -> None:
    state.finished = True
    if state.db_run_id is not None:
        pool = await get_pool()
        log_blob = {
            "error": state.error,
            "stderr_tail": state.stderr_log,
            "query": state.term_name or state.term_slug or "",
        }
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE fetch_runs
                SET finished_at = NOW(),
                    fetched = $2,
                    added = $3,
                    skipped = $4,
                    errors = $5,
                    log = $6
                WHERE id = $1
                """,
                state.db_run_id,
                state.summary.get("fetched", 0),
                state.summary.get("added", 0),
                state.summary.get("skipped", 0),
                state.summary.get("errors", 0) + (1 if state.error else 0),
                log_blob,
            )
    await _broadcast(state, json.dumps({"event": "done", "summary": dict(state.summary)}))
    await _broadcast(state, json.dumps({"event": "closed"}))


def _parse_uploaded_at(raw: object) -> Optional[datetime]:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str):
        return None
    txt = raw.strip()
    if not txt:
        return None
    if txt.endswith("Z"):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    # Accept DD.MM.YYYY as formatted on 1porn / fullvideos headlines
    m = re.match(r"^(\d{2})\.(\d{2})\.(\d{4})$", txt)
    if m:
        try:
            day, mon, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return datetime(year, mon, day, tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


# ─── persistence ──────────────────────────────────────────────────────────

async def _persist_videos(site: str, videos: list[dict]) -> tuple[int, int]:
    """
    Insert videos one at a time WITHOUT an outer transaction.
    Returns (active_added_count, disabled_skipped_count).
    """
    if not videos:
        return 0, 0
        
    pool = await get_pool()
    added = 0
    disabled_skipped = 0
    skipped_bad = 0
    duplicate_scenes = 0
    async with pool.acquire() as conn:
        validation_inputs: list[tuple[dict[str, dict], dict[str, dict], dict[str, dict], set[str]]] = []
        # One lookup for the whole batch: it reads every performer name.
        shared_name_words = await _fetch_shared_name_words(
            conn, [name for v in videos for name in (v.get("categories") or [])]
        )
        for v in videos:
            all_names = list(set((v.get("pornstars") or []) + (v.get("studios") or []) + (v.get("categories") or [])))
            pornstar_matches = await _fetch_local_term_matches(conn, "pornstars", all_names)
            studio_matches = await _fetch_local_term_matches(conn, "studios", all_names)
            category_matches = await _fetch_local_term_matches(conn, "categories", all_names)
            validation_inputs.append((pornstar_matches, studio_matches, category_matches, shared_name_words))

    tpdb_sem = asyncio.Semaphore(8)

    async def _validate_with_limit(v: dict, matches: tuple) -> None:
        async with tpdb_sem:
            await _validate_video_terms(v, *matches)

    await asyncio.gather(
        *(
            _validate_with_limit(v, matches)
            for v, matches in zip(videos, validation_inputs)
        )
    )

    async with pool.acquire() as conn:
        for v in videos:
            slug = _slugify(v.get("title") or "")
            if not slug:
                skipped_bad += 1
                continue
            # Pre-validate the NOT NULL columns before hitting Postgres.
            required = ("sourceUrl", "embedUrl", "title")
            if any(not v.get(k) for k in required):
                skipped_bad += 1
                continue
            # asyncpg's jsonb codec (db.py) encodes the dict/list directly;
            # no more json.dumps here. Kept the guard against non-serialisable
            # scrape values.
            qualities = v.get("qualities") if v.get("qualities") else None
            # Views from the scrape (may be None). Coerce to int; missing or
            # non-numeric drops to 0 so the NOT NULL DEFAULT 0 column holds.
            raw_views = v.get("views")
            try:
                views = int(raw_views) if raw_views is not None else 0
            except (TypeError, ValueError):
                views = 0
            description = v.get("description")
            if description is not None and not isinstance(description, str):
                description = str(description)

            is_video_disabled = bool(v.get("_disabled"))
            is_onlyfans = bool(v.get("isOnlyfans") or v.get("is_onlyfans"))
            uploaded_at = _parse_uploaded_at(v.get("uploadedAt") or v.get("uploaded_at"))
            try:
                upstream_likes = max(0, int(v["likes"])) if v.get("likes") is not None else 0
            except (TypeError, ValueError):
                upstream_likes = 0
            try:
                upstream_dislikes = max(0, int(v["dislikes"])) if v.get("dislikes") is not None else 0
            except (TypeError, ValueError):
                upstream_dislikes = 0

            try:
                row = await conn.fetchrow(
                    """
                    INSERT INTO videos (
                        source, source_url, embed_url, embed_type,
                        title, slug, thumbnail_url, preview_url, duration_seconds,
                        views, description, qualities, disabled_at, is_onlyfans,
                        uploaded_at, upstream_likes, upstream_dislikes
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17)
                    ON CONFLICT (source_url) DO UPDATE
                       SET updated_at = now(),
                           is_onlyfans = EXCLUDED.is_onlyfans,
                           uploaded_at = COALESCE(videos.uploaded_at, EXCLUDED.uploaded_at),
                           upstream_likes = GREATEST(videos.upstream_likes, EXCLUDED.upstream_likes),
                           upstream_dislikes = GREATEST(videos.upstream_dislikes, EXCLUDED.upstream_dislikes),
                           views = GREATEST(videos.views, EXCLUDED.views),
                           duration_seconds = COALESCE(videos.duration_seconds, EXCLUDED.duration_seconds)
                    RETURNING id, (xmax = 0) AS inserted
                    """,
                    v.get("source"),
                    v.get("sourceUrl"),
                    v.get("embedUrl"),
                    v.get("embedType", "mp4"),
                    v.get("title"),
                    slug,
                    v.get("thumbnailUrl"),
                    v.get("previewUrl"),
                    v.get("durationSeconds"),
                    views,
                    description,
                    qualities,
                    datetime.now(timezone.utc) if is_video_disabled else None,
                    is_onlyfans,
                    uploaded_at,
                    upstream_likes,
                    upstream_dislikes,
                )
            except Exception as e:
                if "videos_slug_uniq" in str(e) or "slug" in str(e).lower():
                    # Slug collision: this video already exists in `videos`.
                    # Do NOT append a uuid hex hash and force-insert a duplicate row.
                    # Look up the existing video row and reuse it.
                    row = await conn.fetchrow(
                        "SELECT id, (disabled_at IS NOT NULL) AS is_disabled, false AS inserted FROM videos WHERE slug = $1 LIMIT 1",
                        slug,
                    )
                    if not row:
                        skipped_bad += 1
                        continue
                else:
                    skipped_bad += 1
                    continue
                
            if not row:
                skipped_bad += 1
                continue
                
            video_id = int(row["id"])
            is_newly_inserted = bool(row["inserted"])
            is_site_added = False

            # Insert into video_sites across all sites so the catalog is uniformly accessible
            site_res = await conn.execute(
                """
                INSERT INTO video_sites (video_id, site)
                SELECT $1, s.site::site
                  FROM (VALUES ('fxv'), ('oneporn'), ('sexyprn')) AS s(site)
                ON CONFLICT (video_id, site) DO NOTHING
                """,
                video_id,
            )
            if site_res and "INSERT 0 " in str(site_res) and not str(site_res).endswith(" 0"):
                is_site_added = True

            if is_newly_inserted or is_site_added:
                if not is_video_disabled and not bool(row.get("is_disabled")):
                    added += 1
                else:
                    disabled_skipped += 1
            
            # TPDB enrichment is now done concurrently before this loop
            
            try:
                await _attach_terms(conn, int(row["id"]), v)
            except Exception:
                # Term attachment failure shouldn't roll back the video.
                pass

            # Followers of this video's pornstars/studios hear about new videos.
            if is_newly_inserted and not is_video_disabled and not bool(row.get("is_disabled")):
                try:
                    from .follows import notify_followers

                    await notify_followers(conn, video_id)
                except Exception:
                    import logging

                    logging.getLogger(__name__).warning("promking: follow notifications failed for video %s", video_id, exc_info=True)

            # Persist raw TPDB scene linked to this video
            scene = v.get("_scene")
            if scene:
                try:
                    import json as _json
                    tpdb_id = str(scene.get("id") or "")
                    if tpdb_id:
                        # A scene belongs to one video. When it is already linked to another active video, this
                        # import is a duplicate that got past the slug check: the link stays where it is and the
                        # pair is logged for merging (POST /videos/batch/merge). A link to a disabled (merged-away)
                        # or deleted video moves to this one.
                        linked_to = await conn.fetchval(
                            """
                            INSERT INTO vault_raggae_scenes (tpdb_id, title, video_id, data)
                            VALUES ($1, $2, $3, $4)
                            ON CONFLICT (tpdb_id) DO UPDATE
                              SET data = EXCLUDED.data,
                                  title = EXCLUDED.title,
                                  video_id = CASE
                                      WHEN vault_raggae_scenes.video_id IS NULL
                                        OR NOT EXISTS (SELECT 1 FROM videos o WHERE o.id = vault_raggae_scenes.video_id
                                                          AND o.disabled_at IS NULL)
                                      THEN EXCLUDED.video_id
                                      ELSE vault_raggae_scenes.video_id END
                            RETURNING video_id
                            """,
                            tpdb_id,
                            v.get("title", ""),
                            video_id,
                            _json.dumps(scene),
                        )
                        if linked_to is not None and int(linked_to) != video_id:
                            duplicate_scenes += 1
                            import logging as _log
                            _log.getLogger(__name__).warning(
                                "duplicate import: video %d matches scene %s already linked to video %d",
                                video_id, tpdb_id, int(linked_to))
                except Exception as e:
                    import logging as _log
                    _log.getLogger(__name__).warning("Failed to persist TPDB scene for video %d: %s", video_id, e)

            # If this is an OnlyFans video, asynchronously process and generate its media assets
            if is_onlyfans:
                try:
                    from .media import process_onlyfans_media
                    asyncio.create_task(process_onlyfans_media(video_id, v, pool=pool))
                except Exception as media_err:
                    import logging as _log
                    _log.getLogger(__name__).warning("Failed to schedule OnlyFans media processing for %d: %s", video_id, media_err)
    if skipped_bad or duplicate_scenes:
        # Surface to logs so the operator can audit dropped rows and duplicate imports.
        import logging
        logging.getLogger(__name__).info(
            "promking: persisted %d videos, skipped %d (validation/dup/error), %d duplicate scene imports",
            added, skipped_bad, duplicate_scenes,
        )
    return added, disabled_skipped


async def _attach_terms(conn, video_id: int, v: dict) -> None:
    for kind, table, join, term_column in (
        ("pornstars", "pornstars", "video_pornstars", "pornstar_id"),
        ("studios", "studios", "video_studios", "studio_id"),
        ("categories", "categories", "video_categories", "category_id"),
    ):
        names = [str(n).strip() for n in (v.get(kind) or []) if str(n).strip()]
        for name in names:
            slug = _slugify(name)
            if not slug:
                continue
            term = await conn.fetchrow(
                f"""
                SELECT COALESCE(primary_term.id, {table}.id) AS id,
                       COALESCE(primary_term.undesirable, {table}.undesirable, false) AS undesirable
                  FROM {table}
                  LEFT JOIN {table} AS primary_term
                    ON primary_term.id = {table}.merged_into_id
                   AND primary_term.deleted_at IS NULL
                 WHERE ({table}.slug = $1 OR lower({table}.name) = lower($2))
                   AND ({table}.deleted_at IS NULL OR primary_term.id IS NOT NULL)
                 ORDER BY ({table}.deleted_at IS NULL) DESC
                 LIMIT 1
                """,
                slug,
                name,
            )
            if term and term.get("undesirable"):
                continue
            if not term:
                term = await conn.fetchrow(
                    f"""
                    INSERT INTO {table} (name, slug)
                    VALUES ($1, $2)
                    ON CONFLICT (slug) DO UPDATE
                       SET name = EXCLUDED.name
                     WHERE {table}.deleted_at IS NULL
                    RETURNING id, undesirable
                    """,
                    name,
                    slug,
                )
            if not term or term.get("undesirable"):
                continue
            await conn.execute(
                f"INSERT INTO {join} (video_id, {term_column})"
                " VALUES ($1, $2) ON CONFLICT DO NOTHING",
                video_id,
                int(term["id"]),
            )


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(value: str) -> str:
    if not value:
        return ""
    normalised = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    normalised = normalised.lower()
    normalised = _SLUG_RE.sub("-", normalised).strip("-")
    return normalised[:200]
