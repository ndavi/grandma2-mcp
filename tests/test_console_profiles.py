"""Tests for the live EditSetup fixture-profile reader (src/console_profiles.py)
and the resolve_fixture_functions MCP tool.

Row samples are recreated from the 2026-12-11 EditSetup probe (grandMA2
3.9.63.11, read-only) with realistic tabular spacing — no live console calls
here, clients are mocked.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from src.console_profiles import (
    build_fixture_profile,
    clear_profile_cache,
    parse_channel_function_rows,
    parse_channel_set_rows,
    parse_main_module_rows,
    read_fixture_profile,
)

# --------------------------------------------------------------------------
# Canned console output (probe 2026-12-11, trimmed + realistic spacing)
# --------------------------------------------------------------------------

# Main Module list under EditSetup/FixtureTypes/7/1/1 (PHANTOM-type profile):
# ChannelType rows with the trailing child count.
MAIN_RAW = (
    "Executing : \x1b[32mList\x1b[37m\n\r"
    "\x1b[32m               \x1b[31mNo.  \x1b[32m\x1b[33mAttrib"
    "                                     \x1b[32mBreak  Coarse  Fine\x1b[37m\n\r"
    "ChannelType  4  SHUTTER (Shutter)              1      4      None  None   0.00       3.13"
    "            Off   Off     On             Off         Default"
    "                              0 0 0    0               Off       (3)\n\r"
    "ChannelType  6  GOBO1 (G1)                     1      6      None  None   0.00       0.00"
    "              On   Off     Off            Off         Default           Mode!"
    "              0 0 0    0               Off       (2)\n\r"
    "ChannelType  8  EFFECTWHEEL (E)                1      8      None  None   100.00"
    "                    Off   Off     Off            Off         Default"
    "                              0 0 0    0               Off       (2)\n\r"
    "\rEditSetup/FixtureTypes 7/Phantom 23/Modules 1/Main Module 1 >\x1b[K"
)

# ChannelFunction rows under ChannelType 4 (SHUTTER).
SHUTTER_FN_RAW = (
    "ChannelFunction 1  SHUTTER  Shutter  0.00  3.13  0  7\n\r"
    "ChannelFunction 2  STROBE  Strobe 1..100%  3.13  84.38  8  215  1.00 hz  20.00 hz\n\r"
    "ChannelFunction 3  SHUTTER  Shutter  84.38 100.00  216  255\n\r"
)

# ChannelFunction rows under ChannelType 6 (GOBO1, 2 children).
GOBO_FN_RAW = (
    "ChannelFunction 1  GOBO1  Gobo  0.00  100.00  0  255\n\r"
    "ChannelFunction 2  GOBO1_ROTATION  Rotation  0.00  100.00  0  255  0.00 deg  360.00 deg\n\r"
)

# ChannelFunction rows under ChannelType 8 (EFFECTWHEEL, 2 children).
EFFECTWHEEL_FN_RAW = (
    "ChannelFunction 1  EFFECTWHEEL  Wheel  0.00  100.00  0  255\n\r"
    "ChannelFunction 2  EFFECTWHEEL_ROTATION  Rotation  0.00  100.00  0  255\n\r"
)

# ChannelSet rows (recreated probe lines; closed/open slots mirror the
# MA2-XML shape of the same functions).
CLOSED_SET_RAW = "ChannelSet 1  closed  0.00  3.13  0  7  on\n\r"
STROBE_SET_RAW = (
    "ChannelSet 1  min Strobe  3.13  3.52  8  8  on\n\r"
    "ChannelSet 2  max Strobe  83.98  84.38  215  215  on\n\r"
)
OPEN_SET_RAW = "ChannelSet 1  open  84.38  100.00  216  255  on\n\r"
GOBO_SET_RAW = "ChannelSet 9  gobo 1.7*  24.90  28.04  64  71  SlotNo 8  off\n\r"

# Fake-console listings keyed by cd-path below the root.
LISTINGS = {
    "EditSetup/FixtureTypes/7/1/1": MAIN_RAW,
    "EditSetup/FixtureTypes/7/1/1/4": SHUTTER_FN_RAW,
    "EditSetup/FixtureTypes/7/1/1/4/1": CLOSED_SET_RAW,
    "EditSetup/FixtureTypes/7/1/1/4/2": STROBE_SET_RAW,
    "EditSetup/FixtureTypes/7/1/1/4/3": OPEN_SET_RAW,
    "EditSetup/FixtureTypes/7/1/1/6": GOBO_FN_RAW,
    "EditSetup/FixtureTypes/7/1/1/6/1": GOBO_SET_RAW,
    "EditSetup/FixtureTypes/7/1/1/8": EFFECTWHEEL_FN_RAW,
}

NO_OBJECTS = "NO OBJECTS FOUND\n"


class _FakeConsole:
    """Stand-in for the telnet client: tracks the cd path, replays canned lists."""

    def __init__(self, listings: dict[str, str] | None = None):
        self.listings = listings if listings is not None else dict(LISTINGS)
        self.commands: list[str] = []
        self.path: list[str] = []

    async def send_command_with_response(self, command: str) -> str:
        self.commands.append(command)
        if command == "cd /":
            self.path = []
            return ""
        if command == "cd ..":
            if self.path:
                self.path.pop()
            return ""
        if command.startswith("cd "):
            self.path.append(command[3:].strip())
            return ""
        if command == "list":
            return self.listings.get("/".join(self.path), NO_OBJECTS)
        return ""


@pytest.fixture(autouse=True)
def _clean_profile_cache():
    clear_profile_cache()
    yield
    clear_profile_cache()


# --------------------------------------------------------------------------
# Parsers
# --------------------------------------------------------------------------

class TestParseMainModuleRows:
    def test_probe_rows_with_child_counts(self):
        rows = parse_main_module_rows(MAIN_RAW)
        assert rows == [
            {"number": 4, "attribute": "SHUTTER", "short_name": "Shutter", "child_count": 3},
            {"number": 6, "attribute": "GOBO1", "short_name": "G1", "child_count": 2},
            {"number": 8, "attribute": "EFFECTWHEEL", "short_name": "E", "child_count": 2},
        ]

    def test_two_number_layout_3_9_60(self):
        # The 3.9.60.50 capture repeats the number (channel no + index).
        raw = (
            "ChannelType  1 1    DIM (Dim)                                  1      1"
            "       None  None   0.00     100.00            Off   Off     On"
            "             Off         Default                              0 0 0    0"
            "               Off       (1)\n\r"
        )
        rows = parse_main_module_rows(raw)
        assert rows == [
            {"number": 1, "attribute": "DIM", "short_name": "Dim", "child_count": 1},
        ]

    def test_noise_lines_are_skipped(self):
        raw = (
            "Executing : \x1b[32mList\x1b[37m\n\r"
            "some other line\n\r"
            "ChannelType  4  SHUTTER (Shutter)              1      4      None"
            "  None   0.00       3.13            Off       (3)\n\r"
        )
        rows = parse_main_module_rows(raw)
        assert len(rows) == 1
        assert rows[0]["attribute"] == "SHUTTER"

    def test_row_without_child_count_is_skipped(self):
        raw = "ChannelType  5  ZOOM (Zoom)  1  5  None  None\n\r"
        assert parse_main_module_rows(raw) == []


class TestParseChannelFunctionRows:
    def test_probe_rows(self):
        rows = parse_channel_function_rows(SHUTTER_FN_RAW)
        assert rows == [
            {"number": 1, "subattribute": "SHUTTER", "name": "Shutter",
             "from_pct": 0.0, "to_pct": 3.13, "from_dmx": 0, "to_dmx": 7},
            {"number": 2, "subattribute": "STROBE", "name": "Strobe 1..100%",
             "from_pct": 3.13, "to_pct": 84.38, "from_dmx": 8, "to_dmx": 215},
            {"number": 3, "subattribute": "SHUTTER", "name": "Shutter",
             "from_pct": 84.38, "to_pct": 100.0, "from_dmx": 216, "to_dmx": 255},
        ]

    def test_trailing_physical_info_ignored(self):
        rows = parse_channel_function_rows(GOBO_FN_RAW)
        assert rows[1]["name"] == "Rotation"
        assert rows[1]["to_dmx"] == 255

    def test_non_matching_lines_skipped(self):
        assert parse_channel_function_rows("NO OBJECTS FOUND\n") == []
        assert parse_channel_function_rows(MAIN_RAW) == []


class TestParseChannelSetRows:
    def test_probe_rows(self):
        rows = parse_channel_set_rows(STROBE_SET_RAW)
        assert rows == [
            {"number": 1, "name": "min Strobe", "from_pct": 3.13, "to_pct": 3.52,
             "from_dmx": 8, "to_dmx": 8},
            {"number": 2, "name": "max Strobe", "from_pct": 83.98, "to_pct": 84.38,
             "from_dmx": 215, "to_dmx": 215},
        ]

    def test_name_with_digits_and_star_survives(self):
        rows = parse_channel_set_rows(GOBO_SET_RAW)
        assert rows == [
            {"number": 9, "name": "gobo 1.7*", "from_pct": 24.9, "to_pct": 28.04,
             "from_dmx": 64, "to_dmx": 71},
        ]

    def test_no_objects_is_empty(self):
        assert parse_channel_set_rows(NO_OBJECTS) == []


# --------------------------------------------------------------------------
# Model construction
# --------------------------------------------------------------------------

def _tree():
    main = parse_main_module_rows(MAIN_RAW)
    functions = {
        4: parse_channel_function_rows(SHUTTER_FN_RAW),
        6: parse_channel_function_rows(GOBO_FN_RAW),
        8: parse_channel_function_rows(EFFECTWHEEL_FN_RAW),
    }
    sets = {
        (4, 1): parse_channel_set_rows(CLOSED_SET_RAW),
        (4, 2): parse_channel_set_rows(STROBE_SET_RAW),
        (4, 3): parse_channel_set_rows(OPEN_SET_RAW),
        (6, 1): parse_channel_set_rows(GOBO_SET_RAW),
    }
    return build_fixture_profile(7, "Phantom 23", main, functions, sets)


class TestBuildFixtureProfile:
    def test_functions_and_features(self):
        profile = _tree()
        assert profile.name == "Phantom 23"
        assert {attr: len(funcs) for attr, funcs in profile.functions.items()} == {
            "SHUTTER": 3, "GOBO1": 2, "EFFECTWHEEL": 2,
        }
        # No feature column on Main Module rows: SHUTTER scoping is
        # synthesised from the attribute name.
        assert profile.features == {"SHUTTER": "SHUTTER"}

    def test_named_slots_resolve_through_synthesised_shutter_scope(self):
        profile = _tree()
        assert profile.resolve("closed") == ("SHUTTER", 1.373)   # dmx 0-7 midpoint
        assert profile.resolve("open") == ("SHUTTER", 92.353)    # dmx 216-255 midpoint

    def test_strobe_band_positions(self):
        profile = _tree()
        assert profile.resolve("strobe", position=0.0) == ("SHUTTER", 3.13)
        assert profile.resolve("strobe", position=0.5) == ("SHUTTER", 43.755)
        assert profile.resolve("strobe", position=1.0) == ("SHUTTER", 84.38)

    def test_gobo_slot_resolves_across_attributes(self):
        profile = _tree()
        assert profile.resolve("gobo") == ("GOBO1", 26.471)  # "gobo 1.7*" dmx 64-71

    def test_unsupported_query_returns_none(self):
        profile = _tree()
        assert profile.resolve("frost") is None
        assert profile.resolve("random") is None

    def test_xml_special_characters_round_trip(self):
        profile = build_fixture_profile(
            1, 'Acme "X" & Co', [], {1: []}, {}
        )
        assert profile.name == 'Acme "X" & Co'


# --------------------------------------------------------------------------
# Live reader (mocked client)
# --------------------------------------------------------------------------

EXPECTED_COMMANDS = [
    "cd /", "cd EditSetup", "cd FixtureTypes", "cd 7", "cd 1", "cd 1", "list",
    "cd 4", "list",
    "cd 1", "list", "cd ..",
    "cd 2", "list", "cd ..",
    "cd 3", "list", "cd ..",
    "cd ..",
    "cd 6", "list",
    "cd 1", "list", "cd ..",
    "cd 2", "list", "cd ..",
    "cd ..",
    "cd 8", "list",
    "cd 1", "list", "cd ..",
    "cd 2", "list", "cd ..",
    "cd ..",
    "cd /",
]


class TestReadFixtureProfile:
    @pytest.mark.asyncio
    async def test_navigation_and_model(self):
        fake = _FakeConsole()
        profile = await read_fixture_profile(fake, 7)
        assert fake.commands == EXPECTED_COMMANDS
        assert set(profile.functions) == {"SHUTTER", "GOBO1", "EFFECTWHEEL"}
        assert profile.resolve("strobe", position=0.5) == ("SHUTTER", 43.755)

    @pytest.mark.asyncio
    async def test_cache_serves_second_read_without_console_traffic(self):
        fake = _FakeConsole()
        first = await read_fixture_profile(fake, 7)
        sent = len(fake.commands)
        second = await read_fixture_profile(fake, 7)
        assert second is first
        assert len(fake.commands) == sent

    @pytest.mark.asyncio
    async def test_console_rejection_raises(self):
        listings = dict(LISTINGS)
        listings["EditSetup/FixtureTypes/7/1/1"] = "Error #1: UNKNOWN COMMAND\n"
        fake = _FakeConsole(listings)
        with pytest.raises(ValueError, match="console rejected the list"):
            await read_fixture_profile(fake, 7)
        assert fake.commands[-1] == "cd /"  # context restored on failure (B1)

    @pytest.mark.asyncio
    async def test_unknown_type_raises(self):
        fake = _FakeConsole()  # everything defaults to NO OBJECTS FOUND
        with pytest.raises(ValueError, match="no ChannelType rows"):
            await read_fixture_profile(fake, 999)
        assert fake.commands[-1] == "cd /"  # context restored on failure (B1)

    @pytest.mark.asyncio
    async def test_transport_failure_restores_context(self):
        # Network drop mid-navigation (road scenario): the original exception
        # propagates and the cd / restoration is still attempted (B1).
        class _DeadConsole(_FakeConsole):
            async def send_command_with_response(self, command: str) -> str:
                if command == "list":
                    raise ConnectionError("connection lost")
                return await super().send_command_with_response(command)

        fake = _DeadConsole()
        with pytest.raises(ConnectionError):
            await read_fixture_profile(fake, 7)
        assert fake.commands[-1] == "cd /"

    @pytest.mark.asyncio
    async def test_clear_profile_cache_forces_reread(self):
        fake = _FakeConsole()
        await read_fixture_profile(fake, 7)
        clear_profile_cache()
        await read_fixture_profile(fake, 7)
        assert len(fake.commands) == 2 * len(EXPECTED_COMMANDS)


# --------------------------------------------------------------------------
# resolve_fixture_functions tool (mocked client)
# --------------------------------------------------------------------------

def _resolve(**kwargs):
    from src.server import resolve_fixture_functions
    return resolve_fixture_functions(**kwargs)


class TestResolveFixtureFunctionsTool:
    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_resolutions_and_unsupported(self, mock_get_client):
        fake = _FakeConsole()
        mock_get_client.return_value = fake

        data = json.loads(await _resolve(
            fixture_type_ids=7,
            queries=["closed", "open", "strobe", "gobo", "frost"],
        ))
        assert data["risk_tier"] == "SAFE_READ"
        assert data["ok"] is True  # added by _handle_errors/annotate, not the tool
        assert data["position"] == 0.5
        assert data["queries"] == ["closed", "open", "strobe", "gobo", "frost"]
        entry = data["types"]["7"]
        assert entry["status"] == "ok"
        # Decision B: every resolution carries permanent transparency —
        # "set" for named-set matches, "function" whenever known (band
        # included); "alternatives" only on ambiguous matches.
        assert entry["resolutions"] == {
            "closed": {"attribute": "SHUTTER", "at_percent": 1.373,
                       "set": "closed", "function": 1},
            "open": {"attribute": "SHUTTER", "at_percent": 92.353,
                     "set": "open", "function": 3},
            "strobe": {"attribute": "SHUTTER", "at_percent": 43.755,
                       "function": 2},
            "gobo": {"attribute": "GOBO1", "at_percent": 26.471,
                     "set": "gobo 1.7*", "function": 1},
        }
        assert entry["unsupported"] == ["frost"]

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_position_moves_the_strobe_band(self, mock_get_client):
        mock_get_client.return_value = _FakeConsole()
        data = json.loads(await _resolve(
            fixture_type_ids=7, queries=["strobe"], position=1.0,
        ))
        # Band resolution: no "set", but the matched STROBE function.
        assert data["types"]["7"]["resolutions"]["strobe"] == {
            "attribute": "SHUTTER", "at_percent": 84.38, "function": 2,
        }

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_one_failing_type_does_not_sink_the_call(self, mock_get_client):
        mock_get_client.return_value = _FakeConsole()
        data = json.loads(await _resolve(
            fixture_type_ids=[7, 999], queries=["strobe"],
        ))
        assert data["types"]["7"]["status"] == "ok"
        failed = data["types"]["999"]
        assert failed["status"] == "error"
        assert "no ChannelType rows" in failed["error"]

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_cached_type_skips_console_traffic(self, mock_get_client):
        fake = _FakeConsole()
        mock_get_client.return_value = fake
        await _resolve(fixture_type_ids=7, queries=["strobe"])
        sent = len(fake.commands)
        data = json.loads(await _resolve(fixture_type_ids=7, queries=["open"]))
        assert len(fake.commands) == sent  # cache hit — no new commands
        assert data["types"]["7"]["resolutions"]["open"]["at_percent"] == 92.353

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_invalid_type_ids_rejected_without_console_traffic(self, mock_get_client):
        mock_get_client.side_effect = AssertionError("console traffic attempted")
        for bad in ("7", True, [], [0], [-3], [1, "x"], 3.5):
            data = json.loads(await _resolve(fixture_type_ids=bad, queries=["strobe"]))
            assert data["ok"] is False, bad
            assert "fixture_type_ids" in data.get("error", ""), bad

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_invalid_queries_rejected(self, mock_get_client):
        mock_get_client.side_effect = AssertionError("console traffic attempted")
        for bad in ([], ["  "], ["strobe", 5], "strobe"):
            data = json.loads(await _resolve(fixture_type_ids=7, queries=bad))
            assert data["ok"] is False, bad
            assert "queries" in data.get("error", ""), bad

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_position_out_of_range_rejected(self, mock_get_client):
        mock_get_client.side_effect = AssertionError("console traffic attempted")
        for bad in (1.5, -0.2, "abc"):
            data = json.loads(await _resolve(
                fixture_type_ids=7, queries=["strobe"], position=bad,
            ))
            assert data["ok"] is False, bad
            assert "position" in data.get("error", ""), bad

    def test_registered_outside_core_and_standard_profiles(self):
        import src.server as server
        from src.commands.constants import MA2Right
        from src.rights import _OPERATION_MIN_RIGHT
        from src.tool_profiles import CORE_TOOLS, STANDARD_TOOLS, tier_of

        assert "resolve_fixture_functions" in server._ALL_TOOLS
        assert _OPERATION_MIN_RIGHT["resolve_fixture_functions"] == MA2Right.NONE
        assert "resolve_fixture_functions" not in CORE_TOOLS
        assert "resolve_fixture_functions" not in STANDARD_TOOLS
        assert tier_of("resolve_fixture_functions") == "full"


# --------------------------------------------------------------------------
# Live probe 2026-12-11 (grandMA2 3.9.63.11) — exact raw rows: TRUTH fixtures,
# priority over any recreated one. Fixture type 3 "4 Phantom 50 LED Spot
# 8 channel", read-only cd/list navigation.
# Fidelity facts: line joins are "\n\r" (LF then CR); the final prompt has no
# trailing newline; replies carry no ANSI codes (stripping kept for
# robustness); columns are space-aligned, NOT tab-separated; every row
# repeats its leading number (number + index, both identical — the FIRST
# number is the cd target, live-verified).
# --------------------------------------------------------------------------

MAIN_HEADER_REAL = "               No.  Attrib                           Break  Coarse  Fine  Ultra  Default  Highlight  Stage  Snap  Invert  ReacttoMaster  MIBdisable  MIBFade  Profile  Mode                   ReacttoDim  Color  MinimumDMXtime  Trigger  "

MAIN_REAL_ROW = "ChannelType  4 4    SHUTTER (Shutter)                1      4       None  None   2.50     2.54              Off   Off     Off            Off         Default                                              0 0 0  0               Off       (3)"

MAIN_RAW_REAL = (
    "Executing : List\n\r"
    + MAIN_HEADER_REAL + "\n\r"
    + MAIN_REAL_ROW + "\n\r"
    + "\rEditSetup/FixtureTypes 3/4 Phantom 50 LED Spot 8 channel/Modules 1/Main Module 1 >"
)

FUNCTION_HEADER_REAL = "                  No.  SubAttrib  Name            Wheel  From   To      FromDMX  ToDMX  FromPhys  ToPhys    AdditionalPhys  Minimum3DTime  "

# Captured raw: the STROBE function under SHUTTER 4. Note the Wheel column
# ("None") between Name and From, the phys pair "1.00 hz  20.00 hz" and the
# trailing child count "(2)".
FUNCTION_STROBE_REAL = "ChannelFunction 2 2    STROBE     Strobe 1..100%  None   3.13   84.38   8        215    1.00 hz   20.00 hz  None                            (2)"

# Fn 1 / fn 3 lines: NOT captured raw — reconstructed in live style from the
# observed prompts (".../SHUTTER 4/Shutter 1 >", ".../SHUTTER 4/Shutter 3 >")
# and the captured set rows below (ranges and DMX bounds); Wheel "None" and
# the child counts follow the captured STROBE row's shape.
FUNCTION_SHUTTER_1_REAL = "ChannelFunction 1 1    SHUTTER     Shutter  None   0.00   3.13   0        7                            (2)"
FUNCTION_SHUTTER_3_REAL = "ChannelFunction 3 3    SHUTTER     Shutter  None   84.38   100.00   216        255                            (1)"

SHUTTER_FNS_REAL = (
    "Executing : List\n\r"
    + FUNCTION_HEADER_REAL + "\n\r"
    + FUNCTION_SHUTTER_1_REAL + "\n\r"
    + FUNCTION_STROBE_REAL + "\n\r"
    + FUNCTION_SHUTTER_3_REAL + "\n\r"
    + "\rEditSetup/FixtureTypes 3/4 Phantom 50 LED Spot 8 channel/Modules 1/Main Module 1/SHUTTER 4 >"
)

SET_HEADER_REAL = "             No.  Name    From  To    FromDMX  ToDMX  SlotNo  FromPhys  ToPhys  AutoCreate  "

# Captured raw under SHUTTER 4: fn 1 "Shutter" (closed/open, 0.00–3.13 %) and
# fn 3 "Shutter" (open (2), 84.38–100 %). SlotNo "None", the "x *" phys
# columns and the AutoCreate on/off trail the DMX bounds — ignored by the
# parser, which anchors on the first float/float/int/int sequence.
FN1_SETS_REAL = (
    "Executing : List\n\r"
    + SET_HEADER_REAL + "\n\r"
    + "ChannelSet 1 1    closed  0.00  1.46  0        3      None    0.00 *    0.00 *  on\n\r"
    + "ChannelSet 2 2    open    1.46  3.13  4        7      None    1.00 *    1.00 *  on\n\r"
    + "\rEditSetup/FixtureTypes 3/4 Phantom 50 LED Spot 8 channel/Modules 1/Main Module 1/SHUTTER 4/Shutter 1 >"
)
FN3_SETS_REAL = (
    "Executing : List\n\r"
    + SET_HEADER_REAL + "\n\r"
    + "ChannelSet 1 1    open (2)  84.38  100.00  216      255    None                      off\n\r"
    + "\rEditSetup/FixtureTypes 3/4 Phantom 50 LED Spot 8 channel/Modules 1/Main Module 1/SHUTTER 4/Shutter 3 >"
)

REAL_LISTINGS = {
    "EditSetup/FixtureTypes/3/1/1": MAIN_RAW_REAL,
    "EditSetup/FixtureTypes/3/1/1/4": SHUTTER_FNS_REAL,
    "EditSetup/FixtureTypes/3/1/1/4/1": FN1_SETS_REAL,
    # fn 2 (STROBE) carries child count (2) but its set rows were not
    # captured — the reader tolerates the empty listing, strobe resolves via
    # the function band.
    "EditSetup/FixtureTypes/3/1/1/4/2": NO_OBJECTS,
    "EditSetup/FixtureTypes/3/1/1/4/3": FN3_SETS_REAL,
}

# Exact "cd 999" rejection under FixtureTypes (live 3.9.63.11, escaped form
# faithful to the bits): the console stays where it was.
CD_999_REJECTION = (
    "Executing : ChangeDest 999\n\r"
    "Error : ChangeDest 999\n\r"
    "Error #72: COMMAND NOT EXECUTED\n\r"
    "\rEditSetup/FixtureTypes 3 >"
)


class TestRealProbeRows:
    """Parsers against the exact live rows — both number layouts, every
    column landing in the right field."""

    def test_main_module_real_row(self):
        assert parse_main_module_rows(MAIN_RAW_REAL) == [
            {"number": 4, "attribute": "SHUTTER", "short_name": "Shutter", "child_count": 3},
        ]

    def test_header_prompt_noise_skipped(self):
        # "Executing : List", the column header and the final prompt (no
        # trailing newline) produce no rows.
        assert len(parse_main_module_rows(MAIN_RAW_REAL)) == 1

    def test_function_real_row_identifies_numeric_tail(self):
        rows = parse_channel_function_rows(SHUTTER_FNS_REAL)
        strobe = next(r for r in rows if r["number"] == 2)
        assert strobe == {
            "number": 2, "subattribute": "STROBE", "name": "Strobe 1..100%",
            "from_pct": 3.13, "to_pct": 84.38, "from_dmx": 8, "to_dmx": 215,
        }
        # The Wheel column ("None") is skipped, not absorbed into the name;
        # phys "1.00 hz  20.00 hz" and the child count "(2)" are ignored.

    def test_function_rows_double_number_mapping(self):
        rows = parse_channel_function_rows(SHUTTER_FNS_REAL)
        assert [r["number"] for r in rows] == [1, 2, 3]
        # subattribute is the attribute, NOT the repeated index; name is the
        # Name column only.
        assert rows[0]["subattribute"] == "SHUTTER"
        assert rows[0]["name"] == "Shutter"
        assert (rows[0]["from_pct"], rows[0]["to_pct"]) == (0.0, 3.13)
        assert (rows[0]["from_dmx"], rows[0]["to_dmx"]) == (0, 7)
        assert rows[2]["subattribute"] == "SHUTTER"
        assert rows[2]["name"] == "Shutter"
        assert (rows[2]["from_pct"], rows[2]["to_pct"]) == (84.38, 100.0)
        assert (rows[2]["from_dmx"], rows[2]["to_dmx"]) == (216, 255)

    def test_set_real_rows_double_number_mapping(self):
        assert parse_channel_set_rows(FN1_SETS_REAL) == [
            {"number": 1, "name": "closed", "from_pct": 0.0, "to_pct": 1.46,
             "from_dmx": 0, "to_dmx": 3},
            {"number": 2, "name": "open", "from_pct": 1.46, "to_pct": 3.13,
             "from_dmx": 4, "to_dmx": 7},
        ]

    def test_set_real_row_with_parenthesised_name(self):
        assert parse_channel_set_rows(FN3_SETS_REAL) == [
            {"number": 1, "name": "open (2)", "from_pct": 84.38, "to_pct": 100.0,
             "from_dmx": 216, "to_dmx": 255},
        ]


def _real_tree():
    return build_fixture_profile(
        3, "4 Phantom 50 LED Spot 8 channel",
        parse_main_module_rows(MAIN_RAW_REAL),
        {4: parse_channel_function_rows(SHUTTER_FNS_REAL)},
        {
            (4, 1): parse_channel_set_rows(FN1_SETS_REAL),
            (4, 3): parse_channel_set_rows(FN3_SETS_REAL),
        },
    )


class TestRealProbeResolutions:
    """Resolution on the real rows — live-verified values."""

    def test_live_verified_values(self):
        profile = _real_tree()
        assert profile.resolve("closed") == ("SHUTTER", 0.588)     # dmx 0-3 midpoint
        # Decision B (Nico, 2026-12-11): "open" matches two sets by name —
        # fn 1's "open" (dmx 4-7) and fn 3's "open (2)" (dmx 216-255). The
        # positional tie-break takes the highest range: 92.353, NOT the
        # upstream first match 2.157 (which moves to "alternatives").
        assert profile.resolve("open") == ("SHUTTER", 92.353)      # dmx 216-255 (fn 3)
        assert profile.resolve("strobe", position=0.5) == ("SHUTTER", 43.755)
        assert profile.resolve("open (2)") == ("SHUTTER", 92.353)  # dmx 216-255 (fn 3)


class TestReadRealProbeProfile:
    @pytest.mark.asyncio
    async def test_navigation_and_live_verified_resolutions(self):
        fake = _FakeConsole(dict(REAL_LISTINGS))
        profile = await read_fixture_profile(fake, 3)
        assert profile.resolve("closed") == ("SHUTTER", 0.588)
        assert profile.resolve("open") == ("SHUTTER", 92.353)  # decision B tie-break
        assert profile.resolve("strobe", position=0.5) == ("SHUTTER", 43.755)


class _RejectingCdConsole(_FakeConsole):
    """Answers one cd with the exact live rejection; everything else normal."""

    def __init__(self, reject_command: str, listings: dict[str, str] | None = None):
        super().__init__(listings)
        self.reject_command = reject_command

    async def send_command_with_response(self, command: str) -> str:
        if command == self.reject_command:
            self.commands.append(command)
            return CD_999_REJECTION
        return await super().send_command_with_response(command)


class TestRejectedCdStopsTheRead:
    """O1 (live 3.9.63.11): a rejected cd leaves the console where it was —
    the read must stop at once instead of parsing the wrong tree."""

    @pytest.mark.asyncio
    async def test_exact_live_rejection_raises_with_command_and_error(self):
        fake = _RejectingCdConsole("cd 999")
        with pytest.raises(ValueError, match="cd 999") as excinfo:
            await read_fixture_profile(fake, 999)
        message = str(excinfo.value)
        assert "Error #72" in message
        assert "COMMAND NOT EXECUTED" in message
        # Stopped AT the rejected cd: nothing listed in the wrong tree, and
        # the context was still restored (B1).
        assert fake.commands == [
            "cd /", "cd EditSetup", "cd FixtureTypes", "cd 999", "cd /",
        ]

    @pytest.mark.asyncio
    async def test_rejected_cd_does_not_poison_the_cache(self):
        fake = _RejectingCdConsole("cd 999")
        with pytest.raises(ValueError):
            await read_fixture_profile(fake, 999)
        # A valid type reads fine afterwards, with correct values.
        profile = await read_fixture_profile(fake, 7)
        assert profile.resolve("closed") == ("SHUTTER", 1.373)
        assert profile.resolve("strobe", position=0.5) == ("SHUTTER", 43.755)

    @pytest.mark.asyncio
    async def test_normal_cd_replies_are_not_flagged(self):
        # Echo + prompt replies on every cd (live shape) must not trip the
        # check: empty replies, prompts "... 3 >", "Executing :" are normal.
        class _ChattyConsole(_FakeConsole):
            async def send_command_with_response(self, command: str) -> str:
                reply = await super().send_command_with_response(command)
                if command.startswith("cd "):
                    return (
                        f"Executing : ChangeDest {command[3:]}\n\r"
                        "\rEditSetup/FixtureTypes 3/4 Phantom 50 LED Spot 8 channel"
                        "/Modules 1/Main Module 1 >"
                    )
                return reply

        fake = _ChattyConsole()
        profile = await read_fixture_profile(fake, 7)
        assert profile.resolve("strobe", position=0.5) == ("SHUTTER", 43.755)


# --------------------------------------------------------------------------
# Decision B (Nico, 2026-12-11) — positional open/closed tie-break on
# named-set matching + selection transparency. Expected live effect
# (orchestrateur 2026-12-11): type-4-shape data → open 92.353 (set "open
# (2)", fn 3) + alternatives [open fn1 @ 2.157], closed 0.588 unchanged;
# type-5-shape data → open 3.137 (unique candidate), closed 0.98.
# --------------------------------------------------------------------------

# Synthetic "type 5"-shape fixture — NOT a captured probe. The orchestrator's
# expected values for the live type 5 (open 3.137, closed 0.98 — each a unique
# named candidate) fix the DMX bounds used here: closed dmx 0-5 → midpoint
# 0.98, open dmx 6-10 → midpoint 3.137. Built from row dicts through
# build_fixture_profile so the whole reader path (rows → XML → resolver) runs.
TYPE5_MAIN_ROWS = [
    {"number": 4, "attribute": "SHUTTER", "short_name": "Shutter", "child_count": 1},
]
TYPE5_FNS = [
    {"number": 1, "subattribute": "SHUTTER", "name": "Shutter",
     "from_pct": 0.0, "to_pct": 100.0, "from_dmx": 0, "to_dmx": 255},
]
TYPE5_SETS = {
    (4, 1): [
        {"number": 1, "name": "closed", "from_pct": 0.0, "to_pct": 1.96,
         "from_dmx": 0, "to_dmx": 5},
        {"number": 2, "name": "open", "from_pct": 2.35, "to_pct": 3.92,
         "from_dmx": 6, "to_dmx": 10},
    ],
}

# Synthetic multi-candidate fixture for the "other queries → first match"
# rule: two sets match "gobo" by name; no tie-break applies.
GOBO_MAIN_ROWS = [
    {"number": 6, "attribute": "GOBO1", "short_name": "G1", "child_count": 1},
]
GOBO_FNS = [
    {"number": 1, "subattribute": "GOBO1", "name": "Gobo",
     "from_pct": 0.0, "to_pct": 100.0, "from_dmx": 0, "to_dmx": 255},
]
GOBO_SETS = {
    (6, 1): [
        {"number": 1, "name": "gobo low", "from_pct": 0.0, "to_pct": 1.18,
         "from_dmx": 0, "to_dmx": 3},
        {"number": 2, "name": "gobo high", "from_pct": 82.35, "to_pct": 84.31,
         "from_dmx": 210, "to_dmx": 215},
    ],
}

# Synthetic pathological fixture: set names containing the whole both-words
# query, so the documented "closed wins" precedence is observable.
BOTH_MAIN_ROWS = [
    {"number": 4, "attribute": "SHUTTER", "short_name": "Shutter", "child_count": 1},
]
BOTH_FNS = [
    {"number": 1, "subattribute": "SHUTTER", "name": "Shutter",
     "from_pct": 0.0, "to_pct": 100.0, "from_dmx": 0, "to_dmx": 255},
]
BOTH_SETS = {
    (4, 1): [
        {"number": 1, "name": "open closed low", "from_pct": 0.0, "to_pct": 1.18,
         "from_dmx": 0, "to_dmx": 3},
        {"number": 2, "name": "open closed high", "from_pct": 78.43, "to_pct": 80.39,
         "from_dmx": 200, "to_dmx": 205},
    ],
}


def _type5_tree():
    return build_fixture_profile(
        5, "Synthetic Type5 (decision B expected values)",
        TYPE5_MAIN_ROWS, {4: TYPE5_FNS}, TYPE5_SETS,
    )


class TestDecisionBTieBreak:
    """Positional tie-break (named sets only) + selection transparency."""

    def test_open_takes_the_highest_range_on_real_type4_rows(self):
        details = _real_tree().resolve_details("open")
        assert details is not None
        assert (details.attribute, details.at_percent) == ("SHUTTER", 92.353)
        assert details.set_name == "open (2)"      # fn 3, dmx 216-255
        assert details.function_number == 3        # console cd target
        assert details.function_name == "Shutter"
        assert details.ambiguous is True
        assert details.alternatives == [
            {"set": "open", "function": 1, "at_percent": 2.157},  # fn 1, dmx 4-7
        ]

    def test_closed_unchanged_unique_no_alternatives(self):
        details = _real_tree().resolve_details("closed")
        assert (details.attribute, details.at_percent) == ("SHUTTER", 0.588)
        assert details.set_name == "closed"
        assert details.function_number == 1
        assert details.ambiguous is False
        assert details.alternatives == []

    def test_query_naming_both_words_resolves_as_closed(self):
        # Pathological case (documented precedence): a query containing both
        # "open" and "closed" resolves with the "closed" rule — lowest range.
        profile = build_fixture_profile(
            4, "Pathological", BOTH_MAIN_ROWS, {4: BOTH_FNS}, BOTH_SETS,
        )
        details = profile.resolve_details("open closed")
        assert (details.attribute, details.at_percent) == ("SHUTTER", 0.588)
        assert details.set_name == "open closed low"
        assert details.ambiguous is True
        assert details.alternatives == [
            {"set": "open closed high", "function": 1, "at_percent": 79.412},
        ]

    def test_other_queries_keep_first_match(self):
        # "gobo" matches two sets by name; no tie-break applies — first match
        # in profile order wins (upstream behaviour), the rest are alternatives.
        profile = build_fixture_profile(
            6, "Multi-gobo", GOBO_MAIN_ROWS, {6: GOBO_FNS}, GOBO_SETS,
        )
        details = profile.resolve_details("gobo")
        assert (details.attribute, details.at_percent) == ("GOBO1", 0.588)
        assert details.set_name == "gobo low"
        assert details.ambiguous is True
        assert details.alternatives == [
            {"set": "gobo high", "function": 1, "at_percent": 83.333},
        ]

    def test_band_query_has_no_set_and_no_alternatives(self):
        # Band queries (strobe) keep first-match behaviour; no set, no alternatives.
        details = _real_tree().resolve_details("strobe", position=0.5)
        assert (details.attribute, details.at_percent) == ("SHUTTER", 43.755)
        assert details.set_name is None
        assert details.ambiguous is False
        assert details.alternatives == []
        assert details.function_number == 2  # the STROBE function

    def test_function_falls_back_to_name_without_index(self):
        # XML profiles without index attributes identify the parent function
        # by name (function_number is None, alternatives carry the name too).
        from src.profile_resolver import parse_fixture_profile

        xml = """<?xml version="1.0"?>
