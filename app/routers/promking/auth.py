from __future__ import annotations
import asyncio
import json
import re
from datetime import datetime
from typing import Any, Optional, List
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from jose import jwt, JWTError

from api.auth import pwd_context, _create_access_token
from api.config import JWT_SECRET, JWT_AUDIENCE, JWT_ISSUER
from .db import get_pool

router = APIRouter(prefix="/auth", tags=["promking:auth"])

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}$")
# Usernames never contain "@", so an identifier with one is always an email.
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,31}$")
MIN_PASSWORD_LENGTH = 8

# Viewer sessions: 30 days by default, 180 days with "Remember me".
SESSION_TTL_S = 30 * 86400
REMEMBER_TTL_S = 180 * 86400


def session_ttl(remember: bool) -> int:
    return REMEMBER_TTL_S if remember else SESSION_TTL_S


def refreshed_ttl(presented_ttl: Optional[int]) -> int:
    """Keep a refreshed token on the window it was issued with.

    A token issued for longer than the default session was a "Remember me"
    login, so it is refreshed for 180 days; anything else (including the old
    4-hour and 24-hour tokens) moves onto the 30-day window.
    """
    if presented_ttl is not None and presented_ttl > SESSION_TTL_S:
        return REMEMBER_TTL_S
    return SESSION_TTL_S


def normalize_identifier(raw: str) -> str:
    return (raw or "").strip().lower()


def validate_username(raw: str) -> str:
    name = (raw or "").strip()
    if not USERNAME_RE.match(name):
        raise HTTPException(
            status_code=400,
            detail="Usernames are 3 to 32 characters: letters, numbers, dot, dash or underscore.",
        )
    return name


# `users.username` (shared-tube drizzle 0018) is also created here on first use,
# so this deploy does not wait on a separate migration step against prod.
_USER_SCHEMA = """
ALTER TABLE users ADD COLUMN IF NOT EXISTS username text;
CREATE UNIQUE INDEX IF NOT EXISTS users_username_lower_uniq
    ON users (lower(username)) WHERE username IS NOT NULL;
"""
_user_schema_ready = False
_user_schema_lock = asyncio.Lock()


async def ensure_user_schema(conn) -> None:
    global _user_schema_ready
    if _user_schema_ready:
        return
    async with _user_schema_lock:
        if not _user_schema_ready:
            await conn.execute(_USER_SCHEMA)
            _user_schema_ready = True


class PromKingLoginRequest(BaseModel):
    # `identifier` is an email or a username. `email` is the field older
    # clients send; it is accepted as the identifier.
    identifier: Optional[str] = None
    email: Optional[str] = None
    password: str
    remember: bool = False

class PromKingLoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = SESSION_TTL_S

class PromKingRegisterRequest(BaseModel):
    email: str
    password: str
    username: Optional[str] = None
    remember: bool = False

class PromKingRegisterResponse(BaseModel):
    email: str
    access_token: str
    token_type: str = "bearer"
    expires_in: int = SESSION_TTL_S

class PromKingMeResponse(BaseModel):
    id: int
    email: str
    username: Optional[str] = None
    role: str
    # Added 2026-07-14 for the /account "member since" line. Optional so a token
    # minted against a pre-migration row can't 500 the profile screen.
    created_at: Optional[datetime] = None
    preferences: dict = Field(default_factory=dict)
    token: Optional[str] = None
    expires_in: Optional[int] = None

class PromKingPreferencesUpdateRequest(BaseModel):
    preferences: dict

class PromKingAccountUpdateRequest(BaseModel):
    # Omitted field = unchanged. An empty username clears it.
    username: Optional[str] = None
    email: Optional[str] = None
    new_password: Optional[str] = None
    # Required to change the email or the password, not the username.
    current_password: Optional[str] = None

class PromKingFavoriteRequest(BaseModel):
    wallpaper_id: str

class PromKingFavoritesResponse(BaseModel):
    favorites: List[str]

from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
bearer_scheme = HTTPBearer(auto_error=False)

async def get_current_promking_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme)
) -> dict:
    if not credentials:
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = credentials.credentials
    try:
        payload = jwt.decode(
            token,
            JWT_SECRET,
            algorithms=["HS256"],
            audience=JWT_AUDIENCE,
            issuer=JWT_ISSUER,
        )
    except JWTError:
        raise HTTPException(status_code=401, detail="Unauthorized")
        
    user_id = payload.get("uid")
    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_user_schema(conn)
        row = await conn.fetchrow(
            "SELECT id, email, username, role, created_at, disabled_at, preferences FROM users WHERE id = $1",
            user_id,
        )
    if not row:
        raise HTTPException(status_code=401, detail="Unauthorized")
    # Tokens outlive a disable, so re-check on every request rather than trusting
    # the JWT. 403 (not 401) so the client clears the session instead of looping
    # on a re-login that would only fail again.
    if row["disabled_at"] is not None:
        raise HTTPException(status_code=403, detail="This account has been disabled.")
    user = dict(row)
    iat, exp = payload.get("iat"), payload.get("exp")
    user["_token_ttl"] = int(exp) - int(iat) if isinstance(iat, int) and isinstance(exp, int) else None
    return user

