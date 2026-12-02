"""Tailnet-only request guard and optional viewer JWT extraction."""

from __future__ import annotations

import ipaddress
import os
from typing import Optional

from fastapi import HTTPException, Request

from api.config import _tailscale_networks, _trusted_proxy_networks

# Greencloud edge nginx host on tailnet (allowed to forward X-Real-IP / X-Forwarded-For)
_EXTRA_TRUSTED = [
    ipaddress.ip_network(c.strip(), strict=False)
    for c in os.environ.get("PROMKING_TRUSTED_PROXIES", "100.73.93.84/32").split(",")
    if c.strip()
]


def _clean_ip(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip()
    if s.startswith("["):
        end = s.find("]")
        if end != -1:
            s = s[1:end]
    elif s.count(":") == 1 and s.split(":")[1].isdigit():
        s = s.split(":")[0]
    if s.lower().startswith("::ffff:"):
        s = s[7:]
        if ":" in s and s.rsplit(":", 1)[1].isdigit():
            s = s.rsplit(":", 1)[0]
    return s


def _is_trusted_proxy(peer_ip: str) -> bool:
    if not peer_ip:
        return False
    try:
        addr = ipaddress.ip_address(_clean_ip(peer_ip))
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    return any(addr in net for net in (*_trusted_proxy_networks, *_EXTRA_TRUSTED))


def resolve_client_ip(request: Request) -> str:
    """Resolve the true client IP, trusting forwarded headers only from trusted proxies."""
    peer = request.client.host if request.client else ""
    if _is_trusted_proxy(peer):
        real_ip = request.headers.get("x-real-ip")
        if real_ip:
            return _clean_ip(real_ip)
        xff = request.headers.get("x-forwarded-for")
        if xff:
            first = xff.split(",")[0].strip()
            if first:
                return _clean_ip(first)
    return _clean_ip(peer)


def is_tailnet_ip(ip_str: str) -> bool:
    cleaned = _clean_ip(ip_str)
    if not cleaned:
        return False
    if cleaned == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    return any(addr in net for net in _tailscale_networks)


async def require_tailnet(request: Request) -> str:
    """Strict tailnet-only guard; returns 404 to non-tailnet callers."""
    client_ip = resolve_client_ip(request)
    if not is_tailnet_ip(client_ip):
        raise HTTPException(status_code=404, detail="Not found")
    return client_ip


def optional_viewer_id(request: Request) -> Optional[int]:
    """Extract viewer user_id from Bearer JWT if present and valid."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        return None
    token = auth_header[7:].strip()
    if not token:
        return None
    try:
        from jose import jwt
        from api.auth import JWT_AUDIENCE, JWT_ISSUER, JWT_SECRET

        payload = jwt.decode(
            token,
            JWT_SECRET,
            algorithms=["HS256"],
            audience=JWT_AUDIENCE,
            issuer=JWT_ISSUER,
        )
        uid = payload.get("uid")
        return int(uid) if uid is not None else None
    except Exception:
        return None
