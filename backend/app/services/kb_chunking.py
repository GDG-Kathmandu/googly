"""Chunk-level RAG for the knowledge base.

Long documents (especially uploaded PDFs/Word files) are split on their heading structure
into overlapping, retrieval-sized chunks. Every chunk is embedded with a contextual header
(``Document title > Section``) so a question can be matched to the exact passage instead of
one truncated whole-document vector. Unchanged chunks reuse their stored vector on re-sync.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import KbChunk, KbDocument, User

logger = logging.getLogger("googly.kb_chunking")

TARGET_CHARS = 1100
MAX_CHARS = 1600
OVERLAP_CHARS = 160
MIN_CHUNK_CHARS = 60
MAX_EMBEDDED_CHUNKS = 400
EMBED_CONCURRENCY = 4

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_SENTENCE_RE = re.compile(r"(?<=[.!?।])\s+")


@dataclass
class TextChunk:
    index: int
    heading: str
    content: str

    @property
    def embed_text(self) -> str:
        return self.content

    def hash_for(self, title: str) -> str:
        raw = f"{title}\x1f{self.heading}\x1f{self.content}".encode()
        return hashlib.sha256(raw).hexdigest()


def _split_long_paragraph(par: str) -> list[str]:
    if len(par) <= MAX_CHARS:
        return [par]
    pieces: list[str] = []
    buf = ""
    for sent in _SENTENCE_RE.split(par):
        if len(sent) > MAX_CHARS:  # no punctuation: hard split on whitespace
            if buf:
                pieces.append(buf.strip())
                buf = ""
            words, cur = sent.split(" "), ""
            for w in words:
                if len(cur) + len(w) + 1 > TARGET_CHARS and cur:
                    pieces.append(cur.strip())
                    cur = ""
                cur += w + " "
            if cur.strip():
                pieces.append(cur.strip())
            continue
        if len(buf) + len(sent) + 1 > TARGET_CHARS and buf:
            pieces.append(buf.strip())
            buf = ""
        buf += sent + " "
    if buf.strip():
        pieces.append(buf.strip())
    return pieces


def _tail_overlap(text: str) -> str:
    if len(text) <= OVERLAP_CHARS:
        return ""
    tail = text[-OVERLAP_CHARS:]
    cut = tail.find(" ")
    return tail[cut + 1 :].strip() if cut != -1 else tail.strip()


def chunk_markdown(content_md: str) -> list[TextChunk]:
    """Split markdown into heading-aware chunks (~1.1k chars, ~160 char overlap)."""
    text = (content_md or "").replace("\r\n", "\n").strip()
    if not text:
        return []

    # 1) sections keyed by heading path
    sections: list[tuple[str, list[str]]] = []
    path: list[tuple[int, str]] = []
    current: list[str] = []
    in_fence = False

    def flush(heading: str) -> None:
        body = "\n".join(current).strip()
        if body:
            sections.append((heading, [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]))

    heading_label = ""
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            in_fence = not in_fence
        m = None if in_fence else _HEADING_RE.match(line)
        if m:
            flush(heading_label)
            current = []
            level, title = len(m.group(1)), m.group(2).strip()
            path = [(lv, t) for lv, t in path if lv < level] + [(level, title)]
            heading_label = " > ".join(t for _, t in path)
        else:
            current.append(line)
    flush(heading_label)

    # 2) pack paragraphs of each section into chunks
    chunks: list[TextChunk] = []
    for heading, paragraphs in sections:
        expanded: list[str] = []
        for par in paragraphs:
            expanded.extend(_split_long_paragraph(par))
        buf = ""
        prev_tail = ""
        for par in expanded:
            if buf and len(buf) + len(par) + 2 > TARGET_CHARS:
                chunks.append(TextChunk(len(chunks), heading, buf.strip()))
                prev_tail = _tail_overlap(buf)
                buf = prev_tail + ("\n\n" if prev_tail else "")
            buf += (par if not buf or buf.endswith("\n\n") else "\n\n" + par)
        if buf.strip() and buf.strip() != prev_tail:
            chunks.append(TextChunk(len(chunks), heading, buf.strip()))

    # 3) merge tiny trailing fragments into their neighbour
    merged: list[TextChunk] = []
    for ch in chunks:
        if (
            merged
            and len(ch.content) < MIN_CHUNK_CHARS
            and merged[-1].heading == ch.heading
            and len(merged[-1].content) + len(ch.content) < MAX_CHARS
        ):
            merged[-1].content += "\n\n" + ch.content
        else:
            merged.append(ch)
    for i, ch in enumerate(merged):
        ch.index = i
    return merged


def contextual_text(doc_title: str, chunk: TextChunk) -> str:
    head = doc_title.strip()
    if chunk.heading:
        head = f"{head} > {chunk.heading}"
    return f"{head}\n\n{chunk.content}"


def _needs_embedding(chunks: list[TextChunk], hashes: list[str], reusable: dict) -> bool:
    return any(h not in reusable for h in hashes) and bool(chunks)


async def index_document_chunks(
    db: AsyncSession,
    doc: KbDocument,
    user: User | None = None,
    *,
    force: bool = False,
    commit: bool = True,
) -> int:
    """(Re)build chunk rows + embeddings for ``doc``. Returns number of chunks stored."""
    from app.services.embeddings import _resolve_embedding_credentials, embed_text

    target_model = (settings.embedding_model or "gemini-embedding-001").strip()
    new_chunks = chunk_markdown(doc.content_md)

    res = await db.execute(select(KbChunk).where(KbChunk.doc_id == doc.id))
    existing = list(res.scalars().all())

    wanted_hashes = [c.hash_for(doc.title) for c in new_chunks]
    existing_hashes = [c.content_hash for c in sorted(existing, key=lambda c: c.chunk_index)]
    all_embedded = bool(existing) and all(
        c.embedding_json and c.embedding_model == target_model for c in existing
    )
    if not force and wanted_hashes == existing_hashes and all_embedded:
        return len(existing)
    if not new_chunks:
        if existing:
            await db.execute(delete(KbChunk).where(KbChunk.doc_id == doc.id))
            if commit:
                await db.commit()
        return 0

    reusable: dict[str, tuple[str, str]] = {
        c.content_hash: (c.embedding_json, c.embedding_model)  # type: ignore[misc]
        for c in existing
        if c.embedding_json and c.embedding_model == target_model and not force
    }

    sem = asyncio.Semaphore(EMBED_CONCURRENCY)
    # Resolve credentials once: the shared AsyncSession can't be used by parallel tasks.
    credentials = await _resolve_embedding_credentials(db, user) if _needs_embedding(
        new_chunks, wanted_hashes, reusable
    ) else None

    async def embed_one(chunk: TextChunk) -> tuple[str, str] | None:
        async with sem:
            out = await embed_text(
                db,
                user,
                contextual_text(doc.title, chunk),
                task_type="RETRIEVAL_DOCUMENT",
                title=doc.title,
                credentials=credentials,
            )
        if out is None:
            return None
        vec, model = out
        return json.dumps([round(float(x), 6) for x in vec], separators=(",", ":")), model

    results: dict[int, tuple[str, str] | None] = {}
    pending: list[TextChunk] = []
    for chunk, h in zip(new_chunks, wanted_hashes):
        if h in reusable:
            results[chunk.index] = reusable[h]
        elif len(pending) < MAX_EMBEDDED_CHUNKS:
            pending.append(chunk)
        else:
            results[chunk.index] = None
    if pending and credentials is None:
        for chunk in pending:
            results[chunk.index] = None
        pending = []
    if pending:
        embedded = await asyncio.gather(*(embed_one(c) for c in pending), return_exceptions=True)
        for chunk, val in zip(pending, embedded):
            results[chunk.index] = None if isinstance(val, BaseException) else val

    await db.execute(delete(KbChunk).where(KbChunk.doc_id == doc.id))
    for chunk, h in zip(new_chunks, wanted_hashes):
        emb = results.get(chunk.index)
        db.add(
            KbChunk(
                doc_id=doc.id,
                chunk_index=chunk.index,
                heading=chunk.heading[:500],
                content=chunk.content,
                content_hash=h,
                embedding_json=emb[0] if emb else None,
                embedding_model=emb[1] if emb else None,
            )
        )
    if commit:
        await db.commit()
    else:
        await db.flush()
    return len(new_chunks)


@dataclass
class ChunkMatch:
    similarity: float
    heading: str
    content: str


async def best_chunk_matches(
    db: AsyncSession,
    doc_ids: list[str],
    query_embedding: list[float],
    model: str,
) -> dict[str, ChunkMatch]:
    """Return the most similar chunk per document for a query vector."""
    from app.services.embeddings import cosine_similarity

    if not doc_ids or not query_embedding:
        return {}
    res = await db.execute(
        select(KbChunk).where(KbChunk.doc_id.in_(doc_ids), KbChunk.embedding_model == model)
    )
    best: dict[str, ChunkMatch] = {}
    for chunk in res.scalars().all():
        vec = chunk.embedding_vector
        if vec is None or len(vec) != len(query_embedding):
            continue
        sim = cosine_similarity(query_embedding, vec)
        cur = best.get(chunk.doc_id)
        if cur is None or sim > cur.similarity:
            best[chunk.doc_id] = ChunkMatch(sim, chunk.heading, chunk.content)
    return best