@router.post("/register", response_model=PromKingRegisterResponse)
async def register(payload: PromKingRegisterRequest):
    email = payload.email.strip().lower()
    password = payload.password
    username = validate_username(payload.username) if (payload.username or "").strip() else None

    if not EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Invalid email format")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters long")

    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_user_schema(conn)
        existing = await conn.fetchrow("SELECT id FROM users WHERE lower(email) = $1", email)
        if existing:
            raise HTTPException(status_code=409, detail="Email already registered")
        if username:
            taken = await conn.fetchval(
                "SELECT 1 FROM users WHERE lower(username) = $1 OR lower(email) = $1",
                username.lower(),
            )
            if taken:
                raise HTTPException(status_code=409, detail="That username is taken.")

        hashed = pwd_context.hash(password)
        user_id = await conn.fetchval(
            "INSERT INTO users (email, password_hash, role, username) VALUES ($1, $2, 'viewer', $3) RETURNING id",
            email, hashed, username,
        )

    ttl = session_ttl(payload.remember)
    token = _create_access_token(user_id, email, False, ttl_override=ttl)
    return PromKingRegisterResponse(email=email, access_token=token, expires_in=ttl)

@router.post("/login", response_model=PromKingLoginResponse)
async def login(payload: PromKingLoginRequest):
    ident = normalize_identifier(payload.identifier or payload.email or "")
    password = payload.password
    if not ident:
        raise HTTPException(status_code=400, detail="Enter your email or username")

    pool = await get_pool()
    async with pool.acquire() as conn:
        await ensure_user_schema(conn)
        # An exact email match wins over a username that happens to equal it
        # (legacy accounts like the operator's carry a bare name as "email").
        user = await conn.fetchrow(
            """
            SELECT id, email, password_hash, role, disabled_at
              FROM users
             WHERE lower(email) = $1 OR lower(username) = $1
             ORDER BY (lower(email) = $1) DESC
             LIMIT 1
            """,
            ident,
        )
        if not user:
            pwd_context.dummy_verify()
            raise HTTPException(status_code=401, detail="Invalid email/username or password")

        if not pwd_context.verify(password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Invalid email/username or password")

    # Checked only after the password verifies: telling an anonymous caller that
    # an address is disabled would confirm the account exists.
    if user["disabled_at"] is not None:
        raise HTTPException(status_code=403, detail="This account has been disabled.")

    is_admin = user["role"] == "admin"
    ttl = session_ttl(payload.remember)
    token = _create_access_token(user["id"], user["email"], is_admin, ttl_override=ttl)
    return PromKingLoginResponse(access_token=token, expires_in=ttl)

def _coerce_preferences(raw: Any) -> dict:
    """Coerce legacy double-encoded JSON string preferences into a dict."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


@router.get("/me", response_model=PromKingMeResponse)
async def me(current_user: dict = Depends(get_current_promking_user)):
    """Profile + a refreshed token, so an active session slides forward.

    The refreshed token keeps the window the presented one was issued with
    (30 days, or 180 with "Remember me"); the browser stores it.
    """
    is_admin = current_user.get("role") == "admin"
    ttl = refreshed_ttl(current_user.get("_token_ttl"))
    refreshed_token = _create_access_token(
        current_user["id"],
        current_user["email"],
        is_admin,
        ttl_override=ttl,
    )
    return PromKingMeResponse(
        id=current_user["id"],
        email=current_user["email"],
        username=current_user.get("username"),
        role=current_user["role"],
        created_at=current_user.get("created_at"),
        preferences=_coerce_preferences(current_user.get("preferences")),
        token=refreshed_token,
        expires_in=ttl,
    )

@router.patch("/me/preferences", response_model=PromKingMeResponse)
async def update_preferences(
    payload: PromKingPreferencesUpdateRequest,
    current_user: dict = Depends(get_current_promking_user)
):
    """Merge the given keys into the stored preferences.

    Merge rather than replace: the admin panel and the tube /account page both
    write here, each knowing only its own keys. A legacy non-object value
    (double-encoded string) is treated as empty.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            UPDATE users
               SET preferences = (CASE WHEN jsonb_typeof(preferences) = 'object'
                                       THEN preferences ELSE '{}'::jsonb END) || $1::jsonb
             WHERE id = $2
            RETURNING id, email, username, role, created_at, disabled_at, preferences
            """,
            payload.preferences,
            current_user["id"],
        )
        if not row:
            raise HTTPException(status_code=404, detail="User not found")

    return PromKingMeResponse(
        id=row["id"],
        email=row["email"],
        username=row.get("username"),
        role=row["role"],
        created_at=row.get("created_at"),
        preferences=_coerce_preferences(row.get("preferences")),
    )


@router.patch("/me/account", response_model=PromKingMeResponse)
async def update_account(
    payload: PromKingAccountUpdateRequest,
    current_user: dict = Depends(get_current_promking_user),
):
    """Change the username, email or password of the signed-in account."""
    sets: list[str] = []
    params: list[Any] = []
    pool = await get_pool()
    async with pool.acquire() as conn:
        needs_password = payload.email is not None or payload.new_password is not None
        if needs_password:
            stored = await conn.fetchval("SELECT password_hash FROM users WHERE id = $1", current_user["id"])
            if not payload.current_password or not stored or not pwd_context.verify(payload.current_password, stored):
                # 400, not 401: the session itself is fine, and front ends drop the
                # token on 401.
                raise HTTPException(status_code=400, detail="Your current password is not correct.")

        if payload.username is not None:
            name = payload.username.strip()
            if name:
                name = validate_username(name)
                taken = await conn.fetchval(
                    "SELECT 1 FROM users WHERE id <> $2 AND (lower(username) = $1 OR lower(email) = $1)",
                    name.lower(), current_user["id"],
                )
                if taken:
                    raise HTTPException(status_code=409, detail="That username is taken.")
            params.append(name or None)
            sets.append(f"username = ${len(params)}")

        if payload.email is not None:
            email = payload.email.strip().lower()
            if not EMAIL_RE.match(email):
                raise HTTPException(status_code=400, detail="Invalid email format")
            taken = await conn.fetchval(
                "SELECT 1 FROM users WHERE id <> $2 AND (lower(email) = $1 OR lower(username) = $1)",
                email, current_user["id"],
            )
            if taken:
                raise HTTPException(status_code=409, detail="That email is already registered.")
            params.append(email)
            sets.append(f"email = ${len(params)}")

        if payload.new_password is not None:
            if len(payload.new_password) < MIN_PASSWORD_LENGTH:
                raise HTTPException(status_code=400, detail="Password must be at least 8 characters long")
            params.append(pwd_context.hash(payload.new_password))
            sets.append(f"password_hash = ${len(params)}")

        if not sets:
            raise HTTPException(status_code=400, detail="Nothing to change")

        params.append(current_user["id"])
        row = await conn.fetchrow(
            f"""
            UPDATE users SET {', '.join(sets)}
             WHERE id = ${len(params)}
            RETURNING id, email, username, role, created_at, preferences
            """,
            *params,
        )
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    return PromKingMeResponse(
        id=row["id"],
        email=row["email"],
        username=row.get("username"),
        role=row["role"],
        created_at=row.get("created_at"),
        preferences=_coerce_preferences(row.get("preferences")),
    )

@router.get("/favorites", response_model=PromKingFavoritesResponse)
async def list_favorites(current_user: dict = Depends(get_current_promking_user)):
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT wallpaper_id FROM wallpaper_favorites WHERE user_id = $1",
            current_user["id"]
        )
    return PromKingFavoritesResponse(favorites=[r["wallpaper_id"] for r in rows])

@router.post("/favorites", response_model=PromKingFavoritesResponse)
async def toggle_favorite(
    payload: PromKingFavoriteRequest,
    current_user: dict = Depends(get_current_promking_user)
):
    pool = await get_pool()
    async with pool.acquire() as conn:
        existing = await conn.fetchrow(
            "SELECT id FROM wallpaper_favorites WHERE user_id = $1 AND wallpaper_id = $2",
            current_user["id"], payload.wallpaper_id
        )
        if existing:
            await conn.execute(
                "DELETE FROM wallpaper_favorites WHERE user_id = $1 AND wallpaper_id = $2",
                current_user["id"], payload.wallpaper_id
            )
        else:
            await conn.execute(
                "INSERT INTO wallpaper_favorites (user_id, wallpaper_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                current_user["id"], payload.wallpaper_id
            )
            
        # Return updated list of favorites
        rows = await conn.fetch(
            "SELECT wallpaper_id FROM wallpaper_favorites WHERE user_id = $1",
            current_user["id"]
        )
    return PromKingFavoritesResponse(favorites=[r["wallpaper_id"] for r in rows])
