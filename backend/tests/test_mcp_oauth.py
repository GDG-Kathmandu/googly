from __future__ import annotations

import base64
import hashlib
import pytest
from httpx import AsyncClient
from urllib.parse import parse_qs, urlparse

from app.config import settings


async def _login_admin(client: AsyncClient) -> dict[str, str]:
    resp = await client.post(
        "/api/v1/auth/login",
        json={
            "email": settings.googly_admin_email,
            "password": settings.googly_admin_password,
        },
    )
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _register_member(client: AsyncClient, email: str, name: str) -> dict[str, str]:
    resp = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "member-password-123", "full_name": name},
    )
    assert resp.status_code == 201
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.mark.asyncio
async def test_oauth_discovery_and_www_authenticate(client: AsyncClient) -> None:
    prm = await client.get("/.well-known/oauth-protected-resource")
    assert prm.status_code == 200
    prm_data = prm.json()
    assert prm_data["resource"].endswith("/mcp")
    assert "bearer_methods_supported" in prm_data

    asm = await client.get("/.well-known/oauth-authorization-server")
    assert asm.status_code == 200
    asm_data = asm.json()
    assert asm_data["authorization_endpoint"].endswith("/oauth/authorize")
    assert asm_data["token_endpoint"].endswith("/oauth/token")
    assert asm_data["registration_endpoint"].endswith("/oauth/register")
    assert "S256" in asm_data["code_challenge_methods_supported"]
    assert "authorization_code" in asm_data["grant_types_supported"]
    assert "client_credentials" in asm_data["grant_types_supported"]

    # Cloud Run sets X-Forwarded-Proto: https + Host (without X-Forwarded-Host)
    proxied = await client.get(
        "/.well-known/oauth-authorization-server",
        headers={"x-forwarded-proto": "https", "host": "googly.example.run.app"},
    )
    assert proxied.status_code == 200
    assert proxied.json()["issuer"] == "https://googly.example.run.app"
    assert proxied.json()["token_endpoint"] == "https://googly.example.run.app/oauth/token"

    unauth = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert unauth.status_code == 401
    www = unauth.headers.get("www-authenticate", "")
    assert "resource_metadata=" in www
    assert "/.well-known/oauth-protected-resource" in www


