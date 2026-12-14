"""Tests for the assign_preset_to_cue tool (silent no-op detection).

Fully mocked — no live console. FakeClient simulates the Info/Export/Store
telnet round-trips and writes real MA2 sequence XML into a tmp data root,
so the export → file_bridge → parse → diff pipeline is exercised end to end.
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

import src.server  # noqa: F401  (registers tools first; avoids the src.server import cycle)
from src.mcp_tools.cue_values import parse_cue_ref
from src.mcp_tools.preset_assign import (
    _preset_ref_in_name,
    assign_preset_to_cue,
    expand_fixture_ids,
    has_subfixture_range,
    parse_cue_snapshot,
)

MA_NS = "http://schemas.malighting.de/grandma2/xml/MA"
PRESET_NAME = "Spot open wide 6.3"
PRESET_NAME_OTHER = "COLORRGB 4.6"  # a DIFFERENT preset's ref (live c.16 case)

DEFAULT_KWARGS = {
    "sequence_id": 3500,
    "cue": "3",
    "fixtures": "105 + 110",
    "preset": "6.3",
    "confirm_destructive": True,
}


def _seq_xml(entries, number=3, sub_number=0):
    """[(fixture_id, attr, value, preset|None)] -> MA2 sequence export XML."""
    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<MA xmlns="{MA_NS}" major_vers="3" minor_vers="9" stream_vers="63">',
        '\t<Info datetime="2026-12-14T12:00:00" showfile="test" />',
        '\t<Sequ index="3499">',
        '\t\t<Cue index="2">',
        f'\t\t\t<Number number="{number}" sub_number="{sub_number}" />',
        '\t\t\t<CueDatas>',
    ]
    for fid, attr, value, preset in entries:
        parts.append('\t\t\t\t<CueData value_multipart_index="0" effect_multipart_index="0">')
        parts.append(
            f'\t\t\t\t\t<Channel fixture_id="{fid}" channel_id="{fid}" '
            f'attribute_name="{attr}" />'
        )
        parts.append(f'\t\t\t\t\t<Value>{value}</Value>')
        if preset:
            parts.append(f'\t\t\t\t\t<Preset name="{preset}">')
            parts.append('\t\t\t\t\t\t<No>1</No>')
            parts.append('\t\t\t\t\t</Preset>')
        parts.append('\t\t\t\t</CueData>')
    parts += ["\t\t\t</CueDatas>", "\t\t</Cue>", "\t</Sequ>", "</MA>"]
    return "\ufeff" + "\n".join(parts)


class FakeClient:
    """Fake telnet client with a tiny in-memory sequence model.

    mode: "written" (store attaches the preset reference everywhere),
          "noop"    (store changes nothing — the 2026-12-14 silent no-op),
          "partial" (only fixture 105 gets the reference).
    The live c.16 false-positive scenario ("preexisting_other") is seeded
    by the test: entries carrying ANOTHER preset's ref, mode left "noop".
    """

    def __init__(self, data_root, entries=None, mode="written"):
        self.data_root = data_root
        self.mode = mode
        self.sent: list[str] = []
        self.sequence_exists = True
        self.preset_exists = True
        self.fail_on = None  # command prefix -> reject with Error #66
        self.fail_nth = None  # 1-based sent-command index -> reject with Error #66
        self.corrupt_after = False  # write error text instead of XML for the after export
        self.cue_number = 3  # (number, sub_number) encoded in the exported XML
        self.sub_number = 0
        self.entries = list(entries) if entries is not None else [
            (105, "PAN", "50", None),
            (105, "TILT", "40", None),
            (110, "PAN", "60", None),
            (110, "TILT", "45", None),
        ]

    async def send_command_with_response(self, cmd: str) -> str:
        self.sent.append(cmd)
        if self.fail_nth is not None and len(self.sent) == self.fail_nth:
            return "Error #66 CANNOT ASSIGN"
        low = cmd.lower()
        if low.startswith("info preset"):
            if self.preset_exists:
                return "Name: Spot open wide\nPreset 6.3\n"
            return "Preset 6.3 NOT FOUND"
        if low.startswith("info sequence"):
            if self.sequence_exists:
                return "Name: OUTSIDE\nSequence 3500\n"
            return "Sequence 3500 NOT FOUND"
        if low.startswith("export sequence"):
            if not self.sequence_exists:
                return "Error #14: OBJECT DOES NOT EXIST"
            fname = cmd.split('"')[1]
            ie_dir = self.data_root / "importexport"
            ie_dir.mkdir(parents=True, exist_ok=True)
            if self.corrupt_after and "after" in fname:
                # Console gave us error text instead of XML — B1 case.
                (ie_dir / f"{fname}.xml").write_text(
                    "Error #14: OBJECT DOES NOT EXIST", encoding="utf-8"
                )
            else:
                (ie_dir / f"{fname}.xml").write_text(
                    _seq_xml(self.entries, self.cue_number, self.sub_number),
                    encoding="utf-8",
                )
            return f"Exported to {fname}.xml"
        if low.startswith("store cue"):
            if self.fail_on and low.startswith(self.fail_on):
                return "Error #66 CANNOT ASSIGN"
            self.sequence_exists = True
            if self.mode == "written":
                self.entries = [
                    (fid, attr, value, PRESET_NAME)
                    for fid, attr, value, _ in self.entries
                ]
            elif self.mode == "partial":
                self.entries = [
                    (fid, attr, value, PRESET_NAME if fid == 105 else None)
                    for fid, attr, value, _ in self.entries
                ]
            # mode == "noop": nothing happens — the silent no-op case
            return "Ok"
        if self.fail_on and low.startswith(self.fail_on):
            return "Error #66 CANNOT ASSIGN"
        if low.startswith("at preset"):
            return f"Executing : At Preset {cmd.split()[-1]}"
        if low.startswith("preset"):
            return f"Executing : Call Preset {cmd.split()[-1]}"
        return "Ok"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """tmp data root + hermetic env (no VM bridge) + fresh fake client."""
    monkeypatch.setattr("src.mcp_tools.preset_assign._GMA2_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("GMA2_VM_NAME", raising=False)
    return FakeClient(tmp_path), tmp_path


async def _run(client, **kwargs):
    kw = dict(DEFAULT_KWARGS)
    kw.update(kwargs)
    with patch("src.server.get_client", new=AsyncMock(return_value=client)):
        return await assign_preset_to_cue(**kw)


class TestGates:
    async def test_blocked_without_confirm(self, env):
        client, _ = env
        result = json.loads(await _run(client, confirm_destructive=False))
        assert result["blocked"] is True
        assert result["risk_tier"] == "DESTRUCTIVE"
        assert client.sent == []

    async def test_invalid_preset_format_blocked(self, env):
        client, _ = env
        result = json.loads(await _run(client, preset="6"))
        assert result["blocked"] is True
        assert "T.N" in result["error"]
        assert client.sent == []

    async def test_invalid_cue_blocked(self, env):
        client, _ = env
        result = json.loads(await _run(client, cue="abc"))
        assert result["blocked"] is True
        assert client.sent == []

    async def test_cue_with_4_decimals_blocked(self, env):
        """Thousandths can't encode 4+ decimals — parse_cue_ref rejects,
        the gate blocks before anything is sent."""
        client, _ = env
        result = json.loads(await _run(client, cue="1.1234"))
        assert result["blocked"] is True
        assert client.sent == []

    async def test_subfixture_range_pre_rejected(self, env):
        client, _ = env
        result = json.loads(await _run(client, fixtures="61.2 Thru 72.2"))
        assert result["blocked"] is True
        assert "ILLEGAL RANGE" in result["error"]
        assert "61.2 + 62.2" in result["error"]  # the explicit-list workaround
        assert client.sent == []


class TestHappyPath:
    async def test_written_verdict_and_commands(self, env):
        client, tmp_path = env
        result = json.loads(await _run(client))

        assert result["verdict"] == "written"
        assert result["counts"] == {
            "observed": 2, "referenced": 2, "assigned": 2,
            "changed": 2, "not_referenced": 0,
        }
        assert result["diagnostics"]["preset_ref_preexisting"] is False
        assert result["commands_sent"] == [
            "clearall",
            "fixture 105 + 110",
            "at preset 6.3",
            "store cue 3 sequence 3500 /merge /noconfirm",
            "clearall",
        ]
        assert result["preset_slot_exists"] is True

        by_fixture = {f["fixture"]: f for f in result["fixtures_detail"]}
        assert set(by_fixture) == {105, 110}
        pan = by_fixture[105]["attributes"]["PAN"]
        assert pan["status"] == "preset_added"
        assert pan["before"] == {"value": "50", "preset": None}
        assert pan["after"] == {"value": "50", "preset": PRESET_NAME}
        assert by_fixture[105]["preset_assigned"] is True
        assert all(f["verdict"] == "changed" for f in result["fixtures_detail"])

        # Export files cleaned up
        ie = tmp_path / "importexport"
        assert not (ie / "mcp_preset_assign_before.xml").exists()
        assert not (ie / "mcp_preset_assign_after.xml").exists()

    async def test_effects_flag_and_no_merge(self, env):
        client, _ = env
        result = json.loads(await _run(client, effects=False, merge=False))
        store_cmd = result["commands_sent"][3]
        # noconfirm defaults to True — only merge is dropped here
        assert store_cmd == "store cue 3 sequence 3500 /noconfirm /effects=false"

    async def test_range_fixtures_expanded(self, env):
        client, _ = env
        client.entries = [(201, "PAN", "10", None), (212, "PAN", "20", None)]
        result = json.loads(await _run(client, fixtures="201 thru 212"))
        assert result["verdict"] == "written"
        # Fixtures 202-211 have no cue data -> listed as missing, not "partial"
        assert result["counts"]["observed"] == 2
        assert 205 in result["missing_fixtures"]
        assert len(result["missing_fixtures"]) == 10

    async def test_subcue_store_and_snapshot(self, env):
        """T3 — cue="3.5": store targets 3.5, snapshot matches sub_number 500."""
        client, _ = env
        client.cue_number = 3
        client.sub_number = 500  # MA2 XML thousandths encoding for ".5"
        result = json.loads(await _run(client, cue="3.5"))
        assert result["commands_sent"][3] == "store cue 3.5 sequence 3500 /merge /noconfirm"
        assert result["verdict"] == "written"
        assert result["counts"]["observed"] == 2

    async def test_subcue_trailing_zero_matches_decimal(self, env):
        """cue="3.10": the store command keeps the literal "3.10" (the console
        re-parses it identically to "3.1"), and the snapshot matches sub 100
        — the ×1000 decimal model, NOT a positional subcue."""
        client, _ = env
        client.cue_number = 3
        client.sub_number = 100
        result = json.loads(await _run(client, cue="3.10"))
        assert result["commands_sent"][3] == "store cue 3.10 sequence 3500 /merge /noconfirm"
        assert result["verdict"] == "written"
        assert result["counts"]["observed"] == 2


class TestNoOpDetection:
    async def test_noop_detected_with_diagnosis(self, env):
        client, _ = env
        client.mode = "noop"
        result = json.loads(await _run(client))

        assert result["verdict"] == "no_op"
        assert result["counts"]["referenced"] == 0
        assert result["counts"]["changed"] == 0
        diag = result["diagnostics"]
        assert diag["values_changed_without_preset_ref"] is False
        assert "programmer" in diag["diagnosis"]
        assert "already present" in diag["diagnosis"]
        assert any("already identical" in s for s in diag["suggestions"])
        assert any("effects=False" in s for s in diag["suggestions"])
        # The old "consider the at preset form" suggestion is gone — the
        # chain already uses it.
        assert not any("upstream #92" in s for s in diag["suggestions"])

    async def test_noop_missing_preset_slot_diagnosed(self, env):
        client, _ = env
        client.mode = "noop"
        client.preset_exists = False
        result = json.loads(await _run(client))
        assert result["verdict"] == "no_op"
        assert result["preset_slot_exists"] is False
        assert any("empty/missing" in s for s in result["diagnostics"]["suggestions"])

    async def test_partial_verdict(self, env):
        client, _ = env
        client.mode = "partial"
        result = json.loads(await _run(client))
        assert result["verdict"] == "partial"
        # Only fixture 105 changed (gained the reference); 110 stayed identical
        assert result["counts"] == {
            "observed": 2, "referenced": 1, "assigned": 1,
            "changed": 1, "not_referenced": 1,
        }
        by_fixture = {f["fixture"]: f for f in result["fixtures_detail"]}
        assert by_fixture[105]["preset_referenced"] is True
        assert by_fixture[105]["preset_assigned"] is True
        assert by_fixture[110]["preset_referenced"] is False
        assert by_fixture[110]["preset_assigned"] is False
        assert by_fixture[110]["verdict"] == "unchanged"

    async def test_op2_preexisting_other_presets_is_noop(self, env):
        """Live c.16 false positive: refs to OTHER presets (COLORRGB 4.6,
        ZOOM 6.19) already in the cue, store changed nothing → no_op,
        NEVER "written" — the assigned preset's ref was not written."""
        client, _ = env
        client.entries = [
            (105, "PAN", "50", PRESET_NAME_OTHER),
            (105, "TILT", "40", "ZOOM 6.19"),
            (110, "PAN", "60", PRESET_NAME_OTHER),
            (110, "TILT", "45", "ZOOM 6.19"),
        ]
        # mode "noop": the store changes nothing (refs stay the other presets')
        client.mode = "noop"
        result = json.loads(await _run(client))
        assert result["verdict"] == "no_op"
        assert result["counts"] == {
            "observed": 2, "referenced": 2, "assigned": 0,
            "changed": 0, "not_referenced": 0,
        }
        diag = result["diagnostics"]
        assert diag["preset_ref_preexisting"] is True
        assert "Nothing changed" in diag["diagnosis"]
        assert any("other presets" in s for s in diag["suggestions"])

    async def test_c3_identical_values_noop(self, env):
        """c.3 case: values already identical, no reference anywhere →
        no_op with the "values already present" diagnosis."""
        client, _ = env
        client.mode = "noop"  # store writes nothing (values identical)
        result = json.loads(await _run(client))
        assert result["verdict"] == "no_op"
        assert result["counts"]["referenced"] == 0
        assert "already present" in result["diagnostics"]["diagnosis"]

    async def test_ref_preexisting_signal(self, env):
        """B2 — references already in the cue before the store and nothing
        changed: verdict no_op (changed == 0), the preexisting signal is
        the honest secondary flag."""
        client, _ = env
        client.entries = [
            (105, "PAN", "50", PRESET_NAME),
            (105, "TILT", "40", PRESET_NAME),
            (110, "PAN", "60", PRESET_NAME),
            (110, "TILT", "45", PRESET_NAME),
        ]
        result = json.loads(await _run(client))
        assert result["verdict"] == "no_op"
        assert result["counts"]["changed"] == 0
        assert result["counts"]["referenced"] == 2
        diag = result["diagnostics"]
        assert diag["preset_ref_preexisting"] is True
        assert any("already present" in s for s in diag["suggestions"])


