from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from sqlalchemy import select

import app.services.google_docs as gdocs_service
import app.services.sheets_tools as sheets_tools
from app.config import settings
from app.models import User
from app.security import GooglyError, secret_vault


def test_a1_helpers() -> None:
    assert sheets_tools.col_letters_to_index("A") == 0
    assert sheets_tools.col_letters_to_index("Z") == 25
    assert sheets_tools.col_letters_to_index("AA") == 26

    tab, grid = sheets_tools.parse_a1("'Event Budget'!B2:D10")
    assert tab == "Event Budget"
    assert grid == {
        "startRowIndex": 1,
        "endRowIndex": 10,
        "startColumnIndex": 1,
        "endColumnIndex": 4,
    }

    tab2, grid2 = sheets_tools.parse_a1("A:C")
    assert tab2 is None
    assert grid2 == {
        "startRowIndex": None,
        "endRowIndex": None,
        "startColumnIndex": 0,
        "endColumnIndex": 3,
    }


async def _get_admin_with_oauth(test_session_factory) -> tuple[Any, User]:
    session = test_session_factory()
    res = await session.execute(select(User).where(User.email == settings.googly_admin_email))
    admin = res.scalar_one()
    payload = {
        "access_token": "ya29.mock-sheets-token",
        "refresh_token": "1//mock-refresh",
        "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "scopes": list(gdocs_service.BASE_GOOGLE_SCOPES),
        "email": "organizer@gdgkathmandu.org",
    }
    admin.google_oauth_tokens_enc = secret_vault.encrypt_json(payload)
    await session.commit()
    return session, admin


def _patch_sheets_http(monkeypatch: pytest.MonkeyPatch, recorded: list[dict[str, Any]]) -> None:
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        recorded.append({"method": request.method, "url": str(request.url), "json": body})
        path = request.url.path
        if request.method == "GET" and "/values" not in path:
            return httpx.Response(
                200,
                json={
                    "sheets": [
                        {"properties": {"sheetId": 0, "title": "Sheet1", "index": 0}},
                        {"properties": {"sheetId": 42, "title": "Budget", "index": 1}},
                    ]
                },
            )
        if path.endswith("/values:batchUpdate"):
            return httpx.Response(200, json={"totalUpdatedCells": 4, "responses": [{}, {}]})
        if path.endswith(":batchUpdate"):
            reqs = (body or {}).get("requests", [])
            replies = []
            for req in reqs:
                if "addSheet" in req:
                    replies.append({"addSheet": {"properties": {"sheetId": 77, "title": req["addSheet"]["properties"]["title"]}}})
                elif "duplicateSheet" in req:
                    replies.append({"duplicateSheet": {"properties": {"sheetId": 88, "title": req["duplicateSheet"]["newSheetName"]}}})
                elif "findReplace" in req:
                    replies.append({"findReplace": {"occurrencesChanged": 3, "valuesChanged": 2, "rowsChanged": 2}})
                elif "addChart" in req:
                    replies.append({"addChart": {"chart": {"chartId": 901}}})
                else:
                    replies.append({})
            return httpx.Response(200, json={"replies": replies})
        if path.endswith(":clear"):
            return httpx.Response(200, json={"clearedRange": "Sheet1!A2:D10"})
        if request.method == "POST" and path.endswith("/spreadsheets"):
            return httpx.Response(
                200,
                json={
                    "spreadsheetId": "sheet_created_1",
                    "spreadsheetUrl": "https://docs.google.com/spreadsheets/d/sheet_created_1/edit",
                    "properties": {"title": (body or {}).get("properties", {}).get("title", "Sheet")},
                },
            )
        if ":append" in path:
            return httpx.Response(200, json={"updates": {"updatedRange": "Sheet1!A1:B2", "updatedRows": 2, "updatedCells": 4}})
        return httpx.Response(404, json={"error": "unmocked"})

    transport = httpx.MockTransport(handler)

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(sheets_tools.httpx, "AsyncClient", _factory)
    monkeypatch.setattr(gdocs_service.httpx, "AsyncClient", _factory)


