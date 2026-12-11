"""Verified execution core — build_result / send_verified / run_verified_sequence.

Ported from chienchuanw/gma2-mcp's ``tests/test_execution.py``, with the
detection cases adapted to the fork's real console formats (``Error #66
CANNOT ASSIGN`` without colon, ``ERROR #72 : COMMAND NOT EXECUTED`` in upper
case) — the upstream ``detect_error`` regex would have missed both.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.execution import (
    ExecutionResult,
    build_result,
    run_verified_sequence,
    send_verified,
)

CLEAR_OK_RAW = "Executing : \x1b[32mClear\x1b[37m\n\r [Fixture]>\x1b[K"
LIST_PRESET_ERROR_RAW = (
    'Executing : \x1b[32mList\x1b[37m \x1b[32mPreset\x1b[37m "color"\n\r'
    '\x1b[31mError : List Preset "color"\x1b[37m\n\r'
    "Error #14: OBJECT DOES NOT EXIST\r\n\r [Fixture]>\x1b[K"
)
# Real fork formats (console_feedback.py:21) the upstream detect_error misses:
# no colon after the number / upper case with a spaced colon.
CANNOT_ASSIGN_RAW = "\x1b[31mError #66 CANNOT ASSIGN\x1b[0m\r\n[Channel]>"
RIGHTS_DENIED_RAW = "ERROR #72 : COMMAND NOT EXECUTED\r\n[Channel]>"


class TestBuildResult:
    def test_success_response(self):
        result = build_result("Clear", CLEAR_OK_RAW)
        assert isinstance(result, ExecutionResult)
        assert result.ok is True
        assert result.error_code is None
        assert result.error_text is None
        assert result.raw == CLEAR_OK_RAW

    def test_error_response(self):
        result = build_result('List Preset "color"', LIST_PRESET_ERROR_RAW)
        assert result.ok is False
        assert result.error_code == 14
        assert result.error_text == "OBJECT DOES NOT EXIST"
        assert result.raw == LIST_PRESET_ERROR_RAW

    def test_error_without_colon_is_detected(self):
        # "Error #66 CANNOT ASSIGN" — no colon glued to the number.
        result = build_result("Assign Fixture 1 /fixid=99", CANNOT_ASSIGN_RAW)
        assert result.ok is False
        assert result.error_code == 66
        assert result.error_text == "CANNOT ASSIGN"

    def test_error_uppercase_with_spaced_colon_is_detected(self):
        # "ERROR #72 : COMMAND NOT EXECUTED" — upper case, space before colon.
        result = build_result("run sequence 1", RIGHTS_DENIED_RAW)
        assert result.ok is False
        assert result.error_code == 72
        assert result.error_text == "COMMAND NOT EXECUTED"

    def test_bare_rejection_without_number(self):
        result = build_result("Assign Fixture 1", "CANNOT ASSIGN\r\n[Channel]>")
        assert result.ok is False
        assert result.error_code is None
        assert result.error_text == "CANNOT ASSIGN"

    def test_empty_reply_is_not_an_error(self):
        result = build_result("Clear", "")
        assert result.ok is True
        assert result.echo == ""
        assert result.raw == ""

    def test_echo_is_ansi_stripped(self):
        result = build_result("Clear", CLEAR_OK_RAW)
        assert "\x1b" not in result.echo

    def test_echo_strips_private_ansi_params(self):
        # The fork's strip_ansi handles private params (\x1b[?25l) that the
        # upstream regex misses.
        raw = "\x1b[?25l\x1b[32mClear\x1b[0m\r\n[Fixture]>"
        result = build_result("Clear", raw)
        assert "\x1b" not in result.echo
        assert "?25l" not in result.echo

    def test_echo_is_rstripped_per_line(self):
        # The per-line rstrip the upstream strip_ansi did lives in
        # build_result, not in the shared fork helper.
        result = build_result("Clear", "Executing : Clear   \r\n[Fixture]>   ")
        assert result.echo == "Executing : Clear\n[Fixture]>"

    def test_lowercase_text_with_error_word_is_not_a_false_alarm(self):
        result = build_result("List Cue 1.0", "No errors found in cue 1.0\r\n[Cue]>")
        assert result.ok is True

    def test_echoed_command_label_is_not_a_false_alarm(self):
        # The console echoes the command; a label like "CANNOT ASSIGN" inside
        # it must not count (find_console_errors drops the echo).
        cmd = 'Label Group 3 "CANNOT ASSIGN"'
        result = build_result(cmd, f"{cmd}\r\n[Channel]>")
        assert result.ok is True

    def test_summary_on_error_includes_code_and_text(self):
        result = build_result('List Preset "color"', LIST_PRESET_ERROR_RAW)
        summary = result.summary()
        assert "14" in summary
        assert "OBJECT DOES NOT EXIST" in summary

    def test_summary_on_success_is_not_an_error(self):
        result = build_result("Clear", CLEAR_OK_RAW)
        assert "Error" not in result.summary()

    def test_summary_on_success_with_empty_echo_is_ok(self):
        result = build_result("Clear", "")
        assert result.summary() == "OK"


class TestSummaryUnnumberedError:
    def test_summary_omits_none_code(self):
        result = ExecutionResult(
            ok=False,
            echo="Error : illegal object",
            error_code=None,
            error_text="illegal object",
            raw="raw",
        )
        summary = result.summary()
        assert "None" not in summary
        assert "illegal object" in summary


class TestSendVerified:
    @pytest.mark.asyncio
    async def test_success_builds_ok_result(self):
        client = MagicMock()
        client.send_command_with_response = AsyncMock(return_value=CLEAR_OK_RAW)
        result = await send_verified(client, "Clear")
        assert isinstance(result, ExecutionResult)
        assert result.ok is True
        assert result.raw == CLEAR_OK_RAW
        client.send_command_with_response.assert_called_once_with("Clear")

    @pytest.mark.asyncio
    async def test_rejection_builds_failed_result(self):
        client = MagicMock()
        client.send_command_with_response = AsyncMock(return_value=CANNOT_ASSIGN_RAW)
        result = await send_verified(client, "Assign Fixture 1 /fixid=99")
        assert result.ok is False
        assert result.error_code == 66
        assert result.error_text == "CANNOT ASSIGN"

    @pytest.mark.asyncio
    async def test_kwargs_pass_through_to_client(self):
        # send_command_with_response is reused as-is: read strategy and
        # timeout options go straight to the client.
        client = MagicMock()
        client.send_command_with_response = AsyncMock(return_value="[Channel]>")
        await send_verified(client, "Clear", timeout=5.0, until_prompt=True)
        client.send_command_with_response.assert_called_once_with(
            "Clear", timeout=5.0, until_prompt=True
        )


class TestRunVerifiedSequence:
    def _client_with_replies(self, *replies: str) -> MagicMock:
        client = MagicMock()
        client.send_command_with_response = AsyncMock(side_effect=list(replies))
        return client

    @pytest.mark.asyncio
    async def test_all_commands_succeed(self):
        client = self._client_with_replies("[Channel]>", "[Fixture]>")
        seq = await run_verified_sequence(client, ["group 2", "at preset 2.1"])
        assert seq.ok is True
        assert seq.failed is None
        assert seq.commands_sent == ["group 2", "at preset 2.1"]
        assert client.send_command_with_response.call_count == 2

    @pytest.mark.asyncio
    async def test_abort_at_first_failure_stops_sequence(self):
        client = self._client_with_replies(
            "Error #14: OBJECT DOES NOT EXIST\r\n[Channel]>", "[Fixture]>"
        )
        seq = await run_verified_sequence(client, ["group 99", "at preset 2.1"])
        assert seq.ok is False
        # The apply command was never sent — the mock has only one reply left,
        # so a second send would raise StopIteration. Assert it explicitly.
        assert client.send_command_with_response.call_count == 1
        assert seq.commands_sent == ["group 99"]
        failed = seq.failed
        assert failed is not None
        assert failed.command == "group 99"
        assert failed.result.ok is False
        assert failed.result.error_code == 14
        assert failed.result.error_text == "OBJECT DOES NOT EXIST"

    @pytest.mark.asyncio
    async def test_abort_on_second_command(self):
        client = self._client_with_replies(
            "[Channel]>", "ERROR #72 : COMMAND NOT EXECUTED\r\n[Channel]>"
        )
        seq = await run_verified_sequence(client, ["group 2", "at preset 2.1"])
        assert seq.ok is False
        assert seq.commands_sent == ["group 2", "at preset 2.1"]
        failed = seq.failed
        assert failed is not None
        assert failed.command == "at preset 2.1"
        assert failed.result.error_code == 72
        assert failed.result.error_text == "COMMAND NOT EXECUTED"

    @pytest.mark.asyncio
    async def test_empty_sequence_sends_nothing(self):
        client = self._client_with_replies()
        seq = await run_verified_sequence(client, [])
        assert seq.ok is True
        assert seq.steps == ()
        assert seq.last is None
        assert client.send_command_with_response.call_count == 0

    @pytest.mark.asyncio
    async def test_kwargs_pass_through(self):
        client = self._client_with_replies("[Channel]>")
        await run_verified_sequence(client, ["Clear"], until_prompt=True)
        client.send_command_with_response.assert_called_once_with(
            "Clear", until_prompt=True
        )
