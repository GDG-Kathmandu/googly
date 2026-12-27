from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import McpToken, OAuthClient, OAuthToken, User, ensure_utc
from app.security import (
    GooglyError,
    decode_access_token,
    hash_pat,
    parse_pat_prefix,
    verify_pat_hash,
)


def _extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


async def get_current_user(
    authorization: Annotated[str | None, Header()] = None,
    db: AsyncSession = Depends(get_db),
) -> User:
    token = _extract_bearer_token(authorization)
    if not token:
        raise GooglyError(
            status_code=401,
            detail="Missing Bearer authentication token",
            code="AUTH_REQUIRED",
            headers={"WWW-Authenticate": "Bearer"},
        )
    payload = decode_access_token(token)
    user_id = payload.get("sub")
    if not user_id:
        raise GooglyError(
            status_code=401,
            detail="Invalid authentication token payload",
            code="INVALID_TOKEN",
            headers={"WWW-Authenticate": "Bearer"},
        )
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise GooglyError(
            status_code=401,
            detail="Authenticated user account no longer exists",
            code="USER_NOT_FOUND",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


async def get_optional_user(
    authorization: Annotated[str | None, Header()] = None,
    db: AsyncSession = Depends(get_db),
) -> User | None:
    token = _extract_bearer_token(authorization)
    if not token:
        return None
    try:
        payload = decode_access_token(token)
    except GooglyError:
        return None
    user_id = payload.get("sub")
    if not user_id:
        return None
    result = await db.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def require_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    if not current_user.is_admin:
        raise GooglyError(
            status_code=403,
            detail="Admin or Community Lead privileges are required for this action",
            code="ADMIN_REQUIRED",
        )
    return current_user


async def verify_pat_token(
    raw_token: str,
    db: AsyncSession,
) -> tuple[McpToken, User] | None:
    """Validate a `googly_pat_<prefix>_<secret>` token against hashed DB records."""
    prefix = parse_pat_prefix(raw_token)
    if not prefix:
        return None
    result = await db.execute(
        select(McpToken).where(
            McpToken.token_prefix == prefix,
            McpToken.revoked_at.is_(None),
        )
    )
    candidates = result.scalars().all()
    matched_pat: McpToken | None = None
    for pat in candidates:
        if verify_pat_hash(raw_token, pat.token_hash):
            matched_pat = pat
            break
    if matched_pat is None:
        return None

    user_res = await db.execute(select(User).where(User.id == matched_pat.user_id))
    user = user_res.scalar_one_or_none()
    if user is None:
        return None

    matched_pat.last_used_at = datetime.now(timezone.utc)
    await db.commit()
    return matched_pat, user


async def verify_oauth_access_token(
    raw_token: str,
    db: AsyncSession,
) -> tuple[OAuthToken, User] | None:
    """Validate a `googly_oa_...` OAuth 2.1 access token."""
    if not raw_token or not raw_token.startswith("googly_oa_"):
        return None
    tok_hash = hash_pat(raw_token)
    res = await db.execute(
        select(OAuthToken).where(
            OAuthToken.access_token_hash == tok_hash,
            OAuthToken.revoked_at.is_(None),
        )
    )
    tok = res.scalar_one_or_none()
    if tok is None:
        return None
    now = datetime.now(timezone.utc)
    if ensure_utc(tok.expires_at) <= now:
        return None

    client_res = await db.execute(
        select(OAuthClient).where(
            OAuthClient.client_id == tok.client_id,
            OAuthClient.revoked_at.is_(None),
        )
    )
    if client_res.scalar_one_or_none() is None:
        return None

    user_res = await db.execute(select(User).where(User.id == tok.user_id))
    user = user_res.scalar_one_or_none()
    if user is None:
        return None

    tok.last_used_at = now
    await db.commit()
    return tok, user


def _mcp_www_authenticate(request: Request) -> str:
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    fwd_host = (
        request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    ).split(",")[0].strip()
    base = f"{fwd_proto}://{fwd_host}".rstrip("/") if (fwd_host and fwd_proto) else str(request.base_url).rstrip("/")
    return f'Bearer realm="googly-mcp", resource_metadata="{base}/.well-known/oauth-protected-resource"'


async def get_mcp_pat_auth(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    db: AsyncSession = Depends(get_db),
) -> tuple[McpToken | OAuthToken, User]:
    raw_token = _extract_bearer_token(authorization)
    www_auth = _mcp_www_authenticate(request)
    if not raw_token:
        raise GooglyError(
            status_code=401,
            detail="Missing Bearer token (OAuth access token or googly_pat_... Personal Access Token)",
            code="MCP_AUTH_REQUIRED",
            headers={"WWW-Authenticate": www_auth},
        )
    verified: tuple[McpToken | OAuthToken, User] | None = (
        await verify_oauth_access_token(raw_token, db)
        if raw_token.startswith("googly_oa_")
        else await verify_pat_token(raw_token, db)
    )
    if verified is None:
        raise GooglyError(
            status_code=401,
            detail="Invalid, expired, or revoked Googly MCP credential",
            code="MCP_INVALID_TOKEN",
            headers={"WWW-Authenticate": www_auth},
        )
    return verified


def require_mcp_scope(pat: McpToken | OAuthToken, required_scope: str) -> None:
    scopes = pat.scopes
    if required_scope not in scopes and "admin" not in scopes:
        raise GooglyError(
            status_code=403,
            detail=f"MCP credential lacks required scope '{required_scope}'",
            code="MCP_SCOPE_FORBIDDEN",
        )
