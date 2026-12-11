"""Effect application tools (Phase 2 — suite effets).

Clients are mocked — no console writes. Error-detection cases use the fork's
real console formats (``Error #66 CANNOT ASSIGN`` without colon,
``ERROR #72 : COMMAND NOT EXECUTED`` in upper case) that the upstream
``detect_error`` regex would have missed. ``ok`` is never asserted from the
tool itself: it comes from the central reply-annotation layer
(``_handle_errors`` → ``annotate_tool_result``).
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

OK_PROMPT = "[Channel]>"


def _client_with_replies(*replies: str) -> MagicMock:
    client = MagicMock()
    client.send_command_with_response = AsyncMock(side_effect=list(replies))
    return client


def _sent_commands(client: MagicMock) -> list[str]:
    return [c[0][0] for c in client.send_command_with_response.call_args_list]


class TestApplyEffect:
    """apply_effect — 'at effect N', optional selection, verified sequence."""

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_applies_to_current_selection(self, mock_get_client):
        """No selection given → only the 'at effect N' command is sent."""
        from src.server import apply_effect

        client = _client_with_replies(OK_PROMPT)
        mock_get_client.return_value = client

        result = await apply_effect(effect_id=5)
        data = json.loads(result)

        assert _sent_commands(client) == ["at effect 5"]
        assert data["commands_sent"] == ["at effect 5"]
        assert data["ok"] is True
        assert "error_code" not in data

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_group_selection_then_apply(self, mock_get_client):
        from src.server import apply_effect

        client = _client_with_replies(OK_PROMPT, OK_PROMPT)
        mock_get_client.return_value = client

        result = await apply_effect(effect_id=5, group_id=2)
        data = json.loads(result)

        assert _sent_commands(client) == ["group 2", "at effect 5"]
        assert data["commands_sent"] == ["group 2", "at effect 5"]
        assert data["ok"] is True

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_fixture_range_selection_then_apply(self, mock_get_client):
        from src.server import apply_effect

        client = _client_with_replies(OK_PROMPT, OK_PROMPT)
        mock_get_client.return_value = client

        result = await apply_effect(effect_id=5, fixture_id=1, fixture_end=10)
        data = json.loads(result)

        assert _sent_commands(client) == ["selfix fixture 1 thru 10", "at effect 5"]
        assert data["ok"] is True

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_selection_failure_blocks_apply_and_surfaces(self, mock_get_client):
        """Selection rejected → apply never sent, failure surfaces."""
        from src.server import apply_effect

        client = _client_with_replies(
            "Error #14: OBJECT DOES NOT EXIST\r\n[Channel]>", "[Fixture]>"
        )
        mock_get_client.return_value = client

        result = await apply_effect(effect_id=5, group_id=99)
        data = json.loads(result)

        # Only the selection command was sent — the apply never ran.
        assert _sent_commands(client) == ["group 99"]
        assert data["commands_sent"] == ["group 99"]
        assert "Error #14" in data["raw_response"]
        assert data["error_code"] == 14
        assert data["error_text"] == "OBJECT DOES NOT EXIST"
        # ``ok`` is owned by the annotation layer — and it says False.
        assert data["ok"] is False
        assert data["console_errors"][0]["code"] == 14

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_apply_failure_surfaces(self, mock_get_client):
        """Selection OK but apply rejected → failure surfaces, ok=False."""
        from src.server import apply_effect

        client = _client_with_replies(
            "[Channel]>", "\x1b[31mError #66 CANNOT ASSIGN\x1b[0m\r\n[Channel]>"
        )
        mock_get_client.return_value = client

        result = await apply_effect(effect_id=5, group_id=2)
        data = json.loads(result)

        assert _sent_commands(client) == ["group 2", "at effect 5"]
        assert data["ok"] is False
        assert data["console_errors"][0]["code"] == 66
        assert data["error_code"] == 66
        assert data["error_text"] == "CANNOT ASSIGN"

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_rights_denial_format_surfaces(self, mock_get_client):
        """ERROR #72 : COMMAND NOT EXECUTED (real fork format) is caught."""
        from src.server import apply_effect

        # No selection → a single command, so the rejection is the first reply.
        client = _client_with_replies(
            "ERROR #72 : COMMAND NOT EXECUTED\r\n[Channel]>"
        )
        mock_get_client.return_value = client

        result = await apply_effect(effect_id=5)
        data = json.loads(result)

        assert data["ok"] is False
        assert data["console_errors"][0]["code"] == 72
        assert data["console_errors"][0]["message"] == "COMMAND NOT EXECUTED"

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_bare_effect_form_is_never_sent(self, mock_get_client):
        """The bare 'effect N' form fails silently on 3.9.60 (#92) — never sent."""
        from src.server import apply_effect

        client = _client_with_replies(OK_PROMPT)
        mock_get_client.return_value = client

        await apply_effect(effect_id=7)
        assert _sent_commands(client) == ["at effect 7"]


