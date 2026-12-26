"""Regression tests for detect_dmx_address_conflicts (src/mcp_tools/operations.py).

Live audit 2026-12-14 (show "thk 2027 - v2"): the tool reported 0 fixtures
checked on a 116-fixture patch. Its parser dropped every `list fixture` data
row — they all start with the keyword "Fixture" (the filter excluded exactly
those) — and on ANSI-coloured responses the first token is an escape sequence,
so int() failed on every row. The real duplicate found by hand during the
audit (remotes 4 and 116 both patched at 200.016) went undetected.

Rows below are modelled on captured THK output (dataset/tool_calls.jsonl,
3.9.63): `Fixture <page> <label> <fixid> <chaid> <typeid> <type> <U.AAA>
<params> <XYZ...> (<n>)`, with `\n\r` line endings and ANSI chrome.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.server import detect_dmx_address_conflicts

# One `list fixture` data row in the live THK shape (spacing approximated —
# the parser anchors on whitespace, not column positions).
_UNPATCHED_ROW = (
    "Fixture     2 EMPTY          2      -      5 Generic LED"
    "       (-)   No            0.00   0.00  0.00  0.00  0.00  0.00"
    "                (1)"
)


def _row(fixture_no: int, label: str, patch: str, type_id: int = 20, type_name: str = "0_REMOTE THK") -> str:
    return (
        f"Fixture     {fixture_no} {label}  {fixture_no}      -"
        f"      {type_id} {type_name}                     {patch}  No"
        "            0.00   0.00  0.00  0.00  0.00  0.00"
        "                (1)"
    )


def _console_response(rows: list[str], ansi_rows: bool = False) -> str:
    """Wrap data rows in console chrome: echo line, header, `\n\r` endings, prompt."""
    if ansi_rows:
        rows = [r.replace("Fixture", "\x1b[32mFixture\x1b[37m", 1) for r in rows]
    return (
        "Executing : \x1b[32mList\x1b[37m Fixture\x1b[0m\n\r"
        "\x1b[32m               Name           FixId  ChaId  TypNo  TypeName"
        "                    DMXAddress  Params ...\x1b[0m\n\r"
        + "\n\r".join(rows)
        + "\n\r[Fixture]>\x1b[K"
    )


# THK-shaped patch: the audit's real duplicate (remotes 4/116 @ 200.016),
# two clean fixtures on other universes, one unpatched fixture.
THK_ROWS = [
    _row(4, "REMOTE 4", "200.016"),
    _row(116, "REMOTE 116", "200.016"),
    _row(1, "DALLE 1", "150.480", type_id=11, type_name="0_DALLE LED MASTER THK"),
    _row(101, "SPOT 1", "1.300", type_id=4, type_name="Phantom 50 LED Spot 8 channel"),
    _UNPATCHED_ROW,
]


async def _run(rows: list[str], ansi_rows: bool = False, **kwargs):
    mock_client = MagicMock()
    mock_client.send_command_with_response = AsyncMock(
        return_value=_console_response(rows, ansi_rows=ansi_rows)
    )
    with patch("src.server.get_client", return_value=mock_client):
        result = await detect_dmx_address_conflicts(**kwargs)
    return json.loads(result)


@pytest.mark.asyncio
async def test_duplicate_start_address_detected():
    """Core regression: rows starting with 'Fixture' must be parsed, not filtered."""
    data = await _run(THK_ROWS)

    assert data["total_fixtures_checked"] == 4  # unpatched row excluded
    assert data["conflicts"] == [
        {"universe": 200, "fixture_a": 4, "fixture_b": 116, "address": 16}
    ]
    assert data["status"] == "FAIL"
    assert data["clean_universes"] == [1, 150]


@pytest.mark.asyncio
async def test_ansi_coloured_output_parsed():
    """Same patch with ANSI codes on the data rows (audit's failure mode)."""
    data = await _run(THK_ROWS, ansi_rows=True)

    assert data["total_fixtures_checked"] == 4
    assert data["conflicts"] == [
        {"universe": 200, "fixture_a": 4, "fixture_b": 116, "address": 16}
    ]
    assert data["status"] == "FAIL"


@pytest.mark.asyncio
async def test_universe_filter():
    data_200 = await _run(THK_ROWS, universe_id=200)
    assert data_200["total_fixtures_checked"] == 2
    assert len(data_200["conflicts"]) == 1
    assert data_200["universe_filter"] == 200

    data_1 = await _run(THK_ROWS, universe_id=1)
    assert data_1["total_fixtures_checked"] == 1
    assert data_1["conflicts"] == []
    assert data_1["clean_universes"] == [1]
    assert data_1["status"] == "PASS"


@pytest.mark.asyncio
async def test_clean_patch_passes():
    rows = [
        _row(1, "DALLE 1", "150.480", type_id=11, type_name="0_DALLE LED MASTER THK"),
        _row(101, "SPOT 1", "1.300", type_id=4, type_name="Phantom 50 LED Spot 8 channel"),
        _row(102, "SPOT 2", "1.308", type_id=4, type_name="Phantom 50 LED Spot 8 channel"),
    ]
    data = await _run(rows)

    assert data["conflicts"] == []
    assert data["total_fixtures_checked"] == 3
    assert data["clean_universes"] == [1, 150]
    assert data["status"] == "PASS"
    assert "warning" not in data


@pytest.mark.asyncio
async def test_nothing_parsed_warns_instead_of_silent_pass():
    """0 fixtures checked must never look like a clean patch (the original bug)."""
    data = await _run([_UNPATCHED_ROW])

    assert data["total_fixtures_checked"] == 0
    assert data["conflicts"] == []
    assert "warning" in data
