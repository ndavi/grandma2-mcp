"""
Tests for get_cue_values — structured cue reader via export + XML parse.

Covers: cue-ref parsing, format validation, sequence-existence check,
happy path (subcue matching, sorting, preset/effect/flags extraction),
cue-not-found with available cues, silent MA2 export failure, sequence
missing from the export, and temp-file cleanup.

Fixture XML mirrors the real thk 2027 - v2 sequence export structure
(<Sequ index> + 1 = pool ID, <Number number/sub_number> in thousandths,
<CueData> with <Channel>/<Value>/<Preset>/<Effect>/<EffectFlags>).
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.server  # noqa: F401  (registers tools first; avoids the src.server import cycle)

from src.mcp_tools import cue_values

# Sequence 2500 → <Sequ index="2499">. Cues: 7 (main), 7.2 (sub_number 200), 8.
_FIXTURE_XML = """<?xml version="1.0" encoding="utf-8"?>
<MA xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns="http://schemas.malighting.de/grandma2/xml/MA" major_vers="3" minor_vers="9" stream_vers="63">
\t<Info datetime="2026-12-14T10:00:00" showfile="thk 2027 - v2" />
\t<Sequ index="2499" name="WAH GWAN" timecode_slot="255" forced_position_mode="0">
\t\t<Cue xsi:nil="true" />
\t\t<Cue index="0">
\t\t\t<Number number="7" sub_number="0" />
\t\t\t<CueDatas>
\t\t\t\t<CueData value_multipart_index="0" effect_multipart_index="0">
\t\t\t\t\t<Channel fixture_id="61" attribute_name="SHUTTER" />
\t\t\t\t\t<Value>0</Value>
\t\t\t\t\t<Preset name="BEAM RANDOM 5.5">
\t\t\t\t\t\t<No>1</No>
\t\t\t\t\t\t<No>5</No>
\t\t\t\t\t\t<No>5</No>
\t\t\t\t\t</Preset>
\t\t\t\t\t<Effect />
\t\t\t\t\t<EffectFlags absolute_mode="true" form_index="0" sub_form_index="0" />
\t\t\t\t</CueData>
\t\t\t\t<CueData value_multipart_index="0" effect_multipart_index="0">
\t\t\t\t\t<Channel fixture_id="61" subfixture_id="2" attribute_name="SHUTTER" />
\t\t\t\t\t<Value>Release</Value>
\t\t\t\t\t<Effect />
\t\t\t\t\t<EffectFlags absolute_mode="true" form_index="0" sub_form_index="0" />
\t\t\t\t</CueData>
\t\t\t</CueDatas>
\t\t</Cue>
\t\t<Cue index="1">
\t\t\t<Number number="7" sub_number="200" />
\t\t\t<CueDatas>
\t\t\t\t<CueData value_multipart_index="0" effect_multipart_index="0">
\t\t\t\t\t<Channel fixture_id="62" attribute_name="DIM" />
\t\t\t\t\t<Value>100</Value>
\t\t\t\t\t<Effect name="STB BEAM RND 1026">
\t\t\t\t\t\t<No>1</No>
\t\t\t\t\t\t<No>1026</No>
\t\t\t\t\t</Effect>
\t\t\t\t\t<EffectFlags pwm_type="Random" absolute_mode="true" attack="0" decay="0" />
\t\t\t\t\t<EffectRate>3.333333</EffectRate>
\t\t\t\t</CueData>
\t\t\t\t<CueData value_multipart_index="0" effect_multipart_index="0">
\t\t\t\t\t<Channel fixture_id="61" subfixture_id="2" attribute_name="GOBO" />
\t\t\t\t\t<Value>50.000004</Value>
\t\t\t\t\t<Effect />
\t\t\t\t\t<EffectFlags absolute_mode="true" form_index="0" sub_form_index="0" />
\t\t\t\t</CueData>
\t\t\t</CueDatas>
\t\t</Cue>
\t\t<Cue index="2">
\t\t\t<Number number="8" sub_number="0" />
\t\t\t<CueDatas>
\t\t\t\t<CueData value_multipart_index="0" effect_multipart_index="0">
\t\t\t\t\t<Channel fixture_id="1" attribute_name="DIM" />
\t\t\t\t\t<Value>100</Value>
\t\t\t\t\t<Effect />
\t\t\t\t\t<EffectFlags absolute_mode="true" form_index="0" sub_form_index="0" />
\t\t\t\t</CueData>
\t\t\t</CueDatas>
\t\t</Cue>
\t</Sequ>
</MA>
"""

# Real console format (verified live, thk 2027 - v2 / 3.9.63): lines carry
# the object-type prefix "Sequ" before the ID.
_LIST_SEQUENCE_RESPONSE = "Sequ    2500 2500  WAH GWAN\nSequ    2501 2501  OTHER\n"
_EXPORT_RESPONSE = "Export complete\n"

# Minimal sequence for parse-level tests: one cue, two CueData lines —
# first WITHOUT a <Value> element, second with an empty <Value/>.
_VALUE_VARIANTS_XML = """<?xml version="1.0" encoding="utf-8"?>
<MA xmlns="http://schemas.malighting.de/grandma2/xml/MA" major_vers="3" minor_vers="9" stream_vers="63">
\t<Sequ index="0" name="VALS">
\t\t<Cue index="0">
\t\t\t<Number number="1" sub_number="0" />
\t\t\t<CueDatas>
\t\t\t\t<CueData value_multipart_index="0" effect_multipart_index="0">
\t\t\t\t\t<Channel fixture_id="1" attribute_name="DIM" />
\t\t\t\t\t<Effect />
\t\t\t\t\t<EffectFlags absolute_mode="true" form_index="0" sub_form_index="0" />
\t\t\t\t</CueData>
\t\t\t\t<CueData value_multipart_index="0" effect_multipart_index="0">
\t\t\t\t\t<Channel fixture_id="2" attribute_name="DIM" />
\t\t\t\t\t<Value/>
\t\t\t\t\t<Effect />
\t\t\t\t\t<EffectFlags absolute_mode="true" form_index="0" sub_form_index="0" />
\t\t\t\t</CueData>
\t\t\t</CueDatas>
\t\t</Cue>
\t</Sequ>
</MA>
"""


def _write_export(tmp_path, xml_text=_FIXTURE_XML, filename="mcp_cue_test"):
    """Write a BOM-prefixed fake export file where MA2 routes sequences."""
    importexport = tmp_path / "importexport"
    importexport.mkdir()
    export_file = importexport / f"{filename}.xml"
    export_file.write_text("\ufeff" + xml_text, encoding="utf-8")
    return export_file


def _mock_client(*responses):
    client = MagicMock()
    client.send_command_with_response = AsyncMock(side_effect=list(responses))
    return client


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch):
    """No VM bridge, deterministic temp filename."""
    monkeypatch.setenv("GMA2_VM_NAME", "")
    monkeypatch.setattr(cue_values, "_export_filename", lambda sid: "mcp_cue_test")


# Captured before the autouse fixture pins it — for the uniqueness test (B4).
_REAL_EXPORT_FILENAME = cue_values._export_filename

# Sub_number values observed in the real thk 2027 - v2 export (3000+ cues):
# ATILLI seq 2700 "1.101"-"1.114" (101-114), SUNRISE seq 2200 "16.001"-
# "16.005" (1-5), plus the usual .1/.2/.../.99 family.
_OBSERVED_SUBS = [
    1, 2, 3, 4, 5, 10, 20, 100,
    *range(101, 115),
    200, 300, 400, 410, 500, 600, 700, 990,
]


class TestParseCueRef:
    @pytest.mark.parametrize("cue,expected", [
        ("7", (7, 0)),
        (" 7 ", (7, 0)),
        ("7.2", (7, 200)),
        ("7.99", (7, 990)),
        ("7.05", (7, 50)),
        ("7.0", (7, 0)),
        ("7.10", (7, 100)),   # ≡ "7.1" under the ×1000 encoding
        ("1.101", (1, 101)),  # real ATILLI seq 2700 subcue
        ("16.001", (16, 1)),  # real SUNRISE seq 2200 subcue
        ("35.01", (35, 10)),
        ("7.123", (7, 123)),  # 3 decimals accepted
    ])
    def test_valid(self, cue, expected):
        assert cue_values.parse_cue_ref(cue) == expected

    @pytest.mark.parametrize("cue", [
        "", "abc", "7.x", "-1", "1.2.3", "7..2",
        "7.1234",   # 4 decimals — beyond thousandths
        "7.1000",   # would be sub 10000 — rejected with the 4-decimal rule
    ])
    def test_invalid(self, cue):
        assert cue_values.parse_cue_ref(cue) is None

    def test_seven_ten_equals_seven_one(self):
        """B1: "7.10" ≡ "7.1" — trailing zero is not a literal subcue encoding."""
        assert cue_values.parse_cue_ref("7.10") == (7, 100)
        assert cue_values.parse_cue_ref("7.10") == cue_values.parse_cue_ref("7.1")


class TestFormatCue:
    @pytest.mark.parametrize("number,sub,expected", [
        (7, 0, "7"),
        (7, 200, "7.2"),
        (7, 100, "7.1"),
        (7, 990, "7.99"),
        (35, 10, "35.01"),
        (1, 101, "1.101"),   # real ATILLI cue — zeros INSIDE kept, not rstripped
        (16, 1, "16.001"),   # real SUNRISE cue — "001" keeps its zeros
        (16, 5, "16.005"),
    ])
    def test_display_form(self, number, sub, expected):
        assert cue_values.format_cue(number, sub) == expected

    def test_roundtrip_observed_subs(self):
        """Every sub_number seen in the real show re-parses from format_cue."""
        for sub in _OBSERVED_SUBS:
            ref = cue_values.format_cue(7, sub)
            assert cue_values.parse_cue_ref(ref) == (7, sub), (
                f"round-trip failed: sub {sub} → {ref!r} → "
                f"{cue_values.parse_cue_ref(ref)}"
            )

    def test_roundtrip_bruteforce_1_to_999(self):
        """Full ×1000 domain: stripping trailing zeros never changes the value."""
        for sub in range(1, 1000):
            ref = cue_values.format_cue(7, sub)
            assert cue_values.parse_cue_ref(ref) == (7, sub), sub

    def test_export_filename_unique(self, monkeypatch):
        """B4: pid + nonce keep concurrent same-sequence calls apart."""
        monkeypatch.setattr(
            cue_values, "_export_filename", _REAL_EXPORT_FILENAME
        )
        a = cue_values._export_filename(2500)
        b = cue_values._export_filename(2500)
        assert a != b
        assert "2500" in a


class TestGetCueValues:
    @pytest.mark.asyncio
    async def test_invalid_cue_blocked(self):
        result = await cue_values.get_cue_values(sequence_id=2500, cue="abc")
        data = json.loads(result)

        assert data["blocked"] is True
        assert "Invalid cue" in data["error"]
        assert data["risk_tier"] == "SAFE_READ"

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_sequence_not_found(self, mock_get_client, tmp_path, monkeypatch):
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        mock_get_client.return_value = _mock_client(_LIST_SEQUENCE_RESPONSE, _EXPORT_RESPONSE)

        result = await cue_values.get_cue_values(sequence_id=9999, cue="7")
        data = json.loads(result)

        assert data["blocked"] is True
        assert "Sequence 9999 not found" in data["error"]
        assert data["available_sequences"] == [2500, 2501]
        assert data["risk_tier"] == "SAFE_READ"

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_pool_check_accepts_both_list_formats(self, mock_get_client, tmp_path, monkeypatch):
        """B5: real console lines are "Sequ <id> <id> <name>" — a bare-ID
        regex matched nothing live and blocked every sequence. Both the
        prefixed (real) and bare (legacy fixture) formats must parse."""
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        for listing in (
            "Sequ    2500 2500  WAH GWAN\nSequ    2501 2501  OTHER\n",
            "2500 2500  WAH GWAN\n2501 2501  OTHER\n",
        ):
            mock_get_client.return_value = _mock_client(listing, _EXPORT_RESPONSE)
            result = await cue_values.get_cue_values(sequence_id=9999, cue="7")
            data = json.loads(result)
            assert data["available_sequences"] == [2500, 2501], listing

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_happy_path_subcue(self, mock_get_client, tmp_path, monkeypatch):
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        _write_export(tmp_path)
        mock_get_client.return_value = _mock_client(_LIST_SEQUENCE_RESPONSE, _EXPORT_RESPONSE)

        result = await cue_values.get_cue_values(sequence_id=2500, cue="7.2")
        data = json.loads(result)

        assert data["sequence_id"] == 2500
        assert data["sequence_name"] == "WAH GWAN"
        assert data["showfile"] == "thk 2027 - v2"
        assert data["cue"] == "7.2"
        assert data["cue_index"] == 1
        assert data["value_count"] == 2
        assert data["risk_tier"] == "SAFE_READ"
        # Sorted by fixture/subfixture/attribute; sub_number 200 matched.
        assert data["values"] == [
            {
                "fixture": 61,
                "subfixture": 2,
                "attribute": "GOBO",
                "value": "50.000004",
                "preset_name": None,
                "effect_name": None,
                "effect_flags": None,  # empty <Effect /> → no flags reported
            },
            {
                "fixture": 62,
                "subfixture": None,
                "attribute": "DIM",
                "value": "100",
                "preset_name": None,
                "effect_name": "STB BEAM RND 1026",
                "effect_flags": {
                    "pwm_type": "Random",
                    "absolute_mode": "true",
                    "attack": "0",
                    "decay": "0",
                },
            },
        ]

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_main_cue_with_preset_and_release(self, mock_get_client, tmp_path, monkeypatch):
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        _write_export(tmp_path)
        mock_get_client.return_value = _mock_client(_LIST_SEQUENCE_RESPONSE, _EXPORT_RESPONSE)

        result = await cue_values.get_cue_values(sequence_id=2500, cue="7")
        data = json.loads(result)

        assert data["cue"] == "7"
        assert data["value_count"] == 2
        # Main cue 7 does NOT match subcue 7.2 (sub_number 0 vs 200).
        assert data["values"][0] == {
            "fixture": 61,
            "subfixture": None,
            "attribute": "SHUTTER",
            "value": "0",
            "preset_name": "BEAM RANDOM 5.5",
            "effect_name": None,
            "effect_flags": None,
        }
        assert data["values"][1]["value"] == "Release"
        assert data["values"][1]["subfixture"] == 2

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_cue_not_found_lists_available(self, mock_get_client, tmp_path, monkeypatch):
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        _write_export(tmp_path)
        mock_get_client.return_value = _mock_client(_LIST_SEQUENCE_RESPONSE, _EXPORT_RESPONSE)

        result = await cue_values.get_cue_values(sequence_id=2500, cue="99")
        data = json.loads(result)

        assert data["blocked"] is True
        assert "Cue 99 not found" in data["error"]
        assert data["available_cues"] == ["7", "7.2", "8"]
        assert data["risk_tier"] == "SAFE_READ"

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_missing_export_file_reports_console_response(self, mock_get_client, tmp_path, monkeypatch):
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        # No export file written — MA2 "failed silently"
        mock_get_client.return_value = _mock_client(_LIST_SEQUENCE_RESPONSE, _EXPORT_RESPONSE)

        result = await cue_values.get_cue_values(sequence_id=2500, cue="7")
        data = json.loads(result)

        assert data["blocked"] is True
        assert "not readable" in data["error"]
        assert data["console_response"] == _EXPORT_RESPONSE

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_sequence_listed_but_missing_from_export(self, mock_get_client, tmp_path, monkeypatch):
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        # Export contains a different sequence (index 0 → pool ID 1).
        other = _FIXTURE_XML.replace('<Sequ index="2499"', '<Sequ index="0"')
        _write_export(tmp_path, xml_text=other)
        mock_get_client.return_value = _mock_client(_LIST_SEQUENCE_RESPONSE, _EXPORT_RESPONSE)

        result = await cue_values.get_cue_values(sequence_id=2500, cue="7")
        data = json.loads(result)

        assert data["blocked"] is True
        assert "Sequence 2500 not found in the export XML" in data["error"]

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_temp_export_file_cleaned_up(self, mock_get_client, tmp_path, monkeypatch):
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        export_file = _write_export(tmp_path)
        mock_get_client.return_value = _mock_client(_LIST_SEQUENCE_RESPONSE, _EXPORT_RESPONSE)

        result = await cue_values.get_cue_values(sequence_id=2500, cue="7.2")

        assert json.loads(result)["value_count"] == 2
        # Temp export removed from disk (staging copy handled by read_console_file).
        assert not export_file.exists()

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_export_command_uses_overwrite_noconfirm(self, mock_get_client, tmp_path, monkeypatch):
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        _write_export(tmp_path)
        client = _mock_client(_LIST_SEQUENCE_RESPONSE, _EXPORT_RESPONSE)
        mock_get_client.return_value = client

        await cue_values.get_cue_values(sequence_id=2500, cue="7")

        commands = [call.args[0] for call in client.send_command_with_response.call_args_list]
        assert commands[0] == "list sequence"
        assert commands[1] == (
            'export Sequence 2500 "mcp_cue_test" /overwrite /noconfirm'
        )

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_temp_file_cleaned_up_on_cue_not_found(self, mock_get_client, tmp_path, monkeypatch):
        """Cleanup covers error paths too — the finally runs before the error reply."""
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        export_file = _write_export(tmp_path)
        mock_get_client.return_value = _mock_client(_LIST_SEQUENCE_RESPONSE, _EXPORT_RESPONSE)

        result = await cue_values.get_cue_values(sequence_id=2500, cue="99")

        assert json.loads(result)["blocked"] is True
        assert not export_file.exists()

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_orphan_cleanup_on_unreadable_export(self, mock_get_client, tmp_path, monkeypatch):
        """B3: read failure still attempts removal — no orphan in importexport/."""
        monkeypatch.setattr(cue_values, "_GMA2_DATA_ROOT", str(tmp_path))
        remove_mock = AsyncMock()
        monkeypatch.setattr(cue_values, "remove_console_file", remove_mock)
        mock_get_client.return_value = _mock_client(_LIST_SEQUENCE_RESPONSE, _EXPORT_RESPONSE)

        result = await cue_values.get_cue_values(sequence_id=2500, cue="7")
        data = json.loads(result)

        assert data["blocked"] is True
        assert "not readable" in data["error"]
        remove_mock.assert_awaited_once()  # best-effort cleanup was attempted


class TestFindCueLines:
    def test_value_absent_vs_empty_element(self):
        """<Value> missing → None; <Value/> present but empty → ""."""
        result = cue_values.find_cue_lines(_VALUE_VARIANTS_XML, 1, 1, 0)

        assert result["ok"] is True
        assert [v["value"] for v in result["values"]] == [None, ""]

    def test_subcue_match_is_exact(self):
        """sub 200 matches "7.2" only — not 7.1 (100) nor 7 (0)."""
        xml = _FIXTURE_XML
        for sub, expected_ok in [(200, True), (100, False), (0, True)]:
            result = cue_values.find_cue_lines(xml, 2500, 7, sub)
            assert result["ok"] is expected_ok, f"sub_number {sub}"
