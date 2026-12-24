"""
Prom-King router — mounts /api/promking/* under the FastAPI auth-bridge.

Sub-routes:
  /videos             — read + write video rows in the `promking` Postgres DB
  /videos/batch/predicted-categories — vision lab write-back (predicted tags, kept apart from human tags)
  /taxonomies/{kind}  — pornstars / studios / categories CRUD
  /fetcher/run        — POST: spawn shared-tube fetcher CLI as a subprocess
  /fetcher/stream/{id}— GET (SSE): relay NDJSON from the running subprocess
  /fetcher/runs       — GET: recent fetch_runs rows
  /settings/{site}    — GET/PUT: per-site JSONB settings
  /stats              — GET: videos per source / fetch-run history / dedupe ratio
  /viewers/me/*       — tube /account tabs: library, history, stats, broaden shelf
  /short-links        — homepage "Feeling Lucky"/"Pick For Me" exe.io/cuty.io links + stats

Schema is owned by `Prom-King/shared-tube/shared/src/db/schema.ts` (Drizzle).
This router treats the DB as a query target, not a model authority.

  /fetcher/run        — POST: spawn shared-tube fetcher CLI as a subprocess
  /fetcher/stream/{id}— GET (SSE): relay NDJSON from the running subprocess
  /fetcher/runs       — GET: recent fetch_runs rows
  /settings/{site}    — GET/PUT: per-site JSONB settings
  /stats              — GET: videos per source / fetch-run history / dedupe ratio

Schema is owned by `Prom-King/shared-tube/shared/src/db/schema.ts` (Drizzle).
This router treats the DB as a query target, not a model authority.

See:
  vaultwares-docs/docs-content/adr/0001-shared-tube-rebuild.mdx
  Prom-King/shared-tube/docs/router-integration.md
"""
from fastapi import APIRouter

from .videos import router as videos_router
from .predicted_tags import router as predicted_tags_router
from .taxonomies import router as taxonomies_router
from .fetcher import router as fetcher_router
from .settings_routes import router as settings_router
from .stats import router as stats_router
from .query import router as query_router
from .link_sharing import router as link_sharing_router
from .auth import router as auth_router
from .rebuild import router as rebuild_router
from .viewers import router as viewers_router
from .viewer_profile import router as viewer_profile_router
from .follows import router as follows_router
from .broaden import router as broaden_router
from .tpdb import router as tpdb_router
from .analytics import router as analytics_router
from .contact import router as contact_router
from .search import router as search_router
from .media import router as media_router
from .short_links import router as short_links_router
from .ai import router as ai_router

router = APIRouter(prefix="/api/promking", tags=["promking"])
router.include_router(videos_router)
router.include_router(predicted_tags_router)
router.include_router(taxonomies_router)
router.include_router(fetcher_router)
router.include_router(settings_router)
router.include_router(stats_router)
router.include_router(query_router)
router.include_router(link_sharing_router)
router.include_router(auth_router)
router.include_router(rebuild_router)
router.include_router(viewers_router)
router.include_router(viewer_profile_router)
router.include_router(follows_router)
router.include_router(broaden_router)
router.include_router(tpdb_router)
router.include_router(analytics_router)
router.include_router(contact_router)
router.include_router(search_router)
router.include_router(media_router)
router.include_router(short_links_router)
router.include_router(ai_router)

__all__ = ["router"]