class TestSetEffectForm:
    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_numeric_form(self, mock_get_client):
        from src.server import set_effect_form

        client = _client_with_replies(OK_PROMPT)
        mock_get_client.return_value = client

        result = await set_effect_form(form=2)
        data = json.loads(result)

        assert _sent_commands(client) == ["effectform 2"]
        assert data["command_sent"] == "effectform 2"
        assert data["ok"] is True

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_named_form(self, mock_get_client):
        from src.server import set_effect_form

        client = _client_with_replies(OK_PROMPT)
        mock_get_client.return_value = client

        result = await set_effect_form(form="sin")
        data = json.loads(result)

        assert _sent_commands(client) == ["effectform sin"]
        assert data["ok"] is True

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_console_rejection_surfaces(self, mock_get_client):
        from src.server import set_effect_form

        client = _client_with_replies(
            "\x1b[31mError #66 CANNOT ASSIGN\x1b[0m\r\n[Channel]>"
        )
        mock_get_client.return_value = client

        result = await set_effect_form(form=2)
        data = json.loads(result)

        assert data["ok"] is False
        assert data["console_errors"][0]["code"] == 66
        assert data["console_errors"][0]["message"] == "CANNOT ASSIGN"


class TestSetEffectSeconds:
    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_sends_effectsec(self, mock_get_client):
        from src.server import set_effect_seconds

        client = _client_with_replies(OK_PROMPT)
        mock_get_client.return_value = client

        result = await set_effect_seconds(seconds=2)
        data = json.loads(result)

        assert _sent_commands(client) == ["effectsec 2"]
        assert data["command_sent"] == "effectsec 2"
        assert data["ok"] is True

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_rights_denial_format_surfaces(self, mock_get_client):
        from src.server import set_effect_seconds

        client = _client_with_replies(
            "ERROR #72 : COMMAND NOT EXECUTED\r\n[Channel]>"
        )
        mock_get_client.return_value = client

        result = await set_effect_seconds(seconds=2)
        data = json.loads(result)

        assert data["ok"] is False
        assert data["console_errors"][0]["code"] == 72
        assert data["console_errors"][0]["message"] == "COMMAND NOT EXECUTED"


