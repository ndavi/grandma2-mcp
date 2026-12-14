"""
Tests for src/mcp_tools/programmer_state.py — get_programmer_state.

Mocked telnet responses use the live-verified formats captured on
2026-12-14 (v3.9.63, show "thk 2027 - v2"):
  * ListVar  — "Executing : ListVar" + "Global : $NAME = VALUE" lines
  * ListOops — "N undos on stack:" + "H:MM:SSs: EVENT (N objects)" lines
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import src.server  # noqa: F401  (registers tools first; avoids the src.server import cycle)

from src.mcp_tools.programmer_state import (
    get_programmer_state,
    parse_listvar,
    parse_oops,
)

# ---------------------------------------------------------------------------
# Live-captured sample responses (trimmed, format-exact)
# ---------------------------------------------------------------------------

_LISTVAR_RAW = (
    "Executing : ListVar\r"
    "Global : $SHOWFILE = thk 2027 - v2\r"
    "Global : $USER = administrator\r"
    "Global : $USERRIGHTS = Admin\r"
    "Global : $VERSION = 3.9.63.11\r"
    "Global : $FADERPAGE = 2\r"
    "Global : $USERPROFILE = Default\r"
    "Global : $SELECTEDFIXTURESCOUNT = 2\r"
    "Global : $PRESET = POSITION\r"
    "Global : $FEATURE = POSITION\r"
    "Global : $ATTRIBUTE = PAN\r"
    "Global : $SELECTEDEXEC = 1.13.16\r"
    "Global : $SELECTEDEXECCUE = 2.4\r"
    "Global : $SPIKIE_FX_1 = 1005\r"
    "\r [Fixture]>"
)

_LISTOOPS_RAW = (
    "Executing : ListOops\r"
    "79 undos on stack:\r"
    "   0:24:57s: Storing Sequ 3500 'OUTSIDE',Cue 3 'MOOG SOLO 2' (1 objects)\r"
    "   0:24:56s: Selection Cleared (1 objects)\r"
    "   0:24:56s: Selection Changed (1 objects)\r"
    "   0:03:08s: Selection Cleared (1 objects)\r"
    "   0:02:51s: Selection Changed (1 objects)\r"
    "   0:02:50s: Changed Programmer (1 objects)\r"
    "   0:02:50s: Clear All Values (1 objects)\r"
    "\r [Fixture]>"
)


def _mock_client(*responses):
    client = MagicMock()
    client.send_command_with_response = AsyncMock(side_effect=list(responses))
    return client


# ---------------------------------------------------------------------------
# Parser unit tests
# ---------------------------------------------------------------------------

class TestParseListvar:
    def test_parses_global_lines(self):
        variables = parse_listvar(_LISTVAR_RAW)
        assert variables["$SHOWFILE"] == "thk 2027 - v2"
        assert variables["$SELECTEDFIXTURESCOUNT"] == "2"
        assert variables["$ATTRIBUTE"] == "PAN"
        assert variables["$SPIKIE_FX_1"] == "1005"

    def test_skips_echo_and_prompt_lines(self):
        variables = parse_listvar(_LISTVAR_RAW)
        assert not any(k.startswith("$Executing") for k in variables)
        assert not any("Fixture" in k for k in variables)

    def test_empty_response(self):
        assert parse_listvar("") == {}


class TestParseOops:
    def test_parses_header_and_events(self):
        stack_size, events = parse_oops(_LISTOOPS_RAW)
        assert stack_size == 79
        # Oldest → newest order preserved from the console.
        assert events[0]["event"] == "Storing Sequ 3500 'OUTSIDE',Cue 3 'MOOG SOLO 2'"
        assert events[0]["age"] == "0:24:57s"
        assert events[0]["objects"] == 1
        assert events[-1]["event"] == "Clear All Values"
        assert len(events) == 7

    def test_event_without_object_count(self):
        raw = "Executing : ListOops\r5 undos on stack:\r   0:00:10s: Some Event\r [Fixture]>"
        stack_size, events = parse_oops(raw)
        assert stack_size == 5
        assert events == [{"age": "0:00:10s", "event": "Some Event", "objects": None}]

    def test_empty_stack(self):
        raw = "Executing : ListOops\r0 undos on stack:\r\r [Fixture]>"
        stack_size, events = parse_oops(raw)
        assert stack_size == 0
        assert events == []

    def test_no_undos_available_message(self):
        # Live-captured 2026-12-14: fresh telnet session, per-session stack.
        raw = "Executing : ListOops\rNo more undos available\r\r [Fixture]>"
        stack_size, events = parse_oops(raw)
        assert stack_size == 0
        assert events == []

    def test_garbage_response_yields_nothing(self):
        stack_size, events = parse_oops("Error #1: UNKNOWN COMMAND")
        assert stack_size is None
        assert events == []


# ---------------------------------------------------------------------------
# Tool tests (mocked client)
# ---------------------------------------------------------------------------

class TestGetProgrammerState:
    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_returns_live_programmer_state(self, mock_get_client):
        mock_get_client.return_value = _mock_client(_LISTVAR_RAW, _LISTOOPS_RAW)

        data = json.loads(await get_programmer_state())

        assert data["risk_tier"] == "SAFE_READ"
        prog = data["programmer"]
        assert prog["selected_fixture_count"] == 2
        assert prog["active_preset_type"] == "POSITION"
        assert prog["active_feature"] == "POSITION"
        assert prog["active_attribute"] == "PAN"
        assert prog["selected_exec"] == "1.13.16"
        assert prog["selected_exec_cue"] == "2.4"

        ctx = data["context"]
        assert ctx["showfile"] == "thk 2027 - v2"
        assert ctx["user"] == "administrator"
        assert ctx["version"] == "3.9.63.11"

        assert data["oops_stack_size"] == 79
        assert data["limitations"]  # documented limits present

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_sends_only_read_commands(self, mock_get_client):
        mock_get_client.return_value = _mock_client(_LISTVAR_RAW, _LISTOOPS_RAW)

        await get_programmer_state()

        sent = [
            call.args[0]
            for call in mock_get_client.return_value.send_command_with_response.call_args_list
        ]
        assert sent == ["ListVar", "ListOops"]

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_events_returned_newest_first(self, mock_get_client):
        mock_get_client.return_value = _mock_client(_LISTVAR_RAW, _LISTOOPS_RAW)

        data = json.loads(await get_programmer_state())

        events = data["recent_programmer_events"]
        # Console order is oldest→newest; tool reverses it.
        assert events[0]["event"] == "Clear All Values"
        assert events[0]["age"] == "0:02:50s"
        assert events[-1]["event"] == "Storing Sequ 3500 'OUTSIDE',Cue 3 'MOOG SOLO 2'"

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_default_limits_recent_events(self, mock_get_client):
        # 20 synthetic events → only the 15 newest are kept.
        lines = ["Executing : ListOops\r", "20 undos on stack:\r"]
        for i in range(20):
            lines.append(f"   0:00:{i:02d}s: Event {i} (1 objects)\r")
        oops_raw = "".join(lines) + "\r [Fixture]>"
        # Two tool calls below → two ListVar+ListOops pairs.
        mock_get_client.return_value = _mock_client(
            _LISTVAR_RAW, oops_raw, _LISTVAR_RAW, oops_raw
        )

        data = json.loads(await get_programmer_state())

        assert len(data["recent_programmer_events"]) == 15
        assert data["recent_programmer_events"][0]["event"] == "Event 19"

        verbose = json.loads(await get_programmer_state(verbose=True))
        assert len(verbose["oops_events_all"]) == 20

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_verbose_includes_full_dump(self, mock_get_client):
        mock_get_client.return_value = _mock_client(_LISTVAR_RAW, _LISTOOPS_RAW)

        data = json.loads(await get_programmer_state(verbose=True))

        assert data["all_variables"]["$SHOWFILE"] == "thk 2027 - v2"
        assert data["all_variables"]["$SPIKIE_FX_1"] == "1005"
        assert len(data["oops_events_all"]) == 7
        assert "Executing : ListVar" in data["raw_responses"]["ListVar"]
        assert "Executing : ListOops" in data["raw_responses"]["ListOops"]

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_default_has_no_verbose_fields(self, mock_get_client):
        mock_get_client.return_value = _mock_client(_LISTVAR_RAW, _LISTOOPS_RAW)

        data = json.loads(await get_programmer_state())

        assert "all_variables" not in data
        assert "raw_responses" not in data
        assert "oops_events_all" not in data

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_diagnosis_flags_empty_selection(self, mock_get_client):
        listvar = _LISTVAR_RAW.replace("$SELECTEDFIXTURESCOUNT = 2",
                                       "$SELECTEDFIXTURESCOUNT = 0")
        mock_get_client.return_value = _mock_client(listvar, _LISTOOPS_RAW)

        data = json.loads(await get_programmer_state())

        assert data["programmer"]["selected_fixture_count"] == 0
        assert any("no-op" in d for d in data["diagnosis"])

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_diagnosis_reports_last_store_event(self, mock_get_client):
        mock_get_client.return_value = _mock_client(_LISTVAR_RAW, _LISTOOPS_RAW)

        data = json.loads(await get_programmer_state())

        assert any("Last store event" in d and "Sequ 3500" in d
                   for d in data["diagnosis"])

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_listoops_failure_degrades_gracefully(self, mock_get_client):
        client = MagicMock()
        client.send_command_with_response = AsyncMock(
            side_effect=[_LISTVAR_RAW, RuntimeError("ListOops exploded")]
        )
        mock_get_client.return_value = client

        data = json.loads(await get_programmer_state())

        # Programmer data still returned...
        assert data["programmer"]["selected_fixture_count"] == 2
        assert data["oops_stack_size"] is None
        assert data["recent_programmer_events"] == []
        # ...with the failure recorded.
        assert any("ListOops failed" in w for w in data["warnings"])

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_connection_error_propagates_as_json(self, mock_get_client):
        mock_get_client.return_value = MagicMock(
            send_command_with_response=AsyncMock(
                side_effect=ConnectionError("console unreachable")
            )
        )

        result = await get_programmer_state()
        data = json.loads(result)

        assert data.get("blocked") is True
        assert "Connection failed" in data.get("error", "")
