"""Extended Google Sheets capabilities shared by the in-app agent and the Googly MCP server.

Everything here goes through ``spreadsheets.batchUpdate`` / ``values.*`` using the same
OAuth (or workspace service account) credentials as the rest of the Google integration.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import User
from app.security import GooglyError
from app.services.google_docs import (
    GOOGLE_SHEETS_API,
    _quote_sheet_title,
    _raise_google_api_error,
    create_google_sheet,
    ensure_valid_google_oauth,
)

_ID_RE = re.compile(r"/d/([A-Za-z0-9_-]{10,})")
_CELL_RE = re.compile(r"^\$?([A-Za-z]*)\$?(\d*)$")


def _bad(detail: str) -> GooglyError:
    return GooglyError(status_code=422, detail=detail, code="INVALID_PARAMS")


def _file_id(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise _bad("'spreadsheet_id' is required")
    m = _ID_RE.search(raw)
    return m.group(1) if m else raw


# ---------------------------------------------------------------------------
# A1 helpers
# ---------------------------------------------------------------------------
def col_letters_to_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def parse_a1(range_a1: str | None) -> tuple[str | None, dict[str, int | None]]:
    """Parse ``Tab!A1:C5`` -> (tab, {startRowIndex, endRowIndex, startColumnIndex, endColumnIndex}).

    Unbounded sides (``A:C``, ``2:5``) are omitted (None) so the API treats them as open-ended.
    """
    raw = (range_a1 or "").strip()
    tab: str | None = None
    if "!" in raw:
        tab_part, raw = raw.rsplit("!", 1)
        tab = tab_part.strip().strip("'").replace("''", "'") or None
    grid: dict[str, int | None] = {
        "startRowIndex": None,
        "endRowIndex": None,
        "startColumnIndex": None,
        "endColumnIndex": None,
    }
    if not raw:
        return tab, grid
    parts = raw.split(":")
    if len(parts) > 2:
        raise _bad(f"Invalid A1 range '{range_a1}'")
    cells = []
    for part in parts:
        m = _CELL_RE.match(part.strip())
        if not m or not (m.group(1) or m.group(2)):
            raise _bad(f"Invalid A1 range '{range_a1}'")
        cells.append((m.group(1), m.group(2)))
    (c1, r1), (c2, r2) = cells[0], cells[-1]
    if c1:
        grid["startColumnIndex"] = col_letters_to_index(c1)
        grid["endColumnIndex"] = col_letters_to_index(c2 or c1) + 1
    if r1:
        grid["startRowIndex"] = int(r1) - 1
        grid["endRowIndex"] = int(r2 or r1)
    return tab, grid


def _hex_to_rgb(color: str) -> dict[str, float]:
    c = (color or "").strip().lstrip("#")
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", c):
        raise _bad(f"Invalid color '{color}'. Use hex like #FFE08A.")
    return {
        "red": int(c[0:2], 16) / 255,
        "green": int(c[2:4], 16) / 255,
        "blue": int(c[4:6], 16) / 255,
    }


# ---------------------------------------------------------------------------
# API plumbing
# ---------------------------------------------------------------------------
class _SheetsSession:
    def __init__(self, token: str, spreadsheet_id: str) -> None:
        self.id = spreadsheet_id
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        self.client = httpx.AsyncClient(timeout=30.0)
        self._tabs: list[dict[str, Any]] | None = None

    async def __aenter__(self) -> "_SheetsSession":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.client.aclose()

    async def tabs(self, refresh: bool = False) -> list[dict[str, Any]]:
        if self._tabs is None or refresh:
            resp = await self.client.get(
                f"{GOOGLE_SHEETS_API}/{self.id}",
                params={"fields": "sheets(properties(sheetId,title,index,gridProperties))"},
                headers=self.headers,
            )
            _raise_google_api_error(
                resp,
                service="Google Sheets",
                not_found_detail="Google Sheet not found or not shared with Googly",
                error_code="GOOGLE_SHEETS_ERROR",
            )
            self._tabs = [s["properties"] for s in resp.json().get("sheets", [])]
        return self._tabs

    async def tab(self, title: str | None) -> dict[str, Any]:
        tabs = await self.tabs()
        if not tabs:
            raise _bad("This spreadsheet has no tabs")
        if not title:
            return tabs[0]
        for t in tabs:
            if t["title"] == title:
                return t
        for t in tabs:
            if t["title"].lower() == title.lower():
                return t
        names = ", ".join(t["title"] for t in tabs)
        raise _bad(f"Tab '{title}' not found. Available tabs: {names}")

    async def grid(self, range_a1: str | None, default_tab: str | None = None) -> dict[str, Any]:
        tab_name, bounds = parse_a1(range_a1)
        tab = await self.tab(tab_name or default_tab)
        grid: dict[str, Any] = {"sheetId": tab["sheetId"]}
        grid.update({k: v for k, v in bounds.items() if v is not None})
        return grid

    async def batch_update(self, requests: list[dict[str, Any]]) -> dict[str, Any]:
        resp = await self.client.post(
            f"{GOOGLE_SHEETS_API}/{self.id}:batchUpdate",
            headers=self.headers,
            json={"requests": requests, "includeSpreadsheetInResponse": False},
        )
        _raise_google_api_error(
            resp,
            service="Google Sheets",
            not_found_detail="Google Sheet not found or not shared with Googly",
            error_code="GOOGLE_SHEETS_ERROR",
        )
        self._tabs = None
        return resp.json()


async def _open(db: AsyncSession, user: User, args: dict[str, Any]) -> _SheetsSession:
    oauth = await ensure_valid_google_oauth(db, user)
    return _SheetsSession(oauth["access_token"], _file_id(args.get("spreadsheet_id")))


def _sheet_link(spreadsheet_id: str, sheet_id: int | None = None) -> str:
    base = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
    return f"{base}#gid={sheet_id}" if sheet_id is not None else base


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------
async def _manage_tabs(db: AsyncSession, user: User, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "").lower()
    if action not in {"add", "rename", "delete", "duplicate"}:
        raise _bad("'action' must be one of add, rename, delete, duplicate")
    async with await _open(db, user, args) as s:
        if action == "add":
            title = str(args.get("new_title") or args.get("tab") or "").strip()
            if not title:
                raise _bad("'new_title' is required to add a tab")
            props: dict[str, Any] = {"title": title}
            if args.get("rows") or args.get("columns"):
                props["gridProperties"] = {
                    "rowCount": int(args.get("rows") or 1000),
                    "columnCount": int(args.get("columns") or 26),
                }
            out = await s.batch_update([{"addSheet": {"properties": props}}])
            added = out["replies"][0]["addSheet"]["properties"]
            return {
                "spreadsheet_id": s.id,
                "action": "add",
                "tab": added["title"],
                "web_view_link": _sheet_link(s.id, added["sheetId"]),
            }
        tab = await s.tab(str(args.get("tab") or "") or None)
        if action == "rename":
            new_title = str(args.get("new_title") or "").strip()
            if not new_title:
                raise _bad("'new_title' is required to rename a tab")
            await s.batch_update(
                [
                    {
                        "updateSheetProperties": {
                            "properties": {"sheetId": tab["sheetId"], "title": new_title},
                            "fields": "title",
                        }
                    }
                ]
            )
            return {"spreadsheet_id": s.id, "action": "rename", "tab": new_title, "previous": tab["title"]}
        if action == "delete":
            if len(await s.tabs()) <= 1:
                raise _bad("A spreadsheet must keep at least one tab")
            await s.batch_update([{"deleteSheet": {"sheetId": tab["sheetId"]}}])
            return {"spreadsheet_id": s.id, "action": "delete", "tab": tab["title"]}
        new_title = str(args.get("new_title") or f"Copy of {tab['title']}").strip()
        out = await s.batch_update(
            [{"duplicateSheet": {"sourceSheetId": tab["sheetId"], "newSheetName": new_title}}]
        )
        dup = out["replies"][0]["duplicateSheet"]["properties"]
        return {
            "spreadsheet_id": s.id,
            "action": "duplicate",
            "tab": dup["title"],
            "web_view_link": _sheet_link(s.id, dup["sheetId"]),
        }


async def _clear_range(db: AsyncSession, user: User, args: dict[str, Any]) -> dict[str, Any]:
    range_a1 = str(args.get("range_a1") or "").strip()
    if not range_a1:
        raise _bad("'range_a1' is required (e.g. 'Sheet1!A2:D100')")
    async with await _open(db, user, args) as s:
        resp = await s.client.post(
            f"{GOOGLE_SHEETS_API}/{s.id}/values/{quote(range_a1, safe='')}:clear",
            headers=s.headers,
            json={},
        )
        _raise_google_api_error(
            resp,
            service="Google Sheets",
            not_found_detail="Google Sheet not found or not shared with Googly",
            error_code="GOOGLE_SHEETS_ERROR",
        )
        return {"spreadsheet_id": s.id, "cleared_range": resp.json().get("clearedRange", range_a1)}


async def _batch_update_values(db: AsyncSession, user: User, args: dict[str, Any]) -> dict[str, Any]:
    data = args.get("data")
    if not isinstance(data, list) or not data:
        raise _bad("'data' must be a non-empty list of {range_a1, values}")
    body = []
    for item in data:
        if not isinstance(item, dict) or not item.get("range_a1") or not isinstance(item.get("values"), list):
            raise _bad("Each 'data' item needs 'range_a1' and a 2D 'values' array")
        body.append({"range": item["range_a1"], "values": item["values"]})
    async with await _open(db, user, args) as s:
        resp = await s.client.post(
            f"{GOOGLE_SHEETS_API}/{s.id}/values:batchUpdate",
            headers=s.headers,
            json={"valueInputOption": "USER_ENTERED", "data": body},
        )
        _raise_google_api_error(
            resp,
            service="Google Sheets",
            not_found_detail="Google Sheet not found or not shared with Googly",
            error_code="GOOGLE_SHEETS_ERROR",
        )
        out = resp.json()
        return {
            "spreadsheet_id": s.id,
            "total_updated_cells": int(out.get("totalUpdatedCells") or 0),
            "total_updated_ranges": len(out.get("responses", [])),
        }


async def _format(db: AsyncSession, user: User, args: dict[str, Any]) -> dict[str, Any]:
    async with await _open(db, user, args) as s:
        requests: list[dict[str, Any]] = []
        applied: list[str] = []
        range_a1 = str(args.get("range_a1") or "").strip() or None
        grid = await s.grid(range_a1, default_tab=str(args.get("tab") or "") or None)

        fmt: dict[str, Any] = {}
        fields: list[str] = []
        text_fmt: dict[str, Any] = {}
        if args.get("bold") is not None:
            text_fmt["bold"] = bool(args["bold"])
        if args.get("italic") is not None:
            text_fmt["italic"] = bool(args["italic"])
        if args.get("font_size"):
            text_fmt["fontSize"] = int(args["font_size"])
        if args.get("text_color"):
            text_fmt["foregroundColor"] = _hex_to_rgb(str(args["text_color"]))
        if text_fmt:
            fmt["textFormat"] = text_fmt
            fields.append("userEnteredFormat.textFormat")
            applied.append("text style")
        if args.get("background_color"):
            fmt["backgroundColor"] = _hex_to_rgb(str(args["background_color"]))
            fields.append("userEnteredFormat.backgroundColor")
            applied.append("background")
        if args.get("horizontal_alignment"):
            align = str(args["horizontal_alignment"]).upper()
            if align not in {"LEFT", "CENTER", "RIGHT"}:
                raise _bad("'horizontal_alignment' must be LEFT, CENTER or RIGHT")
            fmt["horizontalAlignment"] = align
            fields.append("userEnteredFormat.horizontalAlignment")
            applied.append("alignment")
        if args.get("wrap") is not None:
            fmt["wrapStrategy"] = "WRAP" if args["wrap"] else "CLIP"
            fields.append("userEnteredFormat.wrapStrategy")
            applied.append("wrap")
        if args.get("number_format_type"):
            ntype = str(args["number_format_type"]).upper()
            if ntype not in {"TEXT", "NUMBER", "PERCENT", "CURRENCY", "DATE", "TIME", "DATE_TIME", "SCIENTIFIC"}:
                raise _bad("Invalid 'number_format_type'")
            nf: dict[str, Any] = {"type": ntype}
            if args.get("number_format_pattern"):
                nf["pattern"] = str(args["number_format_pattern"])
            fmt["numberFormat"] = nf
            fields.append("userEnteredFormat.numberFormat")
            applied.append("number format")
        if fmt:
            requests.append(
                {"repeatCell": {"range": grid, "cell": {"userEnteredFormat": fmt}, "fields": ",".join(fields)}}
            )

        if args.get("borders"):
            side = {"style": "SOLID", "width": 1, "color": {"red": 0.6, "green": 0.6, "blue": 0.6}}
            requests.append(
                {
                    "updateBorders": {
                        "range": grid,
                        **{k: side for k in ("top", "bottom", "left", "right", "innerHorizontal", "innerVertical")},
                    }
                }
            )
            applied.append("borders")

        sheet_props: dict[str, Any] = {"sheetId": grid["sheetId"]}
        sheet_fields: list[str] = []
        if args.get("freeze_rows") is not None:
            sheet_props.setdefault("gridProperties", {})["frozenRowCount"] = int(args["freeze_rows"])
            sheet_fields.append("gridProperties.frozenRowCount")
            applied.append("frozen rows")
        if args.get("freeze_columns") is not None:
            sheet_props.setdefault("gridProperties", {})["frozenColumnCount"] = int(args["freeze_columns"])
            sheet_fields.append("gridProperties.frozenColumnCount")
            applied.append("frozen columns")
        if sheet_fields:
            requests.append(
                {"updateSheetProperties": {"properties": sheet_props, "fields": ",".join(sheet_fields)}}
            )

        if args.get("column_width_px"):
            requests.append(
                {
                    "updateDimensionProperties": {
                        "range": {
                            "sheetId": grid["sheetId"],
                            "dimension": "COLUMNS",
                            "startIndex": grid.get("startColumnIndex", 0),
                            "endIndex": grid.get("endColumnIndex", 26),
                        },
                        "properties": {"pixelSize": int(args["column_width_px"])},
                        "fields": "pixelSize",
                    }
                }
            )
            applied.append("column width")
        if args.get("auto_resize_columns"):
            requests.append(
                {
                    "autoResizeDimensions": {
                        "dimensions": {
                            "sheetId": grid["sheetId"],
                            "dimension": "COLUMNS",
                            "startIndex": grid.get("startColumnIndex", 0),
                            "endIndex": grid.get("endColumnIndex", 26),
                        }
                    }
                }
            )
            applied.append("auto-resized columns")

        if not requests:
            raise _bad("No formatting options given. Provide e.g. bold, background_color, freeze_rows.")
        await s.batch_update(requests)
        return {"spreadsheet_id": s.id, "range": range_a1 or "entire tab", "applied": applied}


async def _sort(db: AsyncSession, user: User, args: dict[str, Any]) -> dict[str, Any]:
    range_a1 = str(args.get("range_a1") or "").strip()
    sort_col = args.get("sort_column")
    if not range_a1 or sort_col in (None, ""):
        raise _bad("'range_a1' and 'sort_column' are required")
    async with await _open(db, user, args) as s:
        grid = await s.grid(range_a1)
        if isinstance(sort_col, int) or str(sort_col).isdigit():
            col_idx = int(sort_col) - 1
        else:
            col_idx = col_letters_to_index(str(sort_col))
        start_col = grid.get("startColumnIndex", 0)
        if col_idx < start_col:
            raise _bad("'sort_column' must be inside the range")
        if args.get("has_header", True):
            grid["startRowIndex"] = grid.get("startRowIndex", 0) + 1
        await s.batch_update(
            [
                {
                    "sortRange": {
                        "range": grid,
                        "sortSpecs": [
                            {
                                "dimensionIndex": col_idx,
                                "sortOrder": "DESCENDING" if args.get("descending") else "ASCENDING",
                            }
                        ],
                    }
                }
            ]
        )
        return {"spreadsheet_id": s.id, "sorted_range": range_a1, "descending": bool(args.get("descending"))}


async def _find_replace(db: AsyncSession, user: User, args: dict[str, Any]) -> dict[str, Any]:
    find = str(args.get("find") or "")
    if not find:
        raise _bad("'find' is required")
    async with await _open(db, user, args) as s:
        req: dict[str, Any] = {
            "find": find,
            "replacement": str(args.get("replace") or ""),
            "matchCase": bool(args.get("match_case", False)),
            "matchEntireCell": bool(args.get("match_entire_cell", False)),
        }
        if args.get("tab"):
            req["sheetId"] = (await s.tab(str(args["tab"])))["sheetId"]
        else:
            req["allSheets"] = True
        out = await s.batch_update([{"findReplace": req}])
        res = out["replies"][0].get("findReplace", {})
        return {
            "spreadsheet_id": s.id,
            "occurrences_changed": int(res.get("occurrencesChanged") or 0),
            "values_changed": int(res.get("valuesChanged") or 0),
            "rows_changed": int(res.get("rowsChanged") or 0),
        }


async def _dimension(db: AsyncSession, user: User, args: dict[str, Any]) -> dict[str, Any]:
    action = str(args.get("action") or "").lower()
    dim = str(args.get("dimension") or "ROWS").upper()
    if action not in {"insert", "delete"} or dim not in {"ROWS", "COLUMNS"}:
        raise _bad("'action' must be insert|delete and 'dimension' ROWS|COLUMNS")
    start = int(args.get("start") or 0)
    count = int(args.get("count") or 1)
    if start < 1 or count < 1:
        raise _bad("'start' (1-based) and 'count' must be positive")
    async with await _open(db, user, args) as s:
        tab = await s.tab(str(args.get("tab") or "") or None)
        rng = {
            "sheetId": tab["sheetId"],
            "dimension": dim,
            "startIndex": start - 1,
            "endIndex": start - 1 + count,
        }
        if action == "insert":
            await s.batch_update([{"insertDimension": {"range": rng, "inheritFromBefore": start > 1}}])
        else:
            await s.batch_update([{"deleteDimension": {"range": rng}}])
        return {
            "spreadsheet_id": s.id,
            "tab": tab["title"],
            "action": action,
            "dimension": dim.lower(),
            "start": start,
            "count": count,
        }


_CHART_TYPES = {"COLUMN", "BAR", "LINE", "AREA", "SCATTER", "PIE"}


async def _add_chart(db: AsyncSession, user: User, args: dict[str, Any]) -> dict[str, Any]:
    chart_type = str(args.get("chart_type") or "COLUMN").upper()
    if chart_type not in _CHART_TYPES:
        raise _bad(f"'chart_type' must be one of {', '.join(sorted(_CHART_TYPES))}")
    data_range = str(args.get("data_range") or "").strip()
    if not data_range:
        raise _bad("'data_range' is required, header row included (e.g. 'Sheet1!A1:C8')")
    async with await _open(db, user, args) as s:
        g = await s.grid(data_range)
        if g.get("startColumnIndex") is None or g.get("endColumnIndex") is None:
            raise _bad("'data_range' needs explicit columns, e.g. 'Sheet1!A1:C8'")
        c0, c1 = g["startColumnIndex"], g["endColumnIndex"]
        if c1 - c0 < 2:
            raise _bad("A chart needs at least two columns: categories + one data series")

        def col_range(ci: int) -> dict[str, Any]:
            return {"sourceRange": {"sources": [{**g, "startColumnIndex": ci, "endColumnIndex": ci + 1}]}}

        title = str(args.get("title") or "").strip()
        if chart_type == "PIE":
            spec: dict[str, Any] = {
                "title": title,
                "pieChart": {
                    "legendPosition": "RIGHT_LEGEND",
                    "domain": col_range(c0),
                    "series": col_range(c0 + 1),
                },
            }
        else:
            spec = {
                "title": title,
                "basicChart": {
                    "chartType": chart_type,
                    "legendPosition": "BOTTOM_LEGEND",
                    "headerCount": 1,
                    "axis": [
                        {"position": "BOTTOM_AXIS", "title": str(args.get("x_axis_title") or "")},
                        {"position": "LEFT_AXIS", "title": str(args.get("y_axis_title") or "")},
                    ],
                    "domains": [{"domain": col_range(c0)}],
                    "series": [
                        {"series": col_range(ci), "targetAxis": "LEFT_AXIS"} for ci in range(c0 + 1, c1)
                    ],
                },
            }
        anchor_tab_title = parse_a1(data_range)[0]
        anchor_grid = await s.grid(str(args.get("anchor_cell") or "H2"), default_tab=anchor_tab_title)
        out = await s.batch_update(
            [
                {
                    "addChart": {
                        "chart": {
                            "spec": spec,
                            "position": {
                                "overlayPosition": {
                                    "anchorCell": {
                                        "sheetId": anchor_grid["sheetId"],
                                        "rowIndex": anchor_grid.get("startRowIndex", 1),
                                        "columnIndex": anchor_grid.get("startColumnIndex", 7),
                                    },
                                    "widthPixels": 600,
                                    "heightPixels": 371,
                                }
                            },
                        }
                    }
                }
            ]
        )
        chart_id = out["replies"][0]["addChart"]["chart"]["chartId"]
        return {
            "spreadsheet_id": s.id,
            "chart_id": chart_id,
            "chart_type": chart_type,
            "web_view_link": _sheet_link(s.id, anchor_grid["sheetId"]),
        }


async def _dropdown(db: AsyncSession, user: User, args: dict[str, Any]) -> dict[str, Any]:
    range_a1 = str(args.get("range_a1") or "").strip()
    options = [str(o) for o in (args.get("options") or []) if str(o).strip()]
    if not range_a1 or not options:
        raise _bad("'range_a1' and a non-empty 'options' list are required")
    async with await _open(db, user, args) as s:
        grid = await s.grid(range_a1)
        await s.batch_update(
            [
                {
                    "setDataValidation": {
                        "range": grid,
                        "rule": {
                            "condition": {
                                "type": "ONE_OF_LIST",
                                "values": [{"userEnteredValue": o} for o in options],
                            },
                            "showCustomUi": True,
                            "strict": bool(args.get("strict", True)),
                        },
                    }
                }
            ]
        )
        return {"spreadsheet_id": s.id, "range": range_a1, "options": options}


async def _create(db: AsyncSession, user: User, args: dict[str, Any]) -> dict[str, Any]:
    return await create_google_sheet(
        db,
        user,
        title=str(args.get("title") or "Googly Spreadsheet"),
        headers=args.get("headers"),
        rows=args.get("rows"),
        sheet_title=str(args.get("sheet_title") or "Sheet1"),
    )


# ---------------------------------------------------------------------------
# Tool catalogue
# ---------------------------------------------------------------------------
_SID = {"type": "string", "description": "Google Sheet ID or full docs.google.com URL"}
_TAB = {"type": "string", "description": "Tab name (defaults to the first tab)"}

SHEET_TOOLS: list[dict[str, Any]] = [
    {
        "name": "create_google_sheet",
        "scope": "kb:write",
        "description": "Create a new Google Sheet with optional header row and initial rows.",
        "schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Spreadsheet title"},
                "sheet_title": {"type": "string", "description": "First tab name (default 'Sheet1')"},
                "headers": {"type": "array", "items": {"type": "string"}},
                "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
            },
            "required": ["title"],
        },
        "run": _create,
    },
    {
        "name": "manage_google_sheet_tabs",
        "scope": "kb:write",
        "description": "Add, rename, delete or duplicate a tab (worksheet) in a Google Sheet.",
        "schema": {
            "type": "object",
            "properties": {
                "spreadsheet_id": _SID,
                "action": {"type": "string", "enum": ["add", "rename", "delete", "duplicate"]},
                "tab": {"type": "string", "description": "Existing tab to rename/delete/duplicate"},
                "new_title": {"type": "string", "description": "Title for the new/renamed/duplicated tab"},
            },
            "required": ["spreadsheet_id", "action"],
        },
        "run": _manage_tabs,
    },
    {
        "name": "batch_update_google_sheet_values",
        "scope": "kb:write",
        "description": "Write several A1 ranges in one call (formulas allowed, e.g. '=SUM(B2:B9)').",
        "schema": {
            "type": "object",
            "properties": {
                "spreadsheet_id": _SID,
                "data": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "range_a1": {"type": "string"},
                            "values": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                        },
                        "required": ["range_a1", "values"],
                    },
                },
            },
            "required": ["spreadsheet_id", "data"],
        },
        "run": _batch_update_values,
    },
    {
        "name": "clear_google_sheet_range",
        "scope": "kb:write",
        "description": "Clear all values in an A1 range (formatting is kept).",
        "schema": {
            "type": "object",
            "properties": {"spreadsheet_id": _SID, "range_a1": {"type": "string", "description": "e.g. 'Sheet1!A2:D100'"}},
            "required": ["spreadsheet_id", "range_a1"],
        },
        "run": _clear_range,
    },
    {
        "name": "format_google_sheet",
        "scope": "kb:write",
        "description": (
            "Format cells: bold/italic, font size, colors (hex), alignment, wrap, number/date/currency "
            "format, borders, frozen header rows/columns, column widths, auto-resize."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "spreadsheet_id": _SID,
                "range_a1": {"type": "string", "description": "e.g. 'Sheet1!A1:F1' for a header row"},
                "tab": _TAB,
                "bold": {"type": "boolean"},
                "italic": {"type": "boolean"},
                "font_size": {"type": "integer"},
                "text_color": {"type": "string", "description": "Hex like #1A73E8"},
                "background_color": {"type": "string", "description": "Hex like #E8F0FE"},
                "horizontal_alignment": {"type": "string", "enum": ["LEFT", "CENTER", "RIGHT"]},
                "wrap": {"type": "boolean"},
                "number_format_type": {
                    "type": "string",
                    "enum": ["TEXT", "NUMBER", "PERCENT", "CURRENCY", "DATE", "TIME", "DATE_TIME", "SCIENTIFIC"],
                },
                "number_format_pattern": {"type": "string", "description": "e.g. 'NPR #,##0' or 'yyyy-mm-dd'"},
                "borders": {"type": "boolean"},
                "freeze_rows": {"type": "integer"},
                "freeze_columns": {"type": "integer"},
                "column_width_px": {"type": "integer"},
                "auto_resize_columns": {"type": "boolean"},
            },
            "required": ["spreadsheet_id"],
        },
        "run": _format,
    },
    {
        "name": "sort_google_sheet_range",
        "scope": "kb:write",
        "description": "Sort a range by one column (letter like 'C' or 1-based number).",
        "schema": {
            "type": "object",
            "properties": {
                "spreadsheet_id": _SID,
                "range_a1": {"type": "string", "description": "Whole table, e.g. 'Sheet1!A1:F50'"},
                "sort_column": {"type": "string"},
                "descending": {"type": "boolean", "default": False},
                "has_header": {"type": "boolean", "default": True},
            },
            "required": ["spreadsheet_id", "range_a1", "sort_column"],
        },
        "run": _sort,
    },
    {
        "name": "find_replace_google_sheet",
        "scope": "kb:write",
        "description": "Find and replace text across a tab (or the whole spreadsheet).",
        "schema": {
            "type": "object",
            "properties": {
                "spreadsheet_id": _SID,
                "find": {"type": "string"},
                "replace": {"type": "string"},
                "tab": _TAB,
                "match_case": {"type": "boolean", "default": False},
                "match_entire_cell": {"type": "boolean", "default": False},
            },
            "required": ["spreadsheet_id", "find"],
        },
        "run": _find_replace,
    },
    {
        "name": "modify_google_sheet_dimension",
        "scope": "kb:write",
        "description": "Insert or delete rows/columns. 'start' is 1-based (row number or column index).",
        "schema": {
            "type": "object",
            "properties": {
                "spreadsheet_id": _SID,
                "tab": _TAB,
                "action": {"type": "string", "enum": ["insert", "delete"]},
                "dimension": {"type": "string", "enum": ["ROWS", "COLUMNS"], "default": "ROWS"},
                "start": {"type": "integer"},
                "count": {"type": "integer", "default": 1},
            },
            "required": ["spreadsheet_id", "action", "start"],
        },
        "run": _dimension,
    },
    {
        "name": "add_google_sheet_chart",
        "scope": "kb:write",
        "description": (
            "Add a chart (COLUMN, BAR, LINE, AREA, SCATTER, PIE). Data range includes the header row: "
            "first column = categories, remaining columns = series."
        ),
        "schema": {
            "type": "object",
            "properties": {
                "spreadsheet_id": _SID,
                "data_range": {"type": "string", "description": "e.g. 'Sheet1!A1:C8'"},
                "chart_type": {"type": "string", "enum": sorted(_CHART_TYPES), "default": "COLUMN"},
                "title": {"type": "string"},
                "x_axis_title": {"type": "string"},
                "y_axis_title": {"type": "string"},
                "anchor_cell": {"type": "string", "description": "Top-left cell for the chart (default H2)"},
            },
            "required": ["spreadsheet_id", "data_range"],
        },
        "run": _add_chart,
    },
    {
        "name": "add_google_sheet_dropdown",
        "scope": "kb:write",
        "description": "Turn a range into a dropdown list (e.g. a Status column: Todo / Doing / Done).",
        "schema": {
            "type": "object",
            "properties": {
                "spreadsheet_id": _SID,
                "range_a1": {"type": "string"},
                "options": {"type": "array", "items": {"type": "string"}},
                "strict": {"type": "boolean", "default": True},
            },
            "required": ["spreadsheet_id", "range_a1", "options"],
        },
        "run": _dropdown,
    },
]

SHEET_TOOLS_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in SHEET_TOOLS}


async def run_sheet_tool(
    db: AsyncSession, user: User, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    tool = SHEET_TOOLS_BY_NAME.get(name)
    if tool is None:
        raise GooglyError(status_code=404, detail=f"Unknown sheet tool '{name}'", code="UNKNOWN_TOOL")
    return await tool["run"](db, user, args or {})
