"""
Tests for find_object_refs — macro-text reference scanner.

Covers: object_type/detail validation, happy path (line + macro detail),
temp-file cleanup, macro_filter restriction, and silent MA2 failure
(missing export file / unparsable 'list macro').
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Fake MA2 macro export: pool IDs = XML index + 1.
# Macro 1 (FX LOADER): assignment + keyword ref to Effect 14.
# Macro 2 (UNRELATED): no ref.
# Macro 3 (WALKTHRU): keyword ref to Effect 14 on line 2.
_FAKE_EXPORT_XML = """<?xml version="1.0" encoding="utf-8"?>
<MA xmlns="http://schemas.malighting.de/grandma2/xml/MA" major_vers="3" minor_vers="9" stream_vers="63">
\t<Macro index="0" name="FX LOADER">
\t\t<Macroline index="0" delay="0"><text>SetVar $fx_id = 14</text></Macroline>
\t\t<Macroline index="1" delay="0"><text>Assign Effect 14 At Executor 1.1</text></Macroline>
\t</Macro>
\t<Macro index="1" name="UNRELATED">
\t\t<Macroline index="0" delay="0"><text>Effect 25</text></Macroline>
\t</Macro>
\t<Macro index="2" name="WALKTHRU">
\t\t<Macroline index="0" delay="0"><text>Go Macro 5</text></Macroline>
\t\t<Macroline index="1" delay="0"><text>Effect 14 Thru 16</text></Macroline>
\t</Macro>
</MA>
"""


def _write_export(tmp_path, xml_text=_FAKE_EXPORT_XML):
    """Write a BOM-prefixed fake export file where MA2 would route it."""
    macros_dir = tmp_path / "macros"
    macros_dir.mkdir()
    export_file = macros_dir / "mcp_refs_scan.xml"
    export_file.write_text("\ufeff" + xml_text, encoding="utf-8")
    return export_file


def _mock_client(list_macro_response="Macro 1 1  FX LOADER\nMacro 2 2  UNRELATED\nMacro 3 3  WALKTHRU\n"):
    client = MagicMock()
    client.send_command_with_response = AsyncMock(side_effect=[
        list_macro_response,  # list macro
        "Export complete\n",  # export Macro 1 thru 3 "mcp_refs_scan" ...
    ])
    return client


class TestFindObjectRefs:
    @pytest.mark.asyncio
    async def test_unknown_object_type_blocked(self):
        from src.server import find_object_refs

        result = await find_object_refs(object_type="bogus", object_id=1)
        data = json.loads(result)

        assert data["blocked"] is True
        assert "error" in data
        assert data["risk_tier"] == "SAFE_READ"

    @pytest.mark.asyncio
    async def test_invalid_detail_blocked(self):
        from src.server import find_object_refs

        result = await find_object_refs(object_type="effect", object_id=14, detail="full")
        data = json.loads(result)

        assert data["blocked"] is True
        assert "detail" in data["error"]

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_happy_path_line_detail(self, mock_get_client, tmp_path, monkeypatch):
        from src.mcp_tools import analysis
        from src.server import find_object_refs

        export_file = _write_export(tmp_path)
        monkeypatch.setattr(analysis, "_GMA2_DATA_ROOT", str(tmp_path))
        mock_get_client.return_value = _mock_client()

        result = await find_object_refs(object_type="effect", object_id=14)
        data = json.loads(result)

        assert data["object_type"] == "effect"
        assert data["object_id"] == 14
        assert data["scanned_macros"] == 3
        assert data["total_matches"] == 3
        assert data["detail"] == "line"
        assert [(m["macro_id"], m["line_num"], m["match_kind"]) for m in data["matches"]] == [
            (1, 1, "assignment"),
            (1, 2, "keyword"),
            (3, 2, "keyword"),
        ]
        assert data["matches"][1]["line_text"] == "Assign Effect 14 At Executor 1.1"
        assert "matched_macros" not in data
        assert "Search" in data["note"]
        assert data["risk_tier"] == "SAFE_READ"
        # Temp export file cleaned up
        assert not export_file.exists()

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_detail_macro_includes_full_lines(self, mock_get_client, tmp_path, monkeypatch):
        from src.mcp_tools import analysis
        from src.server import find_object_refs

        _write_export(tmp_path)
        monkeypatch.setattr(analysis, "_GMA2_DATA_ROOT", str(tmp_path))
        mock_get_client.return_value = _mock_client()

        result = await find_object_refs(object_type="effect", object_id=14, detail="macro")
        data = json.loads(result)

        assert data["total_matches"] == 3
        # Deduplicated: macro 1 matched twice, appears once
        matched = data["matched_macros"]
        assert [m["macro_id"] for m in matched] == [1, 3]
        assert matched[0]["macro_name"] == "FX LOADER"
        assert matched[0]["lines"] == [
            "SetVar $fx_id = 14",
            "Assign Effect 14 At Executor 1.1",
        ]
        assert matched[1]["lines"] == ["Go Macro 5", "Effect 14 Thru 16"]

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_macro_filter_restricts_scan(self, mock_get_client, tmp_path, monkeypatch):
        from src.mcp_tools import analysis
        from src.server import find_object_refs

        _write_export(tmp_path)
        monkeypatch.setattr(analysis, "_GMA2_DATA_ROOT", str(tmp_path))
        mock_get_client.return_value = _mock_client()

        result = await find_object_refs(
            object_type="effect", object_id=14, macro_filter=[3]
        )
        data = json.loads(result)

        assert data["scanned_macros"] == 1
        assert data["total_matches"] == 1
        assert data["matches"] == [{
            "macro_id": 3,
            "macro_name": "WALKTHRU",
            "line_num": 2,
            "line_text": "Effect 14 Thru 16",
            "match_kind": "keyword",
        }]

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_missing_export_file_reports_console_response(self, mock_get_client, tmp_path, monkeypatch):
        from src.mcp_tools import analysis
        from src.server import find_object_refs

        # No export file written — MA2 "failed silently"
        monkeypatch.setenv("GMA2_VM_NAME", "")  # hermetic: no VM bridge in tests
        monkeypatch.setattr(analysis, "_GMA2_DATA_ROOT", str(tmp_path))
        mock_get_client.return_value = _mock_client()

        result = await find_object_refs(object_type="effect", object_id=14)
        data = json.loads(result)

        assert data["blocked"] is True
        assert "not readable" in data["error"]
        assert data["console_response"] == "Export complete\n"

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_unparsable_list_macro_errors(self, mock_get_client, tmp_path, monkeypatch):
        from src.mcp_tools import analysis
        from src.server import find_object_refs

        monkeypatch.setattr(analysis, "_GMA2_DATA_ROOT", str(tmp_path))
        mock_get_client.return_value = _mock_client(list_macro_response="NO OBJECTS FOUND\n")

        result = await find_object_refs(object_type="effect", object_id=14)
        data = json.loads(result)

        assert data["blocked"] is True
        assert "list macro" in data["error"]
        assert data["console_response"] == "NO OBJECTS FOUND\n"