class TestSetEffectEnvelope:
    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_single_parameter(self, mock_get_client):
        from src.server import set_effect_envelope

        client = _client_with_replies(OK_PROMPT)
        mock_get_client.return_value = client

        result = await set_effect_envelope(attack=50)
        data = json.loads(result)

        assert _sent_commands(client) == ["effectattack 50"]
        assert data["envelope"] == ["attack=50"]
        assert data["ok"] is True

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_full_envelope_in_order(self, mock_get_client):
        """delay/fade are covered here exclusively (set_effect_param does not)."""
        from src.server import set_effect_envelope

        client = _client_with_replies(*([OK_PROMPT] * 4))
        mock_get_client.return_value = client

        result = await set_effect_envelope(attack=10, decay=20, delay=30, fade=40)
        data = json.loads(result)

        assert _sent_commands(client) == [
            "effectattack 10",
            "effectdecay 20",
            "effectdelay 30",
            "effectfade 40",
        ]
        assert data["envelope"] == ["attack=10", "decay=20", "delay=30", "fade=40"]
        assert data["ok"] is True

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_no_parameter_is_blocked_without_sending(self, mock_get_client):
        from src.server import set_effect_envelope

        client = _client_with_replies(OK_PROMPT)
        mock_get_client.return_value = client

        result = await set_effect_envelope()
        data = json.loads(result)

        assert data["blocked"] is True
        client.send_command_with_response.assert_not_called()

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_sequence_aborts_at_first_failure(self, mock_get_client):
        """A rejected middle parameter stops the rest of the envelope."""
        from src.server import set_effect_envelope

        client = _client_with_replies(
            OK_PROMPT,
            "Error #27: SYNTAX ERROR\r\n[Channel]>",
            OK_PROMPT,
        )
        mock_get_client.return_value = client

        result = await set_effect_envelope(attack=10, decay=20, fade=40)
        data = json.loads(result)

        # fade was never sent — the sequence aborted at decay.
        assert _sent_commands(client) == ["effectattack 10", "effectdecay 20"]
        assert data["ok"] is False
        assert data["error_code"] == 27


class TestSetEffectSpeedGroup:
    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_links_speed_master_via_assign(self, mock_get_client):
        """The real speed-master link is 'assign specialmaster 3.<n>' (#92)."""
        from src.server import set_effect_speed_group

        client = _client_with_replies(OK_PROMPT)
        mock_get_client.return_value = client

        result = await set_effect_speed_group(group_id=2)
        data = json.loads(result)

        assert _sent_commands(client) == ["assign specialmaster 3.2"]
        assert data["command_sent"] == "assign specialmaster 3.2"
        assert data["ok"] is True

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_console_rejection_surfaces(self, mock_get_client):
        from src.server import set_effect_speed_group

        client = _client_with_replies(
            "\x1b[31mError #66 CANNOT ASSIGN\x1b[0m\r\n[Channel]>"
        )
        mock_get_client.return_value = client

        result = await set_effect_speed_group(group_id=1)
        data = json.loads(result)

        assert data["ok"] is False
        assert data["console_errors"][0]["code"] == 66


class TestSyncEffectsTool:
    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_sends_synceffects(self, mock_get_client):
        from src.server import sync_effects_tool

        client = _client_with_replies(OK_PROMPT)
        mock_get_client.return_value = client

        result = await sync_effects_tool()
        data = json.loads(result)

        assert _sent_commands(client) == ["synceffects"]
        assert data["command_sent"] == "synceffects"
        assert data["ok"] is True

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_console_rejection_surfaces(self, mock_get_client):
        from src.server import sync_effects_tool

        client = _client_with_replies(
            "ERROR #72 : COMMAND NOT EXECUTED\r\n[Channel]>"
        )
        mock_get_client.return_value = client

        result = await sync_effects_tool()
        data = json.loads(result)

        assert data["ok"] is False
        assert data["console_errors"][0]["code"] == 72


class TestStopEffects:
    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_sends_off_effect_literal(self, mock_get_client):
        from src.server import stop_effects

        client = _client_with_replies(OK_PROMPT)
        mock_get_client.return_value = client

        result = await stop_effects()
        data = json.loads(result)

        assert _sent_commands(client) == ["off effect"]
        assert data["command_sent"] == "off effect"
        assert data["ok"] is True

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_console_rejection_surfaces(self, mock_get_client):
        from src.server import stop_effects

        client = _client_with_replies(
            "\x1b[31mError #66 CANNOT ASSIGN\x1b[0m\r\n[Channel]>"
        )
        mock_get_client.return_value = client

        result = await stop_effects()
        data = json.loads(result)

        assert data["ok"] is False
        assert data["console_errors"][0]["code"] == 66
