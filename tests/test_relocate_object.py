"""Tests for the relocate_object composite tool (move + macro text-ref fix)."""

import json
from unittest.mock import AsyncMock, patch
from xml.sax.saxutils import escape

import pytest

from src.mcp_tools.macro_xml import parse_macro_export
from src.server import relocate_object

MA_NS = "http://schemas.malighting.de/grandma2/xml/MA"

MISSING = "Error #14: OBJECT DOES NOT EXIST"


def _macro_xml(macros):
    """[(id, name, [lines])] -> MA2 macro export XML string (BOM included)."""
    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<MA xmlns="{MA_NS}" major_vers="3" minor_vers="9" stream_vers="63">',
    ]
    for mid, name, lines in macros:
        parts.append(f'  <Macro index="{mid - 1}" name="{escape(name)}">')
        for i, line in enumerate(lines):
            parts.append(
                f'    <Macroline index="{i}"><text>{escape(line)}</text></Macroline>'
            )
        parts.append("  </Macro>")
    parts.append("</MA>")
    return "\ufeff" + "\n".join(parts)


class FakeClient:
    """Fake telnet client with a tiny in-memory show model.

    Understands: Info Effect <id>, move effect <a> at <b>, list macro,
    export Macro ... "<file>" ..., import "<file>" at Macro <id> ...
    """

    def __init__(self, macros_dir):
        self.macros_dir = macros_dir
        self.sent: list[str] = []
        self.effects: dict[int, str] = {14: "WAH GWAN"}
        self.macros: dict[int, tuple[str, list[str]]] = {
            70: ("FIX MACRO", [
                "SetVar $fx_id = 14",       # assignment match — not auto-fixed
                "Select Effect 14",          # keyword match — auto-fixed
                "Label Sequence 1 'THK'",    # no match
            ]),
            71: ("UNRELATED", ["ClearAll"]),
        }

    async def send_command_with_response(self, cmd: str) -> str:
        self.sent.append(cmd)
        low = cmd.lower()
        if low.startswith("info effect"):
            eid = int(cmd.split()[-1])
            if eid in self.effects:
                return f"Name: {self.effects[eid]}\nEffect {eid}\n"
            return MISSING
        if low.startswith("move effect"):
            src, tgt = int(cmd.split()[2]), int(cmd.split()[4])
            self.effects[tgt] = self.effects.pop(src)
            return "OK"
        if low == "list macro":
            return "\n".join(
                f"Macro {mid} {mid}  {name}" for mid, (name, _) in sorted(self.macros.items())
            )
        if low.startswith("export macro"):
            fname = cmd.split('"')[1]
            tokens = cmd.split()
            ids = self.macros.keys() if tokens[3] == "thru" else [int(tokens[2])]
            self.macros_dir.mkdir(parents=True, exist_ok=True)
            payload = _macro_xml([
                (mid, self.macros[mid][0], self.macros[mid][1])
                for mid in sorted(ids)
            ])
            (self.macros_dir / f"{fname}.xml").write_text(payload, encoding="utf-8")
            return f"Exported to {fname}.xml"
        if low.startswith("import "):
            fname = cmd.split('"')[1]
            mid = int(cmd.split()[-2])
            path = self.macros_dir / f"{fname}.xml"
            parsed = parse_macro_export(path.read_text(encoding="utf-8-sig"))
            mac = next(m for m in parsed if m["id"] == mid)
            self.macros[mid] = (mac["name"], mac["lines"])
            return "OK"
        return "OK"


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    """Patch _GMA2_DATA_ROOT to tmp_path and build a fake client for it."""
    monkeypatch.setattr("src.mcp_tools.composite._GMA2_DATA_ROOT", str(tmp_path))
    client = FakeClient(tmp_path / "macros")
    return client, tmp_path / "macros"


async def _run(client, **kwargs):
    with patch("src.server.get_client", new=AsyncMock(return_value=client)):
        return await relocate_object(**kwargs)


