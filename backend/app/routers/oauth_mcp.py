"""OAuth 2.1 Authorization Server + RFC 9728 / RFC 8414 / RFC 7591 support for Googly MCP.

Lets external clients such as Gemini / Spark, Antigravity, Claude, and Cursor authenticate
via OAuth 2.1 (`authorization_code` + PKCE S256, `refresh_token`, or `client_credentials`)
using a Client ID & Client Secret or dynamic client registration, then access `/mcp`
with scoped `googly_oa_...` Bearer tokens.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlparse, urlunparse

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.deps import get_current_user
from app.models import (
    DEFAULT_MCP_SCOPES_JSON,
    OAuthAuthCode,
    OAuthClient,
    OAuthToken,
    User,
    ensure_utc,
    iso_utc,
    utcnow,
)
from app.security import GooglyError, hash_pat, verify_pat_hash

router = APIRouter(tags=["oauth-mcp"])

ALL_OAUTH_SCOPES: list[str] = list(json.loads(DEFAULT_MCP_SCOPES_JSON))
ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_DAYS = 30
AUTH_CODE_TTL_SECONDS = 600


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def public_base_url(request: Request) -> str:
    """Resolve external origin cleanly behind Cloud Run / reverse proxies."""
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    fwd_host = (
        request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    ).split(",")[0].strip()
    if fwd_host and fwd_proto:
        return f"{fwd_proto}://{fwd_host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def _oauth_error(status_code: int, error: str, description: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": error, "error_description": description},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _token_json(payload: dict[str, Any], status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=payload,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _is_safe_redirect_uri(uri: str) -> bool:
    try:
        parsed = urlparse(uri.strip())
    except Exception:
        return False
    if not parsed.scheme or not parsed.netloc:
        return False
    if parsed.scheme == "https":
        return True
    if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        return True
    return False


def _validate_redirect_uri(client: OAuthClient, redirect_uri: str) -> str:
    target = (redirect_uri or "").strip()
    if not target:
        raise GooglyError(status_code=400, detail="Missing redirect_uri", code="INVALID_REDIRECT_URI")
    registered = client.redirect_uris
    if registered:
        if target not in registered:
            raise GooglyError(
                status_code=400,
                detail="redirect_uri does not match any registered redirect URI for this OAuth client",
                code="INVALID_REDIRECT_URI",
            )
        return target
    if not _is_safe_redirect_uri(target):
        raise GooglyError(
            status_code=400,
            detail="redirect_uri must use https:// or http://localhost",
            code="INVALID_REDIRECT_URI",
        )
    return target


def _resolve_requested_scopes(raw_scope: str | None, allowed_scopes: list[str]) -> list[str]:
    allowed_set = set(allowed_scopes or ALL_OAUTH_SCOPES)
    if not raw_scope or not raw_scope.strip():
        return list(allowed_scopes or ALL_OAUTH_SCOPES)
    requested = [s for s in raw_scope.replace(",", " ").split() if s]
    valid = [s for s in requested if s in allowed_set]
    if not valid:
        raise GooglyError(
            status_code=400,
            detail="None of the requested scopes are allowed for this OAuth client",
            code="INVALID_SCOPE",
        )
    return list(dict.fromkeys(valid))


def _append_query_params(url: str, extra: dict[str, str]) -> str:
    parsed = urlparse(url)
    existing = dict(parse_qsl(parsed.query, keep_blank_values=True))
    existing.update({k: v for k, v in extra.items() if v is not None and v != ""})
    new_query = urlencode(existing)
    return urlunparse(parsed._replace(query=new_query))


def _verify_pkce_s256(verifier: str, challenge: str) -> bool:
    if not verifier or not challenge:
        return False
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, challenge)


def _extract_basic_client_auth(authorization: str | None) -> tuple[str | None, str | None]:
    if not authorization:
        return None, None
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None, None
    try:
        decoded = base64.b64decode(parts[1].strip()).decode("utf-8")
    except Exception:
        return None, None
    if ":" not in decoded:
        return None, None
    cid, csec = decoded.split(":", 1)
    return unquote_plus(cid), unquote_plus(csec)


async def _parse_form_or_json(request: Request) -> dict[str, Any]:
    raw_bytes = await request.body()
    if not raw_bytes:
        return {}
    ctype = (request.headers.get("content-type") or "").lower()
    text = raw_bytes.decode("utf-8", errors="replace")
    if "application/json" in ctype or text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return dict(parse_qsl(text, keep_blank_values=True))


async def _issue_token_pair(
    db: AsyncSession,
    *,
    client_id: str,
    user_id: str,
    scopes: list[str],
    resource: str | None = None,
    include_refresh: bool = True,
) -> dict[str, Any]:
    now = utcnow()
    raw_access = f"googly_oa_{secrets.token_urlsafe(32)}"
    raw_refresh = f"googly_or_{secrets.token_urlsafe(32)}" if include_refresh else None

    row = OAuthToken(
        client_id=client_id,
        user_id=user_id,
        access_token_hash=hash_pat(raw_access),
        refresh_token_hash=hash_pat(raw_refresh) if raw_refresh else None,
        resource=resource,
        expires_at=now + timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS),
        refresh_expires_at=(now + timedelta(days=REFRESH_TOKEN_TTL_DAYS)) if raw_refresh else None,
        created_at=now,
    )
    row.scopes = scopes
    db.add(row)
    await db.commit()

    payload: dict[str, Any] = {
        "access_token": raw_access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TOKEN_TTL_SECONDS,
        "scope": " ".join(scopes),
    }
    if raw_refresh:
        payload["refresh_token"] = raw_refresh
    return payload


def _serialize_oauth_client(client: OAuthClient) -> dict[str, Any]:
    return {
        "id": client.id,
        "client_id": client.client_id,
        "name": client.name,
        "client_secret_prefix": client.client_secret_prefix,
        "is_confidential": bool(client.client_secret_hash),
        "is_dynamic": client.is_dynamic,
        "redirect_uris": client.redirect_uris,
        "scopes": client.scopes,
        "grant_types": client.grant_types,
        "owner_id": client.owner_id,
        "revoked_at": iso_utc(client.revoked_at) if client.revoked_at else None,
        "created_at": iso_utc(client.created_at),
    }


def _metadata_urls(request: Request) -> dict[str, str]:
    base = public_base_url(request)
    return {
        "mcp_url": f"{base}/mcp",
        "issuer": base,
        "authorization_url": f"{base}/oauth/authorize",
        "token_url": f"{base}/oauth/token",
        "registration_url": f"{base}/oauth/register",
        "revocation_url": f"{base}/oauth/revoke",
        "metadata_url": f"{base}/.well-known/oauth-authorization-server",
        "resource_metadata_url": f"{base}/.well-known/oauth-protected-resource",
    }


# ---------------------------------------------------------------------------
# Discovery Endpoints (RFC 9728 Protected Resource + RFC 8414 Auth Server)
# ---------------------------------------------------------------------------
@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
async def oauth_protected_resource_metadata(request: Request) -> dict[str, Any]:
    base = public_base_url(request)
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "bearer_methods_supported": ["header"],
        "scopes_supported": ALL_OAUTH_SCOPES,
        "resource_name": "Googly — GDG Kathmandu MCP Server",
    }


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/openid-configuration")
async def oauth_authorization_server_metadata(request: Request) -> dict[str, Any]:
    base = public_base_url(request)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token", "client_credentials"],
        "token_endpoint_auth_methods_supported": [
            "client_secret_basic",
            "client_secret_post",
            "none",
        ],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": ALL_OAUTH_SCOPES,
        "client_id_metadata_document_supported": True,
    }


# ---------------------------------------------------------------------------
# RFC 7591 Dynamic Client Registration
# ---------------------------------------------------------------------------
class DynamicClientRegisterRequest(BaseModel):
    client_name: str = Field(default="MCP Client", max_length=120)
    redirect_uris: list[str] = Field(default_factory=list)
    grant_types: list[str] = Field(
        default_factory=lambda: ["authorization_code", "refresh_token"]
    )
    response_types: list[str] = Field(default_factory=lambda: ["code"])
    token_endpoint_auth_method: str = Field(default="client_secret_post")
    scope: str | None = Field(default=None)


@router.post("/oauth/register", status_code=status.HTTP_201_CREATED)
async def oauth_dynamic_register(
    payload: DynamicClientRegisterRequest,
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    for uri in payload.redirect_uris:
        if not _is_safe_redirect_uri(uri):
            return _oauth_error(
                400,
                "invalid_redirect_uri",
                f"Redirect URI '{uri}' must use https:// or http://localhost",
            )

    auth_method = (payload.token_endpoint_auth_method or "client_secret_post").strip().lower()
    raw_secret: str | None = None
    secret_hash: str | None = None
    secret_prefix: str | None = None
    if auth_method != "none":
        raw_secret = f"googly_cs_{secrets.token_urlsafe(32)}"
        secret_hash = hash_pat(raw_secret)
        secret_prefix = raw_secret[:16]

    scopes = (
        _resolve_requested_scopes(payload.scope, ALL_OAUTH_SCOPES)
        if payload.scope
        else list(ALL_OAUTH_SCOPES)
    )
    client_id = f"googly_cid_{secrets.token_hex(8)}"
    client = OAuthClient(
        client_id=client_id,
        client_secret_hash=secret_hash,
        client_secret_prefix=secret_prefix,
        name=(payload.client_name or "MCP Client").strip()[:120],
        owner_id=None,
        is_dynamic=True,
        created_at=utcnow(),
    )
    client.redirect_uris = payload.redirect_uris
    client.scopes = scopes
    client.grant_types = [
        g for g in payload.grant_types if g in {"authorization_code", "refresh_token", "client_credentials"}
    ] or ["authorization_code", "refresh_token"]
    db.add(client)
    await db.commit()

    resp: dict[str, Any] = {
        "client_id": client_id,
        "client_id_issued_at": int(datetime.now(timezone.utc).timestamp()),
        "client_name": client.name,
        "redirect_uris": client.redirect_uris,
        "grant_types": client.grant_types,
        "response_types": ["code"],
        "token_endpoint_auth_method": auth_method,
        "scope": " ".join(scopes),
    }
    if raw_secret is not None:
        resp["client_secret"] = raw_secret
        resp["client_secret_expires_at"] = 0
    return _token_json(resp, status_code=201)


# ---------------------------------------------------------------------------
# Authorization & User Consent Flow
# ---------------------------------------------------------------------------
async def _load_active_client(db: AsyncSession, client_id: str) -> OAuthClient | None:
    res = await db.execute(
        select(OAuthClient).where(
            OAuthClient.client_id == client_id.strip(),
            OAuthClient.revoked_at.is_(None),
        )
    )
    return res.scalar_one_or_none()


@router.get("/oauth/authorize")
async def oauth_authorize_entry(
    request: Request,
    response_type: str = Query(default=""),
    client_id: str = Query(default=""),
    redirect_uri: str = Query(default=""),
    code_challenge_method: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
) -> Response:
    if response_type != "code":
        return _oauth_error(400, "unsupported_response_type", "Only response_type=code is supported.")
    client = await _load_active_client(db, client_id)
    if client is None:
        return _oauth_error(400, "invalid_client", "Unknown or revoked OAuth client_id.")
    try:
        _validate_redirect_uri(client, redirect_uri)
    except GooglyError as exc:
        return _oauth_error(400, "invalid_request", exc.detail)
    if code_challenge_method and code_challenge_method.upper() != "S256":
        return _oauth_error(400, "invalid_request", "Only code_challenge_method=S256 is supported.")

    frontend_base = settings.frontend_base_url.rstrip("/")
    query_str = request.url.query
    target = f"{frontend_base}/oauth/authorize"
    if query_str:
        target = f"{target}?{query_str}"
    return RedirectResponse(url=target, status_code=302)


@router.get("/api/v1/oauth/authorize-info")
async def oauth_authorize_info(
    client_id: str = Query(...),
    redirect_uri: str = Query(...),
    scope: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    client = await _load_active_client(db, client_id)
    if client is None:
        raise GooglyError(status_code=404, detail="Unknown or revoked OAuth client", code="OAUTH_CLIENT_NOT_FOUND")
    clean_redirect = _validate_redirect_uri(client, redirect_uri)
    scopes = _resolve_requested_scopes(scope, client.scopes)
    return {
        "client_id": client.client_id,
        "client_name": client.name,
        "redirect_uri": clean_redirect,
        "scopes": scopes,
        "is_dynamic": client.is_dynamic,
        "user_email": current_user.email,
        "user_name": current_user.full_name,
    }


class OAuthDecisionRequest(BaseModel):
    approve: bool
    client_id: str
    redirect_uri: str
    scope: str | None = None
    state: str | None = None
    code_challenge: str | None = None
    code_challenge_method: str | None = None
    resource: str | None = None


@router.post("/api/v1/oauth/authorize/decision")
async def oauth_authorize_decision(
    payload: OAuthDecisionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    client = await _load_active_client(db, payload.client_id)
    if client is None:
        raise GooglyError(status_code=404, detail="Unknown or revoked OAuth client", code="OAUTH_CLIENT_NOT_FOUND")
    clean_redirect = _validate_redirect_uri(client, payload.redirect_uri)

    if not payload.approve:
        redirect_to = _append_query_params(
            clean_redirect,
            {"error": "access_denied", "state": payload.state or ""},
        )
        return {"redirect_to": redirect_to}

    scopes = _resolve_requested_scopes(payload.scope, client.scopes)
    method: str | None = None
    if payload.code_challenge:
        method = (payload.code_challenge_method or "S256").upper()
        if method != "S256":
            raise GooglyError(status_code=400, detail="Only PKCE S256 is supported", code="INVALID_PKCE")

    raw_code = f"googly_code_{secrets.token_urlsafe(32)}"
    now = utcnow()
    auth_code = OAuthAuthCode(
        code_hash=hash_pat(raw_code),
        client_id=client.client_id,
        user_id=current_user.id,
        redirect_uri=clean_redirect,
        code_challenge=payload.code_challenge,
        code_challenge_method=method,
        resource=payload.resource,
        expires_at=now + timedelta(seconds=AUTH_CODE_TTL_SECONDS),
        created_at=now,
    )
    auth_code.scopes = scopes
    db.add(auth_code)
    await db.commit()

    redirect_to = _append_query_params(
        clean_redirect,
        {"code": raw_code, "state": payload.state or ""},
    )
    return {"redirect_to": redirect_to}


# ---------------------------------------------------------------------------
# Token & Revocation Endpoints
# ---------------------------------------------------------------------------
@router.post("/oauth/token")
async def oauth_token_endpoint(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    params = await _parse_form_or_json(request)
    basic_cid, basic_secret = _extract_basic_client_auth(request.headers.get("authorization"))

    client_id = str(basic_cid or params.get("client_id") or "").strip()
    client_secret = basic_secret if basic_secret is not None else params.get("client_secret")
    grant_type = str(params.get("grant_type") or "").strip()

    if not client_id or not grant_type:
        return _oauth_error(400, "invalid_request", "grant_type and client_id are required.")

    client = await _load_active_client(db, client_id)
    if client is None:
        return _oauth_error(401, "invalid_client", "Unknown or revoked client_id.")

    if grant_type not in client.grant_types:
        return _oauth_error(400, "unauthorized_client", f"Grant type '{grant_type}' is not enabled for this client.")

    # Verify secret if this is a confidential client
    if client.client_secret_hash:
        if not client_secret or not verify_pat_hash(str(client_secret), client.client_secret_hash):
            return _oauth_error(401, "invalid_client", "Invalid client_secret.")

    now = datetime.now(timezone.utc)

    # 1. Authorization Code (+ PKCE)
    if grant_type == "authorization_code":
        raw_code = str(params.get("code") or "").strip()
        redirect_uri = str(params.get("redirect_uri") or "").strip()
        if not raw_code or not redirect_uri:
            return _oauth_error(400, "invalid_request", "code and redirect_uri are required.")

        code_res = await db.execute(
            select(OAuthAuthCode).where(OAuthAuthCode.code_hash == hash_pat(raw_code))
        )
        auth_code = code_res.scalar_one_or_none()
        if auth_code is None or auth_code.client_id != client.client_id:
            return _oauth_error(400, "invalid_grant", "Invalid authorization code.")
        if auth_code.used_at is not None:
            return _oauth_error(400, "invalid_grant", "Authorization code has already been used.")
        if ensure_utc(auth_code.expires_at) <= now:
            return _oauth_error(400, "invalid_grant", "Authorization code has expired.")
        if auth_code.redirect_uri != redirect_uri:
            return _oauth_error(400, "invalid_grant", "redirect_uri mismatch.")

        if auth_code.code_challenge:
            verifier = str(params.get("code_verifier") or "")
            if not _verify_pkce_s256(verifier, auth_code.code_challenge):
                return _oauth_error(400, "invalid_grant", "PKCE code_verifier verification failed.")

        auth_code.used_at = utcnow()
        await db.flush()

        tokens = await _issue_token_pair(
            db,
            client_id=client.client_id,
            user_id=auth_code.user_id,
            scopes=auth_code.scopes,
            resource=str(params.get("resource") or auth_code.resource or "") or None,
            include_refresh=True,
        )
        return _token_json(tokens)

    # 2. Refresh Token (with rotation)
    if grant_type == "refresh_token":
        raw_refresh = str(params.get("refresh_token") or "").strip()
        if not raw_refresh:
            return _oauth_error(400, "invalid_request", "refresh_token is required.")

        tok_res = await db.execute(
            select(OAuthToken).where(
                OAuthToken.refresh_token_hash == hash_pat(raw_refresh),
                OAuthToken.client_id == client.client_id,
                OAuthToken.revoked_at.is_(None),
            )
        )
        old_tok = tok_res.scalar_one_or_none()
        if old_tok is None:
            return _oauth_error(400, "invalid_grant", "Invalid or revoked refresh_token.")
        if old_tok.refresh_expires_at and ensure_utc(old_tok.refresh_expires_at) <= now:
            return _oauth_error(400, "invalid_grant", "Refresh token has expired.")

        req_scope = str(params.get("scope") or "").strip()
        try:
            scopes = (
                _resolve_requested_scopes(req_scope, old_tok.scopes)
                if req_scope
                else old_tok.scopes
            )
        except GooglyError as exc:
            return _oauth_error(400, "invalid_scope", exc.detail)

        old_tok.revoked_at = utcnow()
        await db.flush()

        tokens = await _issue_token_pair(
            db,
            client_id=client.client_id,
            user_id=old_tok.user_id,
            scopes=scopes,
            resource=old_tok.resource,
            include_refresh=True,
        )
        return _token_json(tokens)

    # 3. Client Credentials (machine-to-machine, confidential user-owned clients)
    if grant_type == "client_credentials":
        if not client.client_secret_hash or not client.owner_id:
            return _oauth_error(
                401,
                "unauthorized_client",
                "client_credentials requires a workspace-created confidential client with a secret.",
            )
        req_scope = str(params.get("scope") or "").strip()
        try:
            scopes = (
                _resolve_requested_scopes(req_scope, client.scopes)
                if req_scope
                else client.scopes
            )
        except GooglyError as exc:
            return _oauth_error(400, "invalid_scope", exc.detail)

        tokens = await _issue_token_pair(
            db,
            client_id=client.client_id,
            user_id=client.owner_id,
            scopes=scopes,
            resource=str(params.get("resource") or "") or None,
            include_refresh=False,
        )
        return _token_json(tokens)

    return _oauth_error(400, "unsupported_grant_type", f"Unsupported grant_type '{grant_type}'.")


@router.post("/oauth/revoke")
async def oauth_revoke_endpoint(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    params = await _parse_form_or_json(request)
    raw_token = str(params.get("token") or "").strip()
    if raw_token:
        tok_hash = hash_pat(raw_token)
        now = utcnow()
        await db.execute(
            update(OAuthToken)
            .where(
                OAuthToken.revoked_at.is_(None),
                (OAuthToken.access_token_hash == tok_hash)
                | (OAuthToken.refresh_token_hash == tok_hash),
            )
            .values(revoked_at=now)
        )
        await db.commit()
    return _token_json({})


# ---------------------------------------------------------------------------
# Authenticated OAuth Client Management API
# ---------------------------------------------------------------------------
class CreateOAuthClientRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    redirect_uris: list[str] = Field(default_factory=list)
    scopes: list[str] | None = Field(default=None)


async def _list_oauth_clients(
    request: Request,
    current_user: User,
    db: AsyncSession,
) -> dict[str, Any]:
    stmt = select(OAuthClient).where(OAuthClient.revoked_at.is_(None))
    if not current_user.is_admin:
        stmt = stmt.where(OAuthClient.owner_id == current_user.id)
    stmt = stmt.order_by(OAuthClient.created_at.desc())
    clients = list((await db.execute(stmt)).scalars().all())
    return {
        "items": [_serialize_oauth_client(c) for c in clients],
        "total": len(clients),
        "endpoints": _metadata_urls(request),
    }


async def _create_oauth_client(
    payload: CreateOAuthClientRequest,
    current_user: User,
    db: AsyncSession,
) -> dict[str, Any]:
    clean_redirects: list[str] = []
    for raw_uri in payload.redirect_uris:
        uri = raw_uri.strip()
        if not uri:
            continue
        if not _is_safe_redirect_uri(uri):
            raise GooglyError(
                status_code=422,
                detail=f"Redirect URI '{uri}' must start with https:// or http://localhost",
                code="INVALID_REDIRECT_URI",
            )
        clean_redirects.append(uri)

    valid_scope_set = set(ALL_OAUTH_SCOPES)
    chosen_scopes = (
        [s for s in payload.scopes if s in valid_scope_set]
        if payload.scopes is not None
        else list(ALL_OAUTH_SCOPES)
    )
    if not chosen_scopes:
        raise GooglyError(
            status_code=422,
            detail="Select at least one valid MCP scope.",
            code="INVALID_SCOPE",
        )

    client_id = f"googly_cid_{secrets.token_hex(8)}"
    raw_secret = f"googly_cs_{secrets.token_urlsafe(32)}"

    client = OAuthClient(
        client_id=client_id,
        client_secret_hash=hash_pat(raw_secret),
        client_secret_prefix=raw_secret[:16],
        name=payload.name.strip()[:120],
        owner_id=current_user.id,
        is_dynamic=False,
        created_at=utcnow(),
    )
    client.redirect_uris = clean_redirects
    client.scopes = chosen_scopes
    client.grant_types = ["authorization_code", "refresh_token", "client_credentials"]

    db.add(client)
    await db.commit()
    await db.refresh(client)
    return {
        "client": _serialize_oauth_client(client),
        "client_secret": raw_secret,
    }


async def _revoke_oauth_client(
    client_row_id: str,
    current_user: User,
    db: AsyncSession,
) -> Response:
    res = await db.execute(
        select(OAuthClient).where(
            (OAuthClient.id == client_row_id) | (OAuthClient.client_id == client_row_id)
        )
    )
    client = res.scalar_one_or_none()
    if client is None:
        raise GooglyError(status_code=404, detail="OAuth app not found", code="OAUTH_CLIENT_NOT_FOUND")
    if client.owner_id != current_user.id and not current_user.is_admin:
        raise GooglyError(status_code=403, detail="Cannot revoke another user's OAuth app", code="FORBIDDEN")

    now = utcnow()
    client.revoked_at = now
    await db.execute(
        update(OAuthToken)
        .where(OAuthToken.client_id == client.client_id, OAuthToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await db.commit()
    return Response(status_code=204)


@router.get("/api/v1/integrations/oauth-clients")
@router.get("/api/v1/oauth-clients")
async def list_oauth_clients_endpoint(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await _list_oauth_clients(request, current_user, db)


@router.post("/api/v1/integrations/oauth-clients", status_code=status.HTTP_201_CREATED)
@router.post("/api/v1/oauth-clients", status_code=status.HTTP_201_CREATED)
async def create_oauth_client_endpoint(
    payload: CreateOAuthClientRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await _create_oauth_client(payload, current_user, db)


@router.delete("/api/v1/integrations/oauth-clients/{client_row_id}", status_code=status.HTTP_204_NO_CONTENT)
@router.delete("/api/v1/oauth-clients/{client_row_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_oauth_client_endpoint(
    client_row_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    return await _revoke_oauth_client(client_row_id, current_user, db)