class TestFailureModes:
    async def test_store_rejected_aborts_chain(self, env):
        client, tmp_path = env
        client.fail_on = "store cue"
        result = json.loads(await _run(client))

        assert result["blocked"] is True
        assert result["store_applied"] is False
        assert result["error_code"] == 66
        assert "CANNOT ASSIGN" in result["error"]
        # The trailing ClearAll was never sent (sequence aborts at the store)
        assert len(result["commands_sent"]) == 4
        assert not (tmp_path / "importexport" / "mcp_preset_assign_after.xml").exists()

    async def test_missing_sequence_before_store(self, env):
        client, _ = env
        client.sequence_exists = False
        result = json.loads(await _run(client))

        # Store created the sequence; before-snapshot empty, after has refs
        assert result["verdict"] == "written"
        assert any("Pre-store export not readable" in n for n in result["notes"])

    async def test_clearall_after_store_rejected(self, env):
        """T1 — the TRAILING ClearAll is rejected: store_applied=True, clean
        abort, and the before-export file is cleaned up (B1)."""
        client, tmp_path = env
        # Sent order: info preset(1), info sequence(2), export before(3),
        # clearall(4), fixture(5), preset(6), store(7), clearall(8) <- fails
        client.fail_nth = 8
        result = json.loads(await _run(client))

        assert result["blocked"] is True
        assert result["store_applied"] is True
        assert result["error_code"] == 66
        assert "clearall" in result["error"]
        assert len(result["commands_sent"]) == 5  # chain aborted at step 5
        ie = tmp_path / "importexport"
        assert not (ie / "mcp_preset_assign_before.xml").exists()
        assert not (ie / "mcp_preset_assign_after.xml").exists()

    async def test_corrupt_after_export_parse_error(self, env):
        """T7 — after-export contains error text instead of XML: ParseError
        surfaces as a clean error JSON (store_applied=True) AND cleanup runs
        (B1 — no file left behind)."""
        client, tmp_path = env
        client.corrupt_after = True
        result = json.loads(await _run(client))

        assert "error" in result
        assert "not valid XML" in result["error"]
        assert result["store_applied"] is True
        ie = tmp_path / "importexport"
        assert not (ie / "mcp_preset_assign_before.xml").exists()
        assert not (ie / "mcp_preset_assign_after.xml").exists()