<MA xmlns="http://schemas.malighting.de/grandma2/xml/MA">
  <FixtureType index="9" name="NoIndex" mode="1">
    <Modules index="0"><Module index="0">
      <ChannelType index="0" attribute="SHUTTER" feature="SHUTTER">
        <ChannelFunction from="1.57" to="3.13" subattribute="SHUTTER" attribute="SHUTTER">
          <ChannelSet name="open" from_dmx="4" to_dmx="7" />
        </ChannelFunction>
        <ChannelFunction from="84.38" to="100" subattribute="SHUTTER" attribute="SHUTTER">
          <ChannelSet name="open (2)" from_dmx="216" to_dmx="255" />
        </ChannelFunction>
      </ChannelType>
    </Module></Modules>
  </FixtureType>
</MA>"""
        details = parse_fixture_profile(xml).resolve_details("open")
        assert details is not None
        assert details.at_percent == 92.353
        assert details.function_number is None
        assert details.function_name == "SHUTTER"  # no name → subattribute
        assert details.alternatives == [
            {"set": "open", "function": "SHUTTER", "at_percent": 2.157},
        ]

    def test_resolve_still_returns_the_two_tuple(self):
        # Decision B keeps the ported API: resolve(query) → (attribute, at).
        profile = _real_tree()
        assert profile.resolve("open") == ("SHUTTER", 92.353)
        assert profile.resolve("frost") is None


class TestType5UniqueCandidates:
    """Synthetic type-5 shape (orchestrateur's expected values): open/closed
    are unique named candidates — decision B changes nothing there."""

    def test_open_and_closed_unique(self):
        profile = _type5_tree()
        assert profile.resolve("open") == ("SHUTTER", 3.137)
        assert profile.resolve("closed") == ("SHUTTER", 0.98)
        details_open = profile.resolve_details("open")
        details_closed = profile.resolve_details("closed")
        assert details_open is not None and details_closed is not None
        for details in (details_open, details_closed):
            assert details.ambiguous is False
            assert details.alternatives == []
        assert details_open.set_name == "open"
        assert details_closed.set_name == "closed"


class TestResolveFixtureFunctionsDecisionB:
    """Tool envelope under decision B: permanent set/function transparency,
    alternatives only on ambiguous matches."""

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_ambiguous_open_exposes_set_function_alternatives(self, mock_get_client):
        mock_get_client.return_value = _FakeConsole(dict(REAL_LISTINGS))
        data = json.loads(await _resolve(
            fixture_type_ids=3, queries=["open", "closed", "strobe"],
        ))
        resolutions = data["types"]["3"]["resolutions"]
        assert resolutions["open"] == {
            "attribute": "SHUTTER",
            "at_percent": 92.353,
            "set": "open (2)",
            "function": 3,
            "alternatives": [{"set": "open", "function": 1, "at_percent": 2.157}],
        }
        # Unique named match: permanent transparency too — set + function,
        # no alternatives.
        assert resolutions["closed"] == {
            "attribute": "SHUTTER", "at_percent": 0.588,
            "set": "closed", "function": 1,
        }
        # Band resolution: no "set", but the matched STROBE function.
        assert resolutions["strobe"] == {
            "attribute": "SHUTTER", "at_percent": 43.755, "function": 2,
        }

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_unique_candidates_carry_set_and_function(self, mock_get_client):
        # Type 7 (canned): every named match is unique — no alternatives, but
        # set/function are present (permanent transparency).
        mock_get_client.return_value = _FakeConsole()
        data = json.loads(await _resolve(
            fixture_type_ids=7, queries=["open", "closed", "gobo"],
        ))
        assert data["types"]["7"]["resolutions"] == {
            "open": {"attribute": "SHUTTER", "at_percent": 92.353,
                     "set": "open", "function": 3},
            "closed": {"attribute": "SHUTTER", "at_percent": 1.373,
                       "set": "closed", "function": 1},
            "gobo": {"attribute": "GOBO1", "at_percent": 26.471,
                     "set": "gobo 1.7*", "function": 1},
        }
