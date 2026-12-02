"""Tailnet-only AI router (/api/promking/ai/*): semantic search, face recognition, taste profiles."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from . import raggae_client
from .faces import router as faces_router
from .semantic import router as semantic_router
from .tailnet import require_tailnet
from .taste import router as taste_router

router = APIRouter(prefix="/ai", tags=["promking:ai"])
router.include_router(faces_router)
router.include_router(semantic_router)
router.include_router(taste_router)


@router.get("/status")
async def ai_status(_ip: str = Depends(require_tailnet)):
    raggae_online = False
    indexed_videos = 0
    if not raggae_client.is_circuit_open():
        try:
            st, data = await raggae_client.get_json("/v1/promking/status", timeout=3.0)
            if st == 200 and isinstance(data, dict):
                raggae_online = True
                indexed_videos = int(data.get("indexed_count") or 0)
        except raggae_client.RaggaeOfflineError:
            raggae_online = False
    return {
        "tailnet": True,
        "raggae_online": raggae_online,
        "indexed_videos": indexed_videos,
        "face_gallery": "gallery",
    }


__all__ = ["router"]