class TestHelpers:
    def test_expand_fixture_ids(self):
        assert expand_fixture_ids("105 + 110") == [105, 110]
        assert expand_fixture_ids("201 thru 212") == list(range(201, 213))
        assert expand_fixture_ids("212 thru 201") == list(range(212, 200, -1))
        assert expand_fixture_ids("201 thru") is None
        assert expand_fixture_ids("61.2") is None

    def test_has_subfixture_range(self):
        assert has_subfixture_range("61.2 Thru 72.2") is True
        assert has_subfixture_range("201 thru 212") is False
        assert has_subfixture_range("61.2 + 62.2 + 72.2") is False

    def test_preset_ref_in_name(self):
        # MA2 writes "<label> T.N" — the ref is the last token
        assert _preset_ref_in_name("Spot open wide 6.3", "6.3") is True
        assert _preset_ref_in_name("TILT 0 2.7", "2.7") is True
        assert _preset_ref_in_name("2.7", "2.7") is True
        # Other presets' refs never match
        assert _preset_ref_in_name("COLORRGB 4.6", "2.7") is False
        assert _preset_ref_in_name("ZOOM 6.19", "6.19") is True  # its own ref
        assert _preset_ref_in_name("ZOOM 6.19", "6.9") is False
        # A label ending in a similar number cannot collide (full token)
        assert _preset_ref_in_name("SOMETHING 12.7", "2.7") is False
        assert _preset_ref_in_name("", "2.7") is False

    def test_parse_cue_snapshot(self):
        xml = _seq_xml([(105, "PAN", "50", "Spot open wide 6.3"), (110, "TILT", "45", None)])
        snap = parse_cue_snapshot(xml, "3")
        assert snap == {
            105: {"PAN": {"value": "50", "preset": "Spot open wide 6.3"}},
            110: {"TILT": {"value": "45", "preset": None}},
        }
        assert parse_cue_snapshot(xml, "9") == {}

    def test_parse_cue_ref_real_data_consistency(self):
        """Coherence with the real thk 2027 - v2 exports + the live check
        (Store Cue 7.2 → sub_number 200): sub = decimal fraction × 1000,
        exact integer scaling — no positional subcue family."""
        assert parse_cue_ref("7") == (7, 0)
        assert parse_cue_ref("7.1") == (7, 100)
        assert parse_cue_ref("7.2") == (7, 200)    # live-verified 14 déc. 2026
        assert parse_cue_ref("7.99") == (7, 990)
        assert parse_cue_ref("1.101") == (1, 101)  # ATILLI seq 2700
        assert parse_cue_ref("16.001") == (16, 1)  # SUNRISE seq 2200
        assert parse_cue_ref("35.01") == (35, 10)
        assert parse_cue_ref("2.02") == (2, 20)
        assert parse_cue_ref("3.41") == (3, 410)
        # "3.10" ≡ "3.1" — the trailing zero is NOT a positional subcue
        assert parse_cue_ref("7.10") == (7, 100)
        assert parse_cue_ref("3.10") == (3, 100)
        assert parse_cue_ref("35.10") == (35, 100)
        # 4+ decimals are rejected (thousandths can't encode them)
        assert parse_cue_ref("7.1234") is None

    def test_parse_cue_snapshot_subcue_matching(self):
        """Subcue millièmes: real-encoding XML matches — and neighbours never
        do. "7.10" resolves to sub 100 (≡ "7.1") under the ×1000 model."""
        entries = [(105, "PAN", "50", None)]
        expected = {105: {"PAN": {"value": "50", "preset": None}}}
        for cue, sub in (
            ("7.1", 100), ("7.2", 200), ("7.10", 100), ("3.10", 100),
            ("1.101", 101), ("16.001", 1), ("35.01", 10),
        ):
            number = int(cue.split(".")[0])
            xml = _seq_xml(entries, number=number, sub_number=sub)
            assert parse_cue_snapshot(xml, cue) == expected, cue
        # Neighbouring sub_numbers must not match
        xml_100 = _seq_xml(entries, number=7, sub_number=100)
        assert parse_cue_snapshot(xml_100, "7.2") == {}
        xml_200 = _seq_xml(entries, number=7, sub_number=200)
        assert parse_cue_snapshot(xml_200, "7.1") == {}
        # Malformed reference → clear ValueError (the tool gate blocks earlier)
        with pytest.raises(ValueError):
            parse_cue_snapshot(xml_100, "7.1234")
