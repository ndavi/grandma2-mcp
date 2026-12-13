"""Tests for set_macro_line (single macro line edit with export/patch/import/verify cycle)."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from src.mcp_tools.macro_xml import wrap_single_macro_xml
from src.server import set_macro_line

# Macro pool id 5 = XML index 4 (0-based indexing), 3 lines.
_MACRO_BLOCK = (
    '<Macro index="4" name="TEST MACRO">\n'
    '\t<Macroline index="0" delay="0">\n\t\t<text>Assign Macro 1 At Executor 1</text>\n\t</Macroline>\n'
    '\t<Macroline index="1" delay="0">\n\t\t<text>ClearSelection</text>\n\t</Macroline>\n'
    '\t<Macroline index="2" delay="0">\n\t\t<text>Store</text>\n\t</Macroline>\n'
    '</Macro>'
)
FAKE_MACRO_XML = wrap_single_macro_xml(_MACRO_BLOCK)


def _write_edit_file(tmp_path, xml_text=FAKE_MACRO_XML):
    """Place a fake MA2 macro export (BOM + declaration) in macros/mcp_macro_edit.xml."""
    macros_dir = tmp_path / "macros"
    macros_dir.mkdir(exist_ok=True)
    (macros_dir / "mcp_macro_edit.xml").write_text(xml_text, encoding="utf-8-sig")
    return macros_dir


def _make_client(tmp_path, calls=None, captured=None, list_response=None):
    """AsyncMock client simulating the console export/import/verify cycle."""

    async def send(cmd):
        if calls is not None:
            calls.append(cmd)
        if cmd.startswith("Info Macro"):
            return 'Macro 5 "TEST MACRO"\n'
        if "mcp_macro_verify" in cmd:
            # Console re-exports whatever is currently imported: mirror the
            # patched edit file the tool wrote just before importing.
            src = tmp_path / "macros" / "mcp_macro_edit.xml"
            dst = tmp_path / "macros" / "mcp_macro_verify.xml"
            if captured is not None:
                captured["edit_bytes"] = src.read_bytes()
            dst.write_bytes(src.read_bytes())
            return "OK"
        if "mcp_macro_edit" in cmd:
            return "OK"  # file already on disk from setup
        if cmd.lower().startswith("import"):
            return "OK"
        if "list macro" in cmd.lower():
            return list_response if list_response is not None else 'Macro 1 1  OTHER\nMacro 5 5  TEST MACRO\n'
        return "OK"

    client = AsyncMock()
    client.send_command_with_response = AsyncMock(side_effect=send)
    return client


class TestSetMacroLineBlocked:
    @pytest.mark.asyncio
    async def test_blocked_without_confirm(self):
        with patch("src.server.get_client") as mock_get_client:
            result = json.loads(
                await set_macro_line(5, 2, "SetVar $x = 1", confirm_destructive=False)
            )

        assert result["blocked"] is True
        assert result["risk_tier"] == "DESTRUCTIVE"
        assert "5" in result["detail"]
        mock_get_client.assert_not_called()


class TestSetMacroLineHappyPath:
    @pytest.mark.asyncio
    async def test_patch_import_verify_cycle(self, tmp_path):
        _write_edit_file(tmp_path)
        calls: list[str] = []
        captured: dict = {}
        client = _make_client(tmp_path, calls, captured)

        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.operations._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await set_macro_line(5, 2, "SetVar $x = 1", confirm_destructive=True)
            )

        assert result["macro_id"] == 5
        assert result["line_num"] == 2
        assert result["old_text"] == "ClearSelection"
        assert result["new_text"] == "SetVar $x = 1"
        assert result["verified"] is True
        assert result["duplicate_name_count"] == 1
        assert result["risk_tier"] == "DESTRUCTIVE"
        assert "verify_error" not in result

        # The file written before import carried the patch, BOM intact.
        assert captured["edit_bytes"].startswith(b"\xef\xbb\xbf")
        assert b"SetVar $x = 1" in captured["edit_bytes"]

        # Command cycle: export -> import -> verify export -> list macro.
        assert any("mcp_macro_edit" in c for c in calls)
        assert any(c.lower().startswith("import") for c in calls)
        assert any("mcp_macro_verify" in c for c in calls)
        assert "list macro" in calls
        assert result["commands_sent"] == [
            c for c in calls if not c.startswith("Info")
        ]

        # Temp files cleaned up.
        assert not (tmp_path / "macros" / "mcp_macro_edit.xml").exists()
        assert not (tmp_path / "macros" / "mcp_macro_verify.xml").exists()

    @pytest.mark.asyncio
    async def test_duplicate_name_flagged(self, tmp_path):
        _write_edit_file(tmp_path)
        client = _make_client(
            tmp_path,
            list_response='5 "TEST MACRO"\n6 "TEST MACRO.001"\n',
        )

        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.operations._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await set_macro_line(5, 1, "Store", confirm_destructive=True)
            )

        assert result["verified"] is True
        assert result["duplicate_name_count"] == 2
        assert "duplicate_warning" in result


class TestSetMacroLineErrors:
    @pytest.mark.asyncio
    async def test_line_out_of_range(self, tmp_path):
        _write_edit_file(tmp_path)
        calls: list[str] = []
        client = _make_client(tmp_path, calls)

        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.operations._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await set_macro_line(5, 4, "Store", confirm_destructive=True)
            )

        assert "error" in result
        assert "out of range" in result["error"]
        # Nothing was imported and no temp file left behind.
        assert not any(c.lower().startswith("import") for c in calls)
        assert (tmp_path / "macros" / "mcp_macro_edit.xml").exists()

    @pytest.mark.asyncio
    async def test_macro_not_found(self):
        client = AsyncMock()
        client.send_command_with_response = AsyncMock(
            return_value="Error #14: OBJECT DOES NOT EXIST"
        )

        with patch("src.server.get_client", AsyncMock(return_value=client)):
            result = json.loads(
                await set_macro_line(99, 1, "Store", confirm_destructive=True)
            )

        assert "error" in result
        assert "not found" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_export_file_missing(self, tmp_path, monkeypatch):
        # No mcp_macro_edit.xml on disk — export "succeeds" but writes nothing.
        monkeypatch.setenv("GMA2_VM_NAME", "")  # hermetic: no VM bridge in tests
        calls: list[str] = []
        client = _make_client(tmp_path, calls)

        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.operations._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await set_macro_line(5, 1, "Store", confirm_destructive=True)
            )

        assert "error" in result
        assert "not readable" in result["error"].lower()
        assert result["raw_response"] == "OK"