class TestRelocateObjectGates:
    async def test_blocked_without_confirm(self, fake_env):
        client, _ = fake_env
        result = json.loads(await _run(
            client, object_type="effect", source_id=14, target_id=2513,
            confirm_destructive=False,
        ))
        assert result["blocked"] is True
        assert client.sent == []

    async def test_invalid_object_type_blocked(self, fake_env):
        client, _ = fake_env
        result = json.loads(await _run(
            client, object_type="widget", source_id=14, target_id=2513,
            confirm_destructive=True,
        ))
        assert result["blocked"] is True
        assert client.sent == []

    async def test_source_missing(self, fake_env):
        client, _ = fake_env
        client.effects.clear()
        result = json.loads(await _run(
            client, object_type="effect", source_id=14, target_id=2513,
            confirm_destructive=True,
        ))
        assert result["blocked"] is True
        assert "does not exist" in result["error"]
        assert client.sent == ["Info Effect 14"]

    async def test_target_occupied_blocks_move(self, fake_env):
        client, _ = fake_env
        client.effects[2513] = "OCCUPIED"
        result = json.loads(await _run(
            client, object_type="effect", source_id=14, target_id=2513,
            confirm_destructive=True,
        ))
        assert result["blocked"] is True
        assert "SWAP" in result["error"]
        assert not any(c.startswith("move") for c in client.sent)


class TestRelocateObjectHappyPath:
    async def test_move_fix_and_verify(self, fake_env):
        client, macros_dir = fake_env
        result = json.loads(await _run(
            client, object_type="effect", source_id=14, target_id=2513,
            confirm_destructive=True,
        ))

        assert result["moved"] is True
        assert result["risk_tier"] == "DESTRUCTIVE"
        assert "move effect 14 at 2513" in client.sent

        # Macro 70 re-imported with the keyword line patched, assignment untouched
        assert 'import "mcp_relocate_fix" at Macro 70 /noconfirm' in client.sent
        assert client.macros[70][1] == [
            "SetVar $fx_id = 14",
            "Select Effect 2513",
            "Label Sequence 1 'THK'",
        ]
        assert result["macros_fixed"] == [
            {"macro_id": 70, "name": "FIX MACRO", "lines_fixed": 1}
        ]

        # Report carries the matched line text
        found = {(m["line_num"], m["match_kind"]): m["line_text"]
                 for m in result["macro_refs_found"]}
        assert found[(1, "assignment")] == "SetVar $fx_id = 14"
        assert found[(2, "keyword")] == "Select Effect 14"

        # Verification: re-scan found 0 keyword matches, 1 assignment left
        assert result["verification"]["keyword_matches_after"] == 0
        assert len(result["remaining_assignment_matches"]) == 1
        assert result["verification"]["target_exists"] is True
        assert result["verification"]["source_empty"] is True

        # Temp files cleaned up
        assert not (macros_dir / "mcp_relocate_scan.xml").exists()
        assert not (macros_dir / "mcp_relocate_fix.xml").exists()
        assert not (macros_dir / "mcp_relocate_verify.xml").exists()

    async def test_multiple_keyword_lines_in_one_macro(self, fake_env):
        client, _ = fake_env
        client.macros[70] = ("FIX MACRO", [
            "Select Effect 14",
            "ClearAll",
            "Select Effect 14",
        ])
        result = json.loads(await _run(
            client, object_type="effect", source_id=14, target_id=2513,
            confirm_destructive=True,
        ))
        assert result["macros_fixed"][0]["lines_fixed"] == 2
        assert client.macros[70][1] == [
            "Select Effect 2513",
            "ClearAll",
            "Select Effect 2513",
        ]
        assert result["verification"]["keyword_matches_after"] == 0

    async def test_detail_macro_includes_full_lines(self, fake_env):
        client, _ = fake_env
        result = json.loads(await _run(
            client, object_type="effect", source_id=14, target_id=2513,
            detail="macro", confirm_destructive=True,
        ))
        assert result["detail"] == "macro"
        assert result["matched_macros"] == [{
            "macro_id": 70,
            "macro_name": "FIX MACRO",
            "lines": [
                "SetVar $fx_id = 14",
                "Select Effect 14",
                "Label Sequence 1 'THK'",
            ],
        }]


class TestRelocateObjectAuditOnly:
    async def test_fix_macro_refs_false_sends_no_reimport(self, fake_env):
        client, _ = fake_env
        result = json.loads(await _run(
            client, object_type="effect", source_id=14, target_id=2513,
            fix_macro_refs=False, confirm_destructive=True,
        ))
        assert result["moved"] is True
        assert not any(c.startswith("import") for c in client.sent)
        assert not any("mcp_relocate_verify" in c for c in client.sent)
        assert result["macros_fixed"] == []
        # Audit lists what WOULD be fixed (both match kinds, with line text)
        kinds = {m["match_kind"] for m in result["macro_refs_found"]}
        assert kinds == {"keyword", "assignment"}
        assert len(result["remaining_assignment_matches"]) == 1
        # Macro untouched on the console
        assert client.macros[70][1][1] == "Select Effect 14"
