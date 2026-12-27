from __future__ import annotations

import io
import zipfile
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select

import app.services.google_docs as gdocs_service
from app.config import settings
from app.models import KbChunk, KbDocument, User
from app.security import GooglyError, secret_vault
from app.services.document_extract import DOCX_MIME, extract_document
from app.services.kb_chunking import chunk_markdown

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _make_docx(paragraphs: list[tuple[str, str]]) -> bytes:
    body = ""
    for style, text in paragraphs:
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        body += f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>"
    body += (
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Name</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Role</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>Asha</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>Lead</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    xml = f'<?xml version="1.0"?><w:document xmlns:w="{W_NS}"><w:body>{body}</w:body></w:document>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


def test_extract_docx_headings_and_tables() -> None:
    data = _make_docx([("Heading1", "Schedule"), ("", "Doors open at 9 AM.")])
    out = extract_document("Event plan_v2.docx", None, data)
    assert out.kind == "docx"
    assert out.title == "Event plan v2"
    assert "# Schedule" in out.content_md
    assert "Doors open at 9 AM." in out.content_md
    assert "| Name | Role |" in out.content_md
    assert "| Asha | Lead |" in out.content_md


def test_extract_text_csv_and_errors() -> None:
    assert extract_document("notes.txt", None, b"hello world").content_md == "hello world"
    csv_md = extract_document("t.csv", None, b"a,b\n1,2\n").content_md
    assert "| a | b |" in csv_md and "| 1 | 2 |" in csv_md
    with pytest.raises(GooglyError):
        extract_document("x.bin", "application/octet-stream", b"\x00\x01\x02")
    with pytest.raises(GooglyError):
        extract_document("empty.txt", None, b"")


def test_chunk_markdown_is_heading_aware_with_overlap() -> None:
    para = ("Sentence number {n} describes the venue logistics in detail. " * 12).strip()
    md = "# Venue\n\n" + "\n\n".join(para.format(n=i) for i in range(8)) + "\n\n# Speakers\n\nDhiraj Khanal speaks."
    chunks = chunk_markdown(md)
    assert len(chunks) >= 3
    assert all(len(c.content) <= 1700 for c in chunks)
    assert chunks[0].heading == "Venue"
    assert chunks[-1].heading == "Speakers"
    assert "Dhiraj Khanal" in chunks[-1].content
    assert [c.index for c in chunks] == list(range(len(chunks)))
    assert chunk_markdown("") == []


async def _login(client: AsyncClient) -> dict[str, str]:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": settings.googly_admin_email, "password": settings.googly_admin_password},
    )
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.mark.asyncio
async def test_upload_creates_kb_doc_and_chunks(client: AsyncClient, test_session_factory) -> None:
    headers = await _login(client)
    body = "# Volunteer guide\n\n" + "Check attendees in at the front desk. " * 80
    resp = await client.post(
        "/api/v1/kb/upload",
        headers=headers,
        files={"file": ("volunteer guide.md", body.encode(), "text/markdown")},
        data={"tags": "volunteers, ops"},
    )
    assert resp.status_code == 201, resp.text
    doc = resp.json()
    assert doc["title"] == "volunteer guide"
    assert {"uploaded", "volunteers", "ops"} <= set(doc["tags"])

    async with test_session_factory() as session:
        row = (await session.execute(select(KbDocument).where(KbDocument.id == doc["id"]))).scalar_one()
        chunks = (await session.execute(select(KbChunk).where(KbChunk.doc_id == row.id))).scalars().all()
        assert len(chunks) >= 2  # stored even when no embedding key is configured

    bad = await client.post(
        "/api/v1/kb/upload",
        headers=headers,
        files={"file": ("virus.exe", b"MZ\x90\x00", "application/octet-stream")},
    )
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_google_import_link_office_docx_file(
    client: AsyncClient, test_session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = await _login(client)
    async with test_session_factory() as db:
        admin = (
            await db.execute(select(User).where(User.email == settings.googly_admin_email))
        ).scalar_one()
        admin.google_oauth_tokens_enc = secret_vault.encrypt_json(
            {
                "access_token": "ya29.mock-office-token",
                "refresh_token": "1//mock-refresh",
                "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                "scopes": list(gdocs_service.BASE_GOOGLE_SCOPES),
                "email": "organizer@gdgkathmandu.org",
            }
        )
        await db.commit()

    docx_bytes = _make_docx([("Heading1", "Buildathon Brief"), ("", "Track leads report at 8 AM.")])
    real_async_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/files/1AmNaahPV3AtjS_8zLGjwdwiy4IRS98Xx"):
            if request.url.params.get("alt") == "media":
                return httpx.Response(200, content=docx_bytes)
            return httpx.Response(
                200,
                json={
                    "id": "1AmNaahPV3AtjS_8zLGjwdwiy4IRS98Xx",
                    "name": "Buildathon Brief.docx",
                    "mimeType": DOCX_MIME,
                    "webViewLink": "https://docs.google.com/document/d/1AmNaahPV3AtjS_8zLGjwdwiy4IRS98Xx/edit?rtpof=true&sd=true&tab=t.0",
                },
            )
        return httpx.Response(404, json={"error": "not mocked"})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        gdocs_service.httpx,
        "AsyncClient",
        lambda *args, **kwargs: real_async_client(*args, **{**kwargs, "transport": transport}),
    )

    resp = await client.post(
        "/api/v1/integrations/google/import-link",
        headers=headers,
        json={
            "url": "https://docs.google.com/document/d/1AmNaahPV3AtjS_8zLGjwdwiy4IRS98Xx/edit?rtpof=true&sd=true&tab=t.0",
            "tags": ["office"],
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["title"] == "Buildathon Brief"
    assert "# Buildathon Brief" in data["content_md"]
    assert "Track leads report at 8 AM." in data["content_md"]

