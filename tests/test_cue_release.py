"""Tests for release_in_cue — cue release via the validated Store pattern.

Covers: the confirm_destructive gate, the exact command sequence
(ClearAll → Fixture → Release Attribute… → Store Cue → ClearAll), the
sub-fixture range expansion helper (Error #19 trap), abort-on-rejection,
store flags, and the verify re-export/parsing path (mocked file bridge).
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import src.server  # noqa: F401  (registers tools first; avoids the src.server import cycle)

from src.mcp_tools.cue_release import expand_subfixture_range, release_in_cue


def _cue_data(fid: int, sub: int, attr: str, value: str) -> str:
    return (
        '\t\t\t\t<CueData value_multipart_index="0" effect_multipart_index="0">\n'
        f'\t\t\t\t\t<Channel fixture_id="{fid}" subfixture_id="{sub}" attribute_name="{attr}" />\n'
        f'\t\t\t\t\t<Value>{value}</Value>\n'
        '\t\t\t\t</CueData>\n'
    )


def _cue(index: int, number: int, sub_number: int, cue_data: str) -> str:
    return (
        f'\t\t<Cue index="{index}">\n'
        f'\t\t\t<Number number="{number}" sub_number="{sub_number}" />\n'
        '\t\t\t<CueDatas>\n'
        f'{cue_data}'
        '\t\t\t</CueDatas>\n'
        '\t\t</Cue>\n'
    )


_RELEASES_61_62 = (
    _cue_data(61, 2, "SHUTTER", "Release") + _cue_data(62, 2, "SHUTTER", "Release")
)
_VALUES5_61_62 = (
    _cue_data(61, 2, "SHUTTER", "5") + _cue_data(62, 2, "SHUTTER", "5")
)

# Sequence 2500 → XML index 2499 (pool id = XML index + 1). Subcues use the
# REAL MA2 thousandths encoding: "7.1" → sub_number="100", "7.2" → "200"
# (a raw "1" fixture would mask the thousandths bug). Cue 7.2 stores "5"
# values so a wrong-cue match is detectable.
_SEQ_XML = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<MA xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"\n'
    '    xmlns="http://schemas.malighting.de/grandma2/xml/MA"\n'
    '    major_vers="3" minor_vers="9" stream_vers="63">\n'
    '\t<Sequ index="2499" name="WAH GWAN">\n'
    '\t\t<Cue xsi:nil="true" />\n'
    + _cue(4, 7, 0, _RELEASES_61_62)      # whole cue "7"
    + _cue(5, 7, 100, _RELEASES_61_62)    # cue "7.1" — released
    + _cue(6, 7, 200, _VALUES5_61_62)     # cue "7.2" — NOT released
    + '\t</Sequ>\n'
    '</MA>\n'
)


def _seq_xml_with_values(value: str) -> str:
    """Same export, but every stored value replaced (mismatch scenarios)."""
    return _SEQ_XML.replace("<Value>Release</Value>", f"<Value>{value}</Value>")


class FakeClient:
    """Fake telnet client: records commands, writes the verify export file."""

    def __init__(self, export_dir: Path | None = None, export_xml: str = _SEQ_XML,
                 fail_on: str | None = None):
        self.sent: list[str] = []
        self.export_dir = export_dir
        self.export_xml = export_xml
        self.fail_on = fail_on  # substring → console rejects the command

    async def send_command_with_response(self, cmd: str) -> str:
        self.sent.append(cmd)
        low = cmd.lower()
        if self.fail_on and self.fail_on.lower() in low:
            return "Error #19: ILLEGAL RANGE"
        if low.startswith("export sequence"):
            if self.export_dir is not None:
                path = self.export_dir / "importexport" / "mcp_cue_release_verify.xml"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(self.export_xml, encoding="utf-8-sig")
            return "OK"
        return "OK"


class TestConfirmGate:
    async def test_blocked_without_confirm(self):
        with patch("src.server.get_client") as mock_get_client:
            result = json.loads(
                await release_in_cue(2500, "7.1", "61.2 + 62.2", ["SHUTTER"],
                                     confirm_destructive=False)
            )

        assert result["blocked"] is True
        assert result["risk_tier"] == "DESTRUCTIVE"
        assert "61.2 + 62.2" in result["detail"]
        mock_get_client.assert_not_called()

    async def test_blocked_on_bad_inputs(self):
        # Empty / quote-bearing attributes, unparsable cue, empty fixtures.
        cases = [
            dict(sequence_id=2500, cue="7.1", fixtures="61.2", attributes=[]),
            dict(sequence_id=2500, cue="7.1", fixtures="61.2", attributes=['SA"Y']),
            dict(sequence_id=2500, cue="abc", fixtures="61.2", attributes=["SHUTTER"]),
            dict(sequence_id=2500, cue="7.1", fixtures="  ", attributes=["SHUTTER"]),
            dict(sequence_id=0, cue="7.1", fixtures="61.2", attributes=["SHUTTER"]),
        ]
        with patch("src.server.get_client") as mock_get_client:
            for kwargs in cases:
                result = json.loads(await release_in_cue(**kwargs, confirm_destructive=True))
                assert result["blocked"] is True, kwargs
        mock_get_client.assert_not_called()


class TestExpandSubfixtureRange:
    def test_range_expansion(self):
        # The Error #19 trap: 61.2 Thru 72.2 must become an explicit list.
        assert expand_subfixture_range(2, 61, 63) == "61.2 + 62.2 + 63.2"

    def test_single_fixture(self):
        assert expand_subfixture_range(2, 61, 61) == "61.2"

    def test_invalid_range_raises(self):
        with pytest.raises(ValueError):
            expand_subfixture_range(2, 72, 61)
        with pytest.raises(ValueError):
            expand_subfixture_range(0, 61, 72)


class TestCommandSequence:
    async def test_validated_command_order(self):
        client = FakeClient()
        with patch("src.server.get_client", AsyncMock(return_value=client)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2 + 62.2", ["SHUTTER", "GOBO1"],
                    confirm_destructive=True,
                )
            )

        assert result["commands_sent"] == [
            "clearall",
            "Fixture 61.2 + 62.2",
            'Release Attribute "SHUTTER"',
            'Release Attribute "GOBO1"',
            "Store Cue 7.1 Sequence 2500 /merge /noconfirm",
            "clearall",  # cleanup always runs
        ]
        assert result["status"] == "stored"
        assert result["risk_tier"] == "DESTRUCTIVE"
        assert len(result["responses"]) == len(result["commands_sent"])
        # Everything the fake client received was reported.
        assert client.sent == result["commands_sent"]

    async def test_store_flags_optional(self):
        client = FakeClient()
        with patch("src.server.get_client", AsyncMock(return_value=client)):
            result = json.loads(
                await release_in_cue(
                    2500, "7", "102 Thru 114", ["DIM"],
                    merge=False, noconfirm=False, confirm_destructive=True,
                )
            )

        assert "Store Cue 7 Sequence 2500" in result["commands_sent"]
        store = result["commands_sent"][-2]
        assert "/merge" not in store and "/noconfirm" not in store

    async def test_plain_fixture_thru_passes_through(self):
        # "102 Thru 114" is a valid Fixture command (only sub-fixture ranges
        # hit Error #19) — it must be forwarded verbatim.
        client = FakeClient()
        with patch("src.server.get_client", AsyncMock(return_value=client)):
            await release_in_cue(
                2500, "7.1", "102 Thru 114", ["DIM"], confirm_destructive=True
            )
        assert "Fixture 102 Thru 114" in client.sent


class TestAbortOnRejection:
    async def test_fixture_rejection_aborts_before_store(self):
        client = FakeClient(fail_on="fixture")
        with patch("src.server.get_client", AsyncMock(return_value=client)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2 Thru 72.2", ["SHUTTER"],
                    confirm_destructive=True,
                )
            )

        assert result["status"] == "aborted"
        assert result["error_code"] == 19
        assert result["error_text"] == "ILLEGAL RANGE"
        assert result["failed_command"] == "Fixture 61.2 Thru 72.2"
        # No Release, no Store — but the cleanup ClearAll still ran.
        assert result["commands_sent"] == [
            "clearall",
            "Fixture 61.2 Thru 72.2",
            "clearall",
        ]

    async def test_release_rejection_aborts(self):
        client = FakeClient(fail_on="release attribute")
        with patch("src.server.get_client", AsyncMock(return_value=client)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2", ["SHUTTER"], confirm_destructive=True
                )
            )

        assert result["status"] == "aborted"
        assert not any(c.lower().startswith("store") for c in result["commands_sent"])
        assert result["commands_sent"][-1] == "clearall"


class TestVerify:
    async def test_verify_released(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GMA2_VM_NAME", "")  # hermetic: no VM bridge
        client = FakeClient(export_dir=tmp_path)
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2 + 62.2", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["status"] == "stored"
        assert result["verified"] is True
        verification = result["verification"]
        assert verification["released_count"] == 2
        assert verification["missing_count"] == 0
        assert all(c["status"] == "released" for c in verification["checks"])
        # Export issued through the console; temp file cleaned up.
        assert any(c.lower().startswith("export sequence 2500") for c in client.sent)
        assert not (tmp_path / "importexport" / "mcp_cue_release_verify.xml").exists()
        # O-3: the verify re-export is NOT part of commands_sent — it is
        # reported in the verification summary instead.
        assert not any("export" in c.lower() for c in result["commands_sent"])
        assert verification["export_command"].lower().startswith("export sequence 2500")

    async def test_verify_detects_unreleased_values(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GMA2_VM_NAME", "")
        client = FakeClient(export_dir=tmp_path, export_xml=_seq_xml_with_values("5"))
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2 + 62.2", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["verified"] is False
        checks = result["verification"]["checks"]
        assert all(c["status"] == "not_released" for c in checks)
        assert checks[0]["values"] == ["5"]

    async def test_verify_detects_missing_fixture(self, tmp_path, monkeypatch):
        # 63.2 is not in the export → "missing" (verified stays False).
        monkeypatch.setenv("GMA2_VM_NAME", "")
        client = FakeClient(export_dir=tmp_path)
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2 + 62.2 + 63.2", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["verified"] is False
        by_fixture = {c["fixture"]: c["status"] for c in result["verification"]["checks"]}
        assert by_fixture == {"61.2": "released", "62.2": "released", "63.2": "missing"}

    async def test_verify_expands_thru_range(self, tmp_path, monkeypatch):
        # "61 Thru 62" (whole fixtures) matches every entry of each fixture.
        monkeypatch.setenv("GMA2_VM_NAME", "")
        client = FakeClient(export_dir=tmp_path)
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61 Thru 62", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["verified"] is True
        assert {c["fixture"] for c in result["verification"]["checks"]} == {"61", "62"}

    async def test_verify_export_missing(self, tmp_path, monkeypatch):
        # Export "succeeds" but writes no file → readable error, not a crash.
        monkeypatch.setenv("GMA2_VM_NAME", "")
        client = FakeClient(export_dir=None)
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["status"] == "stored"  # store itself was fine
        assert result["verified"] is False
        assert "not readable" in result["verification"]["error"]

    async def test_no_verify_skips_export(self):
        client = FakeClient(export_dir=Path("/nonexistent"))
        with patch("src.server.get_client", AsyncMock(return_value=client)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2", ["SHUTTER"], confirm_destructive=True
                )
            )
        assert "verified" not in result
        assert not any(c.lower().startswith("export") for c in client.sent)

    async def test_verify_export_rejected(self, tmp_path, monkeypatch):
        # O-1: console rejects the export command → "rejected" message that
        # carries the console reply, not the generic "not readable".
        monkeypatch.setenv("GMA2_VM_NAME", "")
        client = FakeClient(export_dir=tmp_path, fail_on="export sequence")
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["status"] == "stored"
        assert result["verified"] is False
        verification = result["verification"]
        assert "rejected" in verification["error"]
        assert verification["export_response"].startswith("Error")


class TestVerifySubcueEncoding:
    """BUG-1 regression: MA2 XML encodes sub_number in thousandths."""

    async def test_subcue_72_finds_its_own_cue(self, tmp_path, monkeypatch):
        # "7.2" → sub_number="200": the lookup must hit cue 7.2 (values "5"),
        # NOT cue 7.1 (Release) — matching the wrong cue would report released.
        monkeypatch.setenv("GMA2_VM_NAME", "")
        client = FakeClient(export_dir=tmp_path)
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.2", "61.2 + 62.2", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["verified"] is False
        checks = result["verification"]["checks"]
        assert all(c["status"] == "not_released" and c["values"] == ["5"] for c in checks)

    async def test_whole_cue_sub_zero(self, tmp_path, monkeypatch):
        # "7" → sub_number="0": the whole-cue lookup works like the subcues.
        monkeypatch.setenv("GMA2_VM_NAME", "")
        client = FakeClient(export_dir=tmp_path)
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7", "61.2 + 62.2", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["verified"] is True
        assert result["verification"]["released_count"] == 2

    async def test_invalid_xml_in_verify_export(self, tmp_path, monkeypatch):
        # ParseError branch: clean error + temp file still removed.
        monkeypatch.setenv("GMA2_VM_NAME", "")
        client = FakeClient(export_dir=tmp_path, export_xml="<MA>unclosed")
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["status"] == "stored"
        assert result["verified"] is False
        assert "not valid XML" in result["verification"]["error"]
        assert not (tmp_path / "importexport" / "mcp_cue_release_verify.xml").exists()

    async def test_sequence_absent_from_export(self, tmp_path, monkeypatch):
        # Export belongs to sequence 1 (index 0), not 2500 → explicit error.
        monkeypatch.setenv("GMA2_VM_NAME", "")
        other = _SEQ_XML.replace('index="2499"', 'index="0"')
        client = FakeClient(export_dir=tmp_path, export_xml=other)
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["verified"] is False
        assert "not found" in result["verification"]["error"]

    async def test_cue_absent_from_export(self, tmp_path, monkeypatch):
        # Sequence present but cue 7.1 gone (sub_number rewritten) → explicit
        # error, not a silent pass.
        monkeypatch.setenv("GMA2_VM_NAME", "")
        other = _SEQ_XML.replace('sub_number="100"', 'sub_number="150"')
        client = FakeClient(export_dir=tmp_path, export_xml=other)
        with patch("src.server.get_client", AsyncMock(return_value=client)), \
                patch("src.mcp_tools.cue_release._GMA2_DATA_ROOT", str(tmp_path)):
            result = json.loads(
                await release_in_cue(
                    2500, "7.1", "61.2", ["SHUTTER"],
                    verify=True, confirm_destructive=True,
                )
            )

        assert result["verified"] is False
        assert "not found" in result["verification"]["error"]