@pytest.mark.asyncio
async def test_oauth_authorization_code_pkce_refresh_and_revoke(client: AsyncClient) -> None:
    admin_hdrs = await _login_admin(client)
    member_hdrs = await _register_member(client, "oauth-member@gdgkathmandu.org", "OAuth Member")

    # 1. Admin creates a confidential OAuth client (e.g., for Gemini / Spark)
    created_resp = await client.post(
        "/api/v1/oauth-clients",
        headers=admin_hdrs,
        json={
            "name": "Gemini Spark Connector",
            "redirect_uris": ["https://gemini.google.com/oauth/callback"],
            "scopes": ["kb:read", "memory:read"],
        },
    )
    assert created_resp.status_code == 201, created_resp.text
    created = created_resp.json()
    client_id = created["client"]["client_id"]
    client_secret = created["client_secret"]
    assert client_id.startswith("googly_cid_")
    assert client_secret.startswith("googly_cs_")

    # List verifies endpoints metadata is included
    list_resp = await client.get("/api/v1/integrations/oauth-clients", headers=admin_hdrs)
    assert list_resp.status_code == 200
    assert list_resp.json()["total"] >= 1
    assert list_resp.json()["endpoints"]["token_url"].endswith("/oauth/token")

    # 2. Entry redirect to frontend consent screen
    verifier = "pkce_verifier_secret_string_for_testing_1234567890"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

    auth_entry = await client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://gemini.google.com/oauth/callback",
            "scope": "kb:read",
            "state": "spark_state_abc",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert auth_entry.status_code == 302
    assert "/oauth/authorize?" in auth_entry.headers["location"]

    # Reject mismatched redirect URI cleanly
    bad_redirect = await client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://evil.example.com/cb",
        },
        follow_redirects=False,
    )
    assert bad_redirect.status_code == 400

    # 3. Consent info + approval by member
    info_resp = await client.get(
        "/api/v1/oauth/authorize-info",
        headers=member_hdrs,
        params={
            "client_id": client_id,
            "redirect_uri": "https://gemini.google.com/oauth/callback",
            "scope": "kb:read",
        },
    )
    assert info_resp.status_code == 200
    assert info_resp.json()["client_name"] == "Gemini Spark Connector"
    assert info_resp.json()["scopes"] == ["kb:read"]

    decision = await client.post(
        "/api/v1/oauth/authorize/decision",
        headers=member_hdrs,
        json={
            "approve": True,
            "client_id": client_id,
            "redirect_uri": "https://gemini.google.com/oauth/callback",
            "scope": "kb:read",
            "state": "spark_state_abc",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
    )
    assert decision.status_code == 200
    redirect_to = decision.json()["redirect_to"]
    qs = parse_qs(urlparse(redirect_to).query)
    assert qs["state"] == ["spark_state_abc"]
    code = qs["code"][0]

    # 4. Exchange authorization code + PKCE verifier (form-urlencoded + Basic auth)
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    bad_pkce = await client.post(
        "/oauth/token",
        headers={"Authorization": f"Basic {basic}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://gemini.google.com/oauth/callback",
            "code_verifier": "wrong_verifier",
        },
    )
    assert bad_pkce.status_code == 400

    tok_resp = await client.post(
        "/oauth/token",
        headers={"Authorization": f"Basic {basic}"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://gemini.google.com/oauth/callback",
            "code_verifier": verifier,
        },
    )
    assert tok_resp.status_code == 200, tok_resp.text
    tok = tok_resp.json()
    access_token = tok["access_token"]
    refresh_token = tok["refresh_token"]
    assert access_token.startswith("googly_oa_")
    assert refresh_token.startswith("googly_or_")

    # Code is single-use
    reuse = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": "https://gemini.google.com/oauth/callback",
            "code_verifier": verifier,
        },
    )
    assert reuse.status_code == 400

    # 5. Call /mcp using OAuth access token & verify scope enforcement
    mcp_hdrs = {"Authorization": f"Bearer {access_token}"}
    search_res = await client.post(
        "/mcp",
        headers=mcp_hdrs,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search_knowledge_base", "arguments": {"query": "DevFest"}},
        },
    )
    assert search_res.status_code == 200
    assert search_res.json()["result"]["isError"] is False

    # Write tool rejected because token only has kb:read
    write_res = await client.post(
        "/mcp",
        headers=mcp_hdrs,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "upsert_kb_document",
                "arguments": {"slug": "x", "title": "x", "content_md": "x"},
            },
        },
    )
    assert write_res.status_code == 200
    assert write_res.json()["result"]["isError"] is True
    assert write_res.json()["result"]["structuredContent"]["code"] == "MCP_SCOPE_FORBIDDEN"

    # 6. Refresh token rotation
    ref_resp = await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
        },
    )
    assert ref_resp.status_code == 200
    rotated_access = ref_resp.json()["access_token"]
    assert rotated_access != access_token

    # Old refresh token cannot be reused
    ref_reuse = await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
        },
    )
    assert ref_reuse.status_code == 400

    # 7. Revoke rotated token and verify /mcp rejects it
    rev = await client.post("/oauth/revoke", data={"token": rotated_access})
    assert rev.status_code == 200
    rejected = await client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {rotated_access}"},
        json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
    )
    assert rejected.status_code == 401


@pytest.mark.asyncio
async def test_oauth_client_credentials_and_dynamic_registration(client: AsyncClient) -> None:
    admin_hdrs = await _login_admin(client)

    created = (
        await client.post(
            "/api/v1/oauth-clients",
            headers=admin_hdrs,
            json={"name": "Spark Backend Service"},
        )
    ).json()
    cid = created["client"]["client_id"]
    csec = created["client_secret"]

    cc = await client.post(
        "/oauth/token",
        data={
            "grant_type": "client_credentials",
            "client_id": cid,
            "client_secret": csec,
            "scope": "kb:read kb:write",
        },
    )
    assert cc.status_code == 200, cc.text
    oa = cc.json()["access_token"]
    assert "refresh_token" not in cc.json()

    mcp_res = await client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {oa}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert mcp_res.status_code == 200
    assert len(mcp_res.json()["result"]["tools"]) >= 34

    # Revoking the OAuth client invalidates issued tokens
    del_resp = await client.delete(f"/api/v1/oauth-clients/{created['client']['id']}", headers=admin_hdrs)
    assert del_resp.status_code == 204
    after_del = await client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {oa}"},
        json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
    )
    assert after_del.status_code == 401

    # RFC 7591 Dynamic Client Registration (for clients discovering /oauth/register)
    dyn = await client.post(
        "/oauth/register",
        json={
            "client_name": "Gemini CLI Dynamic",
            "redirect_uris": ["http://localhost:43210/callback"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert dyn.status_code == 201, dyn.text
    assert dyn.json()["client_id"].startswith("googly_cid_")
    assert "client_secret" not in dyn.json()
