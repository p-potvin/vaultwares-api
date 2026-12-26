"""The Evolution Timeline's data. Clopeux-Desktop builds it every day and sends it whole; pages read it in parts."""

import json
import os
import re
from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from app.routers.telemetry.input import _check_ingest_auth

router = APIRouter(prefix="/monitor/timeline", tags=["monitor"])

MAX_BYTES = 20 * 1024 * 1024
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _root() -> Path:
    return Path(os.environ.get("VW_TIMELINE_ROOT", "/var/lib/vaultwares-api/timeline"))


def _write(path: Path, payload: Any) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


@router.put("", include_in_schema=False)
async def store_timeline(request: Request) -> Dict[str, Any]:
    _check_ingest_auth(request)
    body = await request.body()
    if len(body) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="timeline too large")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid timeline json") from exc
    if not isinstance(payload, dict) or not payload.get("days"):
        raise HTTPException(status_code=400, detail="a timeline needs its days")
    spools = payload.pop("spoolDetailsByDate", None) or {}
    if not isinstance(spools, dict) or not all(_DAY.fullmatch(day) for day in spools):
        raise HTTPException(status_code=400, detail="spools must be listed by day")

    folder = _root() / "spools"
    folder.mkdir(parents=True, exist_ok=True)
    for day, minutes in spools.items():
        _write(folder / f"{day}.json", minutes)
    _write(_root() / "timeline.json", payload)
    return {"status": "stored", "days": len(payload["days"]), "spool_days": len(spools)}


@router.get("")
async def read_timeline() -> FileResponse:
    """Everything but the minute by minute records."""
    path = _root() / "timeline.json"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="no timeline stored yet")
    return FileResponse(path, media_type="application/json", headers={"Cache-Control": "no-cache"})


@router.get("/spools/{day}")
async def read_spools(day: str) -> Any:
    """One day's minute by minute records; an empty list when nothing was recorded."""
    if not _DAY.fullmatch(day):
        raise HTTPException(status_code=400, detail="day must look like 2026-12-26")
    path = _root() / "spools" / f"{day}.json"
    if not path.is_file():
        return []
    return FileResponse(path, media_type="application/json", headers={"Cache-Control": "no-cache"})
