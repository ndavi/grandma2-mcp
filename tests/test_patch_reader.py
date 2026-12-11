"""Unit tests for `list fixture` row parsing in show_strategies.patch_reader.

Regression (fixed 2026-12-11): on 3.9.63.11 (show "jael 2026 - saucisse") the
ChaId column shows "-" on patched fixtures; the row regex used to require a
numeric ChaId, so summarize_patch reported fixture_count=0 on a 39-fixture
patch and analyze_patch_types / the type-based tools were blind.
"""

from unittest.mock import AsyncMock

import pytest

from src.show_strategies.patch_reader import _FIXTURE_ROW_RE, summarize_patch

# Rows copied from the live console (raw `list fixture` output, 3.9.63.11).
LIVE_ROW_DASH = (
    "Fixture     1 STROBE         1      -      10 Mega Strobe 5000 2 channel"
    "     2.500  No            0.00  0.00  0.00  0.00  0.00  0.00"
    "                (1)"
)
LIVE_ROW_SPOT = (
    "Fixture   101 SPOT 1         101    -      4 Phantom 50 LED Spot 8 channel"
    "   1.300  No            0.00  0.00  0.00  0.00  0.00  0.00"
    "                (1)"
)
# Canonical example from the patch_reader comment (numeric ChaId).
NUMERIC_CHAID_ROW = (
    "Fixture   1 HY B-EYE K25 1   1      1      32 Zoom Wash 1240 18 Channel"
    "   1.001  No  ..."
)


def test_row_with_dash_chaid_is_parsed():
    match = _FIXTURE_ROW_RE.match(LIVE_ROW_DASH)
    assert match is not None
    assert match.group("name") == "STROBE"
    assert match.group("id") == "1"
    assert match.group("type") == "10 Mega Strobe 5000 2 channel"
    assert match.group("patch") == "2.500"


def test_row_with_numeric_chaid_still_parsed():
    match = _FIXTURE_ROW_RE.match(NUMERIC_CHAID_ROW)
    assert match is not None
    assert match.group("name") == "HY B-EYE K25 1"
    assert match.group("id") == "1"
    assert match.group("type") == "32 Zoom Wash 1240 18 Channel"
    assert match.group("patch") == "1.001"


def test_name_with_spaces_and_multi_digit_id():
    match = _FIXTURE_ROW_RE.match(LIVE_ROW_SPOT)
    assert match is not None
    assert match.group("name") == "SPOT 1"
    assert match.group("id") == "101"
    assert match.group("type") == "4 Phantom 50 LED Spot 8 channel"
    assert match.group("patch") == "1.300"


def test_finditer_on_multiline_listing():
    raw = f"header line\n{LIVE_ROW_DASH}\n{LIVE_ROW_SPOT}\ntrailer"
    matches = list(_FIXTURE_ROW_RE.finditer(raw))
    assert [m.group("id") for m in matches] == ["1", "101"]


def test_header_and_unpatched_rows_do_not_match():
    assert _FIXTURE_ROW_RE.match("              Name           FixId  ChaId") is None
    unpatched = "Fixture     2 EMPTY          2      -      5 Generic LED       (-)   No"
    assert _FIXTURE_ROW_RE.match(unpatched) is None


@pytest.mark.asyncio
async def test_summarize_patch_counts_dash_chaid_fixtures():
    responses = {
        "ListVar": "$SHOWFILE = jael 2026 - saucisse\n",
        "list fixture": f"header\n{LIVE_ROW_DASH}\n{LIVE_ROW_SPOT}\n",
        "list fixturetype": "",
        "list group": "",
        "list sequence": "",
        "list macro": "",
    }

    async def _send(command, **kwargs):
        return responses[command]

    client = AsyncMock()
    client.send_command_with_response = AsyncMock(side_effect=_send)

    summary = await summarize_patch(client)

    assert summary["showfile"] == "jael 2026 - saucisse"
    assert summary["fixture_count"] == 2
    assert summary["fixtures"] == [
        {
            "id": 1,
            "name": "STROBE",
            "type": "10 Mega Strobe 5000 2 channel",
            "patch": "2.500",
        },
        {
            "id": 101,
            "name": "SPOT 1",
            "type": "4 Phantom 50 LED Spot 8 channel",
            "patch": "1.300",
        },
    ]
