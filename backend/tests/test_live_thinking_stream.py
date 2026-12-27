from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types
from httpx import AsyncClient

import app.services.agent_orchestrator as orchestrator
from app.config import settings
from app.services.ai_provider import ResolvedAiCredentials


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


def _chunk(parts: list[Any]) -> Any:
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=parts))])


@pytest.mark.asyncio
async def test_live_thinking_and_tool_calling_stream_and_persistence(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    hdrs = await _login_admin(client)
    chat_resp = await client.post(
        "/api/v1/chats",
        headers=hdrs,
        json={"title": "Live Thinking Test", "model": "gemini-4-hydrogen"},
    )
    assert chat_resp.status_code == 201
    chat_id = chat_resp.json()["id"]

    async def fake_resolve_creds(_db, _user, _ws=None):
        return ResolvedAiCredentials(source="byok", api_key="mock-key")

    call_idx = {"n": 0}

    class FakeModels:
        async def generate_content_stream(self, **_kwargs):
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                async def gen_round_1():
                    yield _chunk([types.Part(text="Checking KB for venue details.", thought=True)])
                    yield _chunk([types.Part(
                        function_call=types.FunctionCall(
                            id="fc_1",
                            name="search_knowledge_base",
                            args={"query": "DevFest"},
                        )
                    )])
                return gen_round_1()

            async def gen_round_2():
                yield _chunk([types.Part(text="Summarizing what I found.", thought=True)])
                yield _chunk([types.Part(text="Here is the answer.")])
            return gen_round_2()

    class FakeClient:
        aio = SimpleNamespace(models=FakeModels())

        def close(self) -> None:
            pass

    monkeypatch.setattr(orchestrator, "resolve_ai_credentials", fake_resolve_creds)
    monkeypatch.setattr(orchestrator, "create_genai_client", lambda *_a, **_kw: FakeClient())

    stream_resp = await client.post(
        f"/api/v1/chats/{chat_id}/stream",
        headers=hdrs,
        json={"content": "Tell me about DevFest"},
    )
    assert stream_resp.status_code == 200
    body = stream_resp.text
    assert "event: thought" in body
    assert "Checking KB for venue details." in body
    assert "event: tool_call" in body
    assert "event: tool_result" in body
    assert "Searching Knowledge Base" in body
    assert "event: token" in body
    assert "Here is the answer." in body
    assert "event: done" in body

    detail = await client.get(f"/api/v1/chats/{chat_id}", headers=hdrs)
    assert detail.status_code == 200
    msgs = detail.json()["messages"]
    asst = [m for m in msgs if m["role"] == "assistant"][-1]
    assert "Checking KB for venue details." in (asst["thought_md"] or "")
    assert "Summarizing what I found." in (asst["thought_md"] or "")
    assert len(asst["tool_calls"]) == 1
    assert asst["tool_calls"][0]["name"] == "search_knowledge_base"
