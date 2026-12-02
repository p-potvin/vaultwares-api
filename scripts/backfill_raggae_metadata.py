"""One-time / resumable extended metadata backfill from local vw-scenes.db into promking Postgres.

Reads vw-scenes.db in read-only mode and populates missing:
  - videos.description & videos.uploaded_at (high-confidence title + studio/performer match)
  - pornstars.description (synthesized natural bio from country, birthdate, ethnicity, aliases, scenes)
  - studios.description (network & cataloged scene count)

Usage:
  python scripts/backfill_raggae_metadata.py --pg-dsn "postgresql://..." --dry-run
  python scripts/backfill_raggae_metadata.py --pg-dsn "postgresql://..."
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
from pathlib import Path

import asyncpg

DEFAULT_SCENES_DB = r"G:\Catalogs\vw-scenes.db"
BATCH_SIZE = 500


def norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _parse_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        if not isinstance(val, list):
            return []
        out: list[str] = []
        for item in val:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
                out.append(item["name"].strip())
        return out
    except Exception:
        return []


def build_performer_bio(
    name: str,
    country: str | None,
    birthdate: str | None,
    ethnicity: str | None,
    aliases: list[str],
    scenes: int,
) -> str | None:
    facts: list[str] = []
    if country and country.strip():
        facts.append(f"from {country.strip()}")
    if birthdate and re.match(r"^\d{4}", birthdate.strip()):
        facts.append(f"born {birthdate.strip()[:4]}")
    if ethnicity and ethnicity.strip():
        facts.append(f"{ethnicity.strip().lower()} ethnicity")
    if not facts and scenes < 5 and not aliases:
        return None

    intro = f"{name} is an adult performer"
    if facts:
        intro += f" ({', '.join(facts)})"
    if scenes > 0:
        intro += f" with {scenes:,} cataloged scenes"
    intro += "."

    clean_aliases = [a for a in aliases if norm(a) != norm(name)][:4]
    if clean_aliases:
        intro += f" Also credited as {', '.join(clean_aliases)}."
    return intro


def build_studio_bio(name: str, parent_name: str | None, scenes: int) -> str | None:
    if not parent_name and scenes < 3:
        return None
    parts = [name]
    if parent_name and norm(parent_name) != norm(name):
        pname = parent_name.strip()
        suffix = "" if pname.lower().endswith("network") else " network"
        parts.append(f"is part of the {pname}{suffix}")
    else:
        parts.append("is an adult production studio")
    if scenes > 0:
        unit = "scene" if scenes == 1 else "scenes"
        parts.append(f"with {scenes:,} cataloged {unit}")
    return " ".join(parts) + "."


async def run_backfill(pg_dsn: str, scenes_db: str, dry_run: bool) -> None:
    db_path = Path(scenes_db)
    if not db_path.is_file():
        raise FileNotFoundError(f"Scenes SQLite DB not found: {db_path}")

    sq = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    sq.row_factory = sqlite3.Row

    pool = await asyncpg.create_pool(dsn=pg_dsn, min_size=1, max_size=4)
    try:
        async with pool.acquire() as conn:
            # --- 1. Videos missing description or uploaded_at ---
            v_rows = await conn.fetch(
                """
                SELECT v.id,
                       v.title,
                       (v.description IS NULL OR TRIM(v.description) = '') AS needs_desc,
                       (v.uploaded_at IS NULL) AS needs_date,
                       COALESCE(
                         (SELECT array_agg(LOWER(s.name)) FROM video_studios vs JOIN studios s ON s.id = vs.studio_id WHERE vs.video_id = v.id),
                         ARRAY[]::text[]
                       ) AS studios,
                       COALESCE(
                         (SELECT array_agg(LOWER(p.name)) FROM video_pornstars vp JOIN pornstars p ON p.id = vp.pornstar_id WHERE vp.video_id = v.id),
                         ARRAY[]::text[]
                       ) AS performers
                FROM videos v
                WHERE v.disabled_at IS NULL
                  AND v.is_onlyfans = false
                  AND ((v.description IS NULL OR TRIM(v.description) = '') OR v.uploaded_at IS NULL)
                """
            )
            by_norm_title: dict[str, list[dict]] = {}
            for r in v_rows:
                nt = norm(r["title"])
                if len(nt) < 6:
                    continue
                by_norm_title.setdefault(nt, []).append(
                    {
                        "id": r["id"],
                        "title": r["title"],
                        "needs_desc": bool(r["needs_desc"]),
                        "needs_date": bool(r["needs_date"]),
                        "studios": {norm(s) for s in (r["studios"] or []) if s},
                        "performers": {norm(p) for p in (r["performers"] or []) if p},
                    }
                )
            print(f"[videos] {len(v_rows):,} videos need description or date ({len(by_norm_title):,} distinct normalized titles)")

            video_updates: dict[int, tuple[str | None, str | None, str]] = {}
            cur = sq.execute(
                """
                SELECT title, studio_name, date, details, performers
                FROM scenes
                WHERE title IS NOT NULL
                  AND ((details IS NOT NULL AND TRIM(details) <> '') OR (date IS NOT NULL AND date <> ''))
                """
            )
            for row in cur:
                nt = norm(row["title"])
                candidates = by_norm_title.get(nt)
                if not candidates:
                    continue
                s_studio = norm(row["studio_name"])
                s_perfs = {norm(p) for p in _parse_json_list(row["performers"])}
                details = (row["details"] or "").strip() or None
                date_str = (row["date"] or "").strip()
                valid_date = date_str if re.match(r"^\d{4}-\d{2}-\d{2}$", date_str) else None
                if not details and not valid_date:
                    continue

                for cand in candidates:
                    studio_hit = bool(s_studio and cand["studios"] and any(s_studio in cs or cs in s_studio for cs in cand["studios"]))
                    perf_hit = bool(s_perfs and cand["performers"] and (s_perfs & cand["performers"]))
                    confident = studio_hit or perf_hit or len(nt) >= 18
                    if not confident:
                        continue
                    prev = video_updates.get(cand["id"])
                    new_desc = (details if cand["needs_desc"] else None) or (prev[0] if prev else None)
                    new_date = (valid_date if cand["needs_date"] else None) or (prev[1] if prev else None)
                    if new_desc or new_date:
                        video_updates[cand["id"]] = (new_desc, new_date, cand["title"])

            print(f"[videos] Matched {len(video_updates):,} videos with high confidence")
            if dry_run:
                for vid, (d, dt, t) in list(video_updates.items())[:5]:
                    print(f"  sample video #{vid} '{t}': date={dt}, desc_len={len(d or '')}")
            else:
                items = list(video_updates.items())
                for i in range(0, len(items), BATCH_SIZE):
                    batch = items[i : i + BATCH_SIZE]
                    await conn.executemany(
                        """
                        UPDATE videos
                        SET description = CASE WHEN (description IS NULL OR TRIM(description) = '') AND $2::text IS NOT NULL THEN $2::text ELSE description END,
                            uploaded_at = COALESCE(uploaded_at, CASE WHEN $3::text IS NOT NULL THEN ($3::text)::timestamptz ELSE NULL END),
                            updated_at = now()
                        WHERE id = $1
                        """,
                        [(vid, d, dt) for vid, (d, dt, _) in batch],
                    )
                print(f"[videos] Updated {len(items):,} rows in Postgres")

            # --- 2. Pornstars missing description ---
            ps_rows = await conn.fetch(
                """
                SELECT id, name
                FROM pornstars
                WHERE deleted_at IS NULL
                  AND disabled = false
                  AND undesirable = false
                  AND (description IS NULL OR TRIM(description) = '')
                """
            )
            ps_by_norm: dict[str, list[tuple[int, str]]] = {}
            for r in ps_rows:
                ps_by_norm.setdefault(norm(r["name"]), []).append((r["id"], r["name"]))

            best_perf: dict[str, tuple[int, str]] = {}
            cur_p = sq.execute(
                """
                SELECT p.name, p.country, p.birthdate, p.ethnicity, p.aliases, COALESCE(ps.scenes, 0) AS scenes
                FROM performers p
                LEFT JOIN performer_scenes ps ON ps.source = p.source AND ps.id = p.id
                WHERE p.name IS NOT NULL
                """
            )
            for row in cur_p:
                np = norm(row["name"])
                if np not in ps_by_norm:
                    continue
                bio = build_performer_bio(
                    ps_by_norm[np][0][1],
                    row["country"],
                    row["birthdate"],
                    row["ethnicity"],
                    _parse_json_list(row["aliases"]),
                    int(row["scenes"] or 0),
                )
                if not bio:
                    continue
                score = int(row["scenes"] or 0) * 10 + len(bio)
                prev = best_perf.get(np)
                if not prev or score > prev[0]:
                    best_perf[np] = (score, bio)

            ps_updates = [(pid, best_perf[np][1]) for np, pids in ps_by_norm.items() if np in best_perf for pid, _ in pids]
            print(f"[pornstars] {len(ps_rows):,} missing bio -> matched {len(ps_updates):,}")
            if dry_run:
                for pid, bio in ps_updates[:5]:
                    print(f"  sample pornstar #{pid}: {bio}")
            else:
                for i in range(0, len(ps_updates), BATCH_SIZE):
                    await conn.executemany(
                        "UPDATE pornstars SET description = $2 WHERE id = $1 AND (description IS NULL OR TRIM(description) = '')",
                        ps_updates[i : i + BATCH_SIZE],
                    )
                print(f"[pornstars] Updated {len(ps_updates):,} rows in Postgres")

            # --- 3. Studios missing description ---
            st_rows = await conn.fetch(
                """
                SELECT id, name
                FROM studios
                WHERE deleted_at IS NULL
                  AND disabled = false
                  AND undesirable = false
                  AND (description IS NULL OR TRIM(description) = '')
                """
            )
            st_by_norm: dict[str, list[tuple[int, str]]] = {}
            for r in st_rows:
                st_by_norm.setdefault(norm(r["name"]), []).append((r["id"], r["name"]))

            best_studio: dict[str, tuple[int, str]] = {}
            cur_s = sq.execute(
                """
                SELECT s.name, s.parent_name, COALESCE(srs.scenes, 0) AS scenes
                FROM studios s
                LEFT JOIN studio_record_scenes srs ON srs.source = s.source AND srs.id = s.id
                WHERE s.name IS NOT NULL
                """
            )
            for row in cur_s:
                ns = norm(row["name"])
                if ns not in st_by_norm:
                    continue
                bio = build_studio_bio(st_by_norm[ns][0][1], row["parent_name"], int(row["scenes"] or 0))
                if not bio:
                    continue
                score = int(row["scenes"] or 0) * 10 + len(bio)
                prev = best_studio.get(ns)
                if not prev or score > prev[0]:
                    best_studio[ns] = (score, bio)

            st_updates = [(sid, best_studio[ns][1]) for ns, sids in st_by_norm.items() if ns in best_studio for sid, _ in sids]
            print(f"[studios] {len(st_rows):,} missing bio -> matched {len(st_updates):,}")
            if dry_run:
                for sid, bio in st_updates[:5]:
                    print(f"  sample studio #{sid}: {bio}")
            else:
                for i in range(0, len(st_updates), BATCH_SIZE):
                    await conn.executemany(
                        "UPDATE studios SET description = $2 WHERE id = $1 AND (description IS NULL OR TRIM(description) = '')",
                        st_updates[i : i + BATCH_SIZE],
                    )
                print(f"[studios] Updated {len(st_updates):,} rows in Postgres")
    finally:
        sq.close()
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill Prom-King metadata from vw-scenes.db")
    parser.add_argument("--pg-dsn", default=os.environ.get("PROMKING_DATABASE_URL", ""), help="Postgres DSN")
    parser.add_argument("--scenes-db", default=DEFAULT_SCENES_DB, help="Path to vw-scenes.db")
    parser.add_argument("--dry-run", action="store_true", help="Print match counts and samples without writing")
    args = parser.parse_args()
    if not args.pg_dsn:
        raise SystemExit("Provide --pg-dsn or set PROMKING_DATABASE_URL")
    asyncio.run(run_backfill(args.pg_dsn, args.scenes_db, args.dry_run))


if __name__ == "__main__":
    main()
