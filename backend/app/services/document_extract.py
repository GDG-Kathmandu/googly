"""Turn uploaded / downloaded files into clean Markdown for the knowledge base.

Supported: PDF, DOCX, PPTX, XLSX, CSV/TSV, HTML, Markdown, plain text and JSON.
DOCX/PPTX/XLSX are parsed straight from the OOXML zip so no heavy dependency is needed;
PDF uses ``pypdf``.
"""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

from app.security import GooglyError

MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_EXTRACTED_CHARS = 1_500_000

SUPPORTED_EXTENSIONS = (
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
    ".csv",
    ".tsv",
    ".html",
    ".htm",
    ".md",
    ".markdown",
    ".txt",
    ".json",
)

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


@dataclass
class ExtractedDocument:
    title: str
    content_md: str
    kind: str


def _fail(detail: str, code: str = "UNSUPPORTED_DOCUMENT") -> GooglyError:
    return GooglyError(status_code=422, detail=detail, code=code)


def _title_from_filename(filename: str) -> str:
    stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", (filename or "").strip())
    stem = re.sub(r"[_]+", " ", stem).strip()
    return stem[:200] or "Untitled document"


def _md_table(rows: list[list[str]]) -> str:
    rows = [[(c or "").replace("\n", " ").replace("|", "\\|").strip() for c in r] for r in rows]
    rows = [r for r in rows if any(r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    header, body = rows[0], rows[1:]
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(["---"] * width) + " |"]
    lines += ["| " + " | ".join(r) + " |" for r in body]
    return "\n".join(lines)


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------
def _docx_paragraph(p: ET.Element, numbered_levels: dict[str, str]) -> str:
    style_el = p.find(f"{_W}pPr/{_W}pStyle")
    style = (style_el.get(f"{_W}val") if style_el is not None else "") or ""
    parts: list[str] = []
    for node in p.iter():
        if node.tag == f"{_W}t" and node.text:
            parts.append(node.text)
        elif node.tag == f"{_W}tab":
            parts.append(" ")
        elif node.tag in (f"{_W}br", f"{_W}cr"):
            parts.append("\n")
    text = "".join(parts).strip()
    if not text:
        return ""
    m = re.match(r"(?i)^heading\s*([1-6])$", style) or re.match(r"(?i)^heading([1-6])$", style)
    if m:
        return f"{'#' * int(m.group(1))} {text}"
    if style.lower() == "title":
        return f"# {text}"
    if p.find(f"{_W}pPr/{_W}numPr") is not None or style.lower().startswith("listparagraph"):
        ilvl_el = p.find(f"{_W}pPr/{_W}numPr/{_W}ilvl")
        level = int(ilvl_el.get(f"{_W}val", "0")) if ilvl_el is not None else 0
        return f"{'  ' * level}- {text}"
    return text


def _docx_table(tbl: ET.Element) -> str:
    rows: list[list[str]] = []
    for tr in tbl.findall(f"{_W}tr"):
        row: list[str] = []
        for tc in tr.findall(f"{_W}tc"):
            cell = " ".join(
                "".join(t.text or "" for t in p.iter(f"{_W}t")).strip()
                for p in tc.iter(f"{_W}p")
            ).strip()
            row.append(cell)
        rows.append(row)
    return _md_table(rows)


def extract_docx(data: bytes) -> str:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        root = ET.fromstring(zf.read("word/document.xml"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
        raise _fail("That file doesn't look like a valid Word (.docx) document.") from exc
    body = root.find(f"{_W}body")
    if body is None:
        return ""
    blocks: list[str] = []
    for child in body:
        if child.tag == f"{_W}p":
            line = _docx_paragraph(child, {})
            if line:
                blocks.append(line)
        elif child.tag == f"{_W}tbl":
            table = _docx_table(child)
            if table:
                blocks.append(table)
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# PPTX
# ---------------------------------------------------------------------------
def extract_pptx(data: bytes) -> str:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise _fail("That file doesn't look like a valid PowerPoint (.pptx) deck.") from exc
    slide_names = sorted(
        (n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
        key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1]).group(1)),  # type: ignore[union-attr]
    )
    out: list[str] = []
    for idx, name in enumerate(slide_names, start=1):
        try:
            root = ET.fromstring(zf.read(name))
        except ET.ParseError:
            continue
        paras: list[str] = []
        for p in root.iter(f"{_A}p"):
            text = "".join(t.text or "" for t in p.iter(f"{_A}t")).strip()
            if text:
                paras.append(text)
        if paras:
            out.append(f"## Slide {idx}\n\n" + "\n\n".join(paras))
    return "\n\n".join(out)


# ---------------------------------------------------------------------------
# XLSX
# ---------------------------------------------------------------------------
def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref or "")
    n = 0
    for ch in letters.group(0) if letters else "A":
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def extract_xlsx(data: bytes) -> str:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise _fail("That file doesn't look like a valid Excel (.xlsx) workbook.") from exc

    shared: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
        try:
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot.findall(f"{_S}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{_S}t")))
        except ET.ParseError:
            pass

    sheet_titles: dict[str, str] = {}
    try:
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        for i, sh in enumerate(wb.iter(f"{_S}sheet"), start=1):
            sheet_titles[f"xl/worksheets/sheet{i}.xml"] = sh.get("name") or f"Sheet {i}"
    except (KeyError, ET.ParseError):
        pass

    sheet_names = sorted(
        (n for n in zf.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
        key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1]).group(1)),  # type: ignore[union-attr]
    )
    out: list[str] = []
    for name in sheet_names:
        try:
            root = ET.fromstring(zf.read(name))
        except ET.ParseError:
            continue
        rows: list[list[str]] = []
        for row in root.iter(f"{_S}row"):
            cells: dict[int, str] = {}
            for c in row.findall(f"{_S}c"):
                v = c.find(f"{_S}v")
                kind = c.get("t")
                if kind == "inlineStr":
                    val = "".join(t.text or "" for t in c.iter(f"{_S}t"))
                elif v is None or v.text is None:
                    val = ""
                elif kind == "s":
                    try:
                        val = shared[int(v.text)]
                    except (ValueError, IndexError):
                        val = ""
                else:
                    val = v.text
                cells[_col_index(c.get("r", "A1"))] = val
            if cells:
                width = max(cells) + 1
                rows.append([cells.get(i, "") for i in range(width)])
        table = _md_table(rows)
        if table:
            out.append(f"## {sheet_titles.get(name, name)}\n\n{table}")
    return "\n\n".join(out)


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------
def extract_pdf(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise _fail("PDF support isn't installed on this server.", "PDF_UNAVAILABLE") from exc
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                raise _fail("That PDF is password protected.")
        pages: list[str] = []
        for idx, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            text = re.sub(r"[ \t]+\n", "\n", text)
            text = re.sub(r"\n{3,}", "\n\n", text)
            if text:
                pages.append(f"## Page {idx}\n\n{text}")
        return "\n\n".join(pages)
    except GooglyError:
        raise
    except Exception as exc:
        raise _fail("Could not read that PDF. It may be corrupted.") from exc


# ---------------------------------------------------------------------------
# HTML / text
# ---------------------------------------------------------------------------
class _HtmlToMd(HTMLParser):
    _SKIP = {"script", "style", "noscript", "head", "svg"}
    _BLOCK = {"p", "div", "section", "article", "br", "tr", "ul", "ol", "table"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0
        self._href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip += 1
            return
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.out.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in self._BLOCK:
            self.out.append("\n\n" if tag != "br" else "\n")
        elif tag == "a":
            self._href = dict(attrs).get("href")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag == "a" and self._href:
            self.out.append(f" ({self._href})")
            self._href = None
        elif tag in {"td", "th"}:
            self.out.append(" | ")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.out.append(data)


def extract_html(text: str) -> str:
    parser = _HtmlToMd()
    parser.feed(text)
    md = "".join(parser.out)
    md = re.sub(r"[ \t]+", " ", md)
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def extract_delimited(text: str, delimiter: str) -> str:
    rows = [list(r) for r in csv.reader(io.StringIO(text), delimiter=delimiter)]
    return _md_table(rows)


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------
def sniff_kind(filename: str, content_type: str | None, data: bytes) -> str:
    name = (filename or "").lower()
    ctype = (content_type or "").lower()
    if data[:5] == b"%PDF-" or name.endswith(".pdf") or "pdf" in ctype:
        return "pdf"
    if data[:2] == b"PK":
        if name.endswith(".docx") or ctype == DOCX_MIME:
            return "docx"
        if name.endswith(".pptx") or ctype == PPTX_MIME:
            return "pptx"
        if name.endswith(".xlsx") or ctype == XLSX_MIME:
            return "xlsx"
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except zipfile.BadZipFile:
            return "unknown"
        if "word/document.xml" in names:
            return "docx"
        if any(n.startswith("ppt/slides/") for n in names):
            return "pptx"
        if "xl/workbook.xml" in names:
            return "xlsx"
        return "unknown"
    for ext, kind in (
        (".csv", "csv"),
        (".tsv", "tsv"),
        (".html", "html"),
        (".htm", "html"),
        (".md", "text"),
        (".markdown", "text"),
        (".txt", "text"),
        (".json", "json"),
    ):
        if name.endswith(ext):
            return kind
    if "html" in ctype:
        return "html"
    if ctype.startswith("text/"):
        return "text"
    if ctype == "application/json":
        return "json"
    return "unknown"


def extract_document(filename: str, content_type: str | None, data: bytes) -> ExtractedDocument:
    if not data:
        raise _fail("That file is empty.", "EMPTY_DOCUMENT")
    if len(data) > MAX_UPLOAD_BYTES:
        raise GooglyError(
            status_code=413,
            detail=f"File is too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB).",
            code="DOCUMENT_TOO_LARGE",
        )
    kind = sniff_kind(filename, content_type, data)
    if kind == "pdf":
        md = extract_pdf(data)
    elif kind == "docx":
        md = extract_docx(data)
    elif kind == "pptx":
        md = extract_pptx(data)
    elif kind == "xlsx":
        md = extract_xlsx(data)
    elif kind == "csv":
        md = extract_delimited(_decode_text(data), ",")
    elif kind == "tsv":
        md = extract_delimited(_decode_text(data), "\t")
    elif kind == "html":
        md = extract_html(_decode_text(data))
    elif kind == "json":
        text = _decode_text(data)
        try:
            md = "```json\n" + json.dumps(json.loads(text), indent=2, ensure_ascii=False) + "\n```"
        except ValueError:
            md = text
    elif kind == "text":
        md = _decode_text(data)
    else:
        raise _fail(
            "Unsupported file type. Upload a PDF, Word, PowerPoint, Excel, CSV, HTML, "
            "Markdown or text file."
        )

    md = md.replace("\r\n", "\n").replace("\x00", "").strip()
    if len(md) > MAX_EXTRACTED_CHARS:
        md = md[:MAX_EXTRACTED_CHARS].rstrip() + "\n\n_(truncated)_"
    if not md:
        raise _fail(
            "No readable text found in that file. Scanned/image-only PDFs aren't supported yet.",
            "NO_EXTRACTABLE_TEXT",
        )
    return ExtractedDocument(title=_title_from_filename(filename), content_md=md, kind=kind)