@pytest.mark.asyncio
async def test_extended_google_sheets_tools(
    test_session_factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[dict[str, Any]] = []
    _patch_sheets_http(monkeypatch, recorded)

    session, admin = await _get_admin_with_oauth(test_session_factory)
    try:
        sid = "1AbCDefGhIjKlMnOpQrStUv"

        created = await sheets_tools.run_sheet_tool(
            session,
            admin,
            "create_google_sheet",
            {"title": "DevFest Budget", "headers": ["Item", "Cost"], "rows": [["Snacks", "5000"]]},
        )
        assert created["spreadsheet_id"] == "sheet_created_1"
        assert created["rows_written"] == 2

        added = await sheets_tools.run_sheet_tool(
            session, admin, "manage_google_sheet_tabs", {"spreadsheet_id": sid, "action": "add", "new_title": "Sponsors"}
        )
        assert added["tab"] == "Sponsors" and "#gid=77" in added["web_view_link"]

        dup = await sheets_tools.run_sheet_tool(
            session, admin, "manage_google_sheet_tabs", {"spreadsheet_id": sid, "action": "duplicate", "tab": "Budget", "new_title": "Budget Q2"}
        )
        assert dup["tab"] == "Budget Q2"

        fmt = await sheets_tools.run_sheet_tool(
            session,
            admin,
            "format_google_sheet",
            {
                "spreadsheet_id": sid,
                "range_a1": "Budget!A1:D1",
                "bold": True,
                "background_color": "#E8F0FE",
                "text_color": "#1A73E8",
                "freeze_rows": 1,
                "borders": True,
                "number_format_type": "CURRENCY",
                "number_format_pattern": "NPR #,##0",
                "auto_resize_columns": True,
            },
        )
        assert "text style" in fmt["applied"] and "frozen rows" in fmt["applied"] and "borders" in fmt["applied"]

        sorted_res = await sheets_tools.run_sheet_tool(
            session,
            admin,
            "sort_google_sheet_range",
            {"spreadsheet_id": sid, "range_a1": "Budget!A1:C20", "sort_column": "C", "descending": True},
        )
        assert sorted_res["descending"] is True

        fr = await sheets_tools.run_sheet_tool(
            session,
            admin,
            "find_replace_google_sheet",
            {"spreadsheet_id": sid, "find": "TBD", "replace": "Confirmed", "tab": "Budget"},
        )
        assert fr["occurrences_changed"] == 3

        dim = await sheets_tools.run_sheet_tool(
            session,
            admin,
            "modify_google_sheet_dimension",
            {"spreadsheet_id": sid, "tab": "Budget", "action": "insert", "dimension": "ROWS", "start": 3, "count": 2},
        )
        assert dim["count"] == 2

        chart = await sheets_tools.run_sheet_tool(
            session,
            admin,
            "add_google_sheet_chart",
            {"spreadsheet_id": sid, "data_range": "Budget!A1:B6", "chart_type": "PIE", "title": "Breakdown"},
        )
        assert chart["chart_id"] == 901

        dd = await sheets_tools.run_sheet_tool(
            session,
            admin,
            "add_google_sheet_dropdown",
            {"spreadsheet_id": sid, "range_a1": "Budget!D2:D20", "options": ["Planned", "Approved", "Paid"]},
        )
        assert dd["options"] == ["Planned", "Approved", "Paid"]

        clr = await sheets_tools.run_sheet_tool(
            session,
            admin,
            "clear_google_sheet_range",
            {"spreadsheet_id": sid, "range_a1": "Sheet1!A2:D10"},
        )
        assert clr["cleared_range"] == "Sheet1!A2:D10"

        bu = await sheets_tools.run_sheet_tool(
            session,
            admin,
            "batch_update_google_sheet_values",
            {"spreadsheet_id": sid, "data": [{"range_a1": "Budget!A1:B1", "values": [["Item", "NPR"]]}]},
        )
        assert bu["total_updated_cells"] == 4

        with pytest.raises(GooglyError):
            await sheets_tools.run_sheet_tool(session, admin, "unknown_sheet_op", {})
    finally:
        await session.close()
