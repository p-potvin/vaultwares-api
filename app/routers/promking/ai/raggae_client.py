"""Async HTTP client for vault-raggae (100.71.101.21:8750) with a 30s circuit breaker."""

from __future__ import annotations

import os
import time
from typing import Any, Optional

import httpx

CATALOG_BASE = os.environ.get("PROMKING_CATALOG_URL", "http://100.71.101.21:8750").rstrip("/")
CIRCUIT_COOLDOWN_S = 30.0

_circuit_open_until: float = 0.0


class RaggaeOfflineError(RuntimeError):
    """Raised when vault-raggae is unreachable or circuit breaker is open."""


def is_circuit_open() -> bool:
    return time.monotonic() < _circuit_open_until


def reset_circuit() -> None:
    global _circuit_open_until
    _circuit_open_until = 0.0


def _trip_circuit() -> None:
    global _circuit_open_until
    _circuit_open_until = time.monotonic() + CIRCUIT_COOLDOWN_S


async def _request(
    method: str,
    path: str,
    *,
    params: Optional[dict[str, Any]] = None,
    json_body: Optional[dict[str, Any]] = None,
    content: Optional[bytes] = None,
    content_type: Optional[str] = None,
    timeout: float = 15.0,
    trip_on_timeout: bool = False,
) -> tuple[int, Any]:
    if is_circuit_open():
        raise RaggaeOfflineError("vault-raggae circuit breaker is open")
    url = f"{CATALOG_BASE}{path}"
    headers = {"X-VW-Project": "promking"}
    if content_type:
        headers["Content-Type"] = content_type
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.request(
                method,
                url,
                params=params,
                json=json_body,
                content=content,
                headers=headers,
            )
    except (httpx.ConnectError, httpx.NetworkError, OSError) as exc:
        _trip_circuit()
        raise RaggaeOfflineError(str(exc)) from exc
    except httpx.TimeoutException as exc:
        if trip_on_timeout:
            _trip_circuit()
        raise RaggaeOfflineError(str(exc)) from exc

    if resp.status_code >= 500:
        return resp.status_code, None
    try:
        data = resp.json()
    except Exception:
        data = None
    return resp.status_code, data


async def get_json(path: str, params: Optional[dict[str, Any]] = None, timeout: float = 12.0) -> tuple[int, Any]:
    return await _request("GET", path, params=params, timeout=timeout)


async def post_json(path: str, payload: dict[str, Any], timeout: float = 15.0) -> tuple[int, Any]:
    return await _request("POST", path, json_body=payload, timeout=timeout)


async def post_bytes(
    path: str,
    data: bytes,
    content_type: str,
    params: Optional[dict[str, Any]] = None,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    return await _request(
        "POST",
        path,
        params=params,
        content=data,
        content_type=content_type,
        timeout=timeout,
        trip_on_timeout=False,
    )


async def get_raw(path: str, params: Optional[dict[str, Any]] = None, timeout: float = 10.0) -> tuple[int, bytes, str]:
    """GET returning the body bytes and content type (pictures). Does not trip the breaker on 4xx."""
    if is_circuit_open():
        raise RaggaeOfflineError("vault-raggae circuit breaker is open")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"{CATALOG_BASE}{path}", params=params, headers={"X-VW-Project": "promking"})
    except (httpx.ConnectError, httpx.NetworkError, OSError) as exc:
        _trip_circuit()
        raise RaggaeOfflineError(str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise RaggaeOfflineError(str(exc)) from exc
    return resp.status_code, resp.content, resp.headers.get("content-type", "application/octet-stream")
