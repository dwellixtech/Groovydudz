import time
from dataclasses import dataclass
from uuid import UUID

import httpx
from fastapi import Depends, Header, HTTPException, status
from jose import JWTError, jwt
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import get_db


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    email: str | None


# Supabase signing keys rarely change, so keep them in memory instead of fetching them on every
# admin request (slow, and a transient failure there used to sign staff out).
_JWKS_TTL_SECONDS = 6 * 60 * 60
_jwks_cache: dict = {"keys": [], "fetched_at": 0.0}


async def _jwks(force: bool = False) -> list[dict]:
    fresh = time.monotonic() - _jwks_cache["fetched_at"] < _JWKS_TTL_SECONDS
    if _jwks_cache["keys"] and fresh and not force:
        return _jwks_cache["keys"]
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(settings.supabase_jwks_url)
            response.raise_for_status()
            keys = response.json().get("keys", [])
    except httpx.HTTPError:
        if _jwks_cache["keys"]:
            return _jwks_cache["keys"]  # Stale keys beat signing everyone out.
        raise
    _jwks_cache.update(keys=keys, fetched_at=time.monotonic())
    return keys


def _decode_with_secret(token: str) -> dict:
    if not settings.supabase_jwt_secret:
        raise JWTError("Supabase JWT secret is not configured")
    return jwt.decode(
        token,
        settings.supabase_jwt_secret,
        algorithms=["HS256"],
        audience=settings.supabase_jwt_audience,
        options={"verify_at_hash": False},
    )


async def _decode_with_jwks(token: str, header: dict) -> dict:
    kid = header.get("kid")
    key = next((item for item in await _jwks() if item.get("kid") == kid), None)
    if key is None:
        # Unknown kid: Supabase may have rotated keys since we cached them.
        key = next((item for item in await _jwks(force=True) if item.get("kid") == kid), None)
    if key is None:
        raise JWTError("Signing key not found")
    return jwt.decode(
        token,
        key,
        algorithms=["RS256", "ES256"],
        audience=settings.supabase_jwt_audience,
        options={"verify_at_hash": False},
    )


async def require_user(authorization: str = Header(default="")) -> Principal:
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") == "HS256":
            claims = _decode_with_secret(token)
        else:
            claims = await _decode_with_jwks(token, header)
    except JWTError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token") from exc
    except httpx.HTTPError as exc:
        # Couldn't reach Supabase to verify the token: that's our problem, not a bad session.
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Could not verify session, try again") from exc
    return Principal(user_id=UUID(claims["sub"]), email=claims.get("email"))


async def require_staff(
    principal: Principal = Depends(require_user), db: AsyncSession = Depends(get_db)
) -> Principal:
    result = await db.execute(
        text(
            """
            select 1
            from staff_members sm
            join stores s on s.id = sm.store_id
            where sm.user_id = :user_id
              and sm.status = 'active'
              and s.slug = :store_slug
            limit 1
            """
        ),
        {"user_id": str(principal.user_id), "store_slug": settings.default_store_slug},
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Staff access required")
    return principal
