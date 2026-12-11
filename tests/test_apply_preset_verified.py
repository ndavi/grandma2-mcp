"""apply_preset on the verified-sequence path (Phase 1, étape B).

The selection command is verified before the apply command is sent: a
rejected selection must not let the apply run against whatever selection is
left behind, and the failure must surface. The reply format stays additive —
``commands_sent``/``raw_response`` keep their meaning, ``ok`` stays owned by
the annotation layer.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _client_with_replies(*replies: str) -> MagicMock:
    client = MagicMock()
    client.send_command_with_response = AsyncMock(side_effect=list(replies))
    return client


class TestApplyPresetVerified:
    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_selection_failure_blocks_apply_and_surfaces(self, mock_get_client):
        """Selection rejected → apply never sent, failure surfaces."""
        from src.server import apply_preset

        client = _client_with_replies(
            "Error #14: OBJECT DOES NOT EXIST\r\n[Channel]>", "[Fixture]>"
        )
        mock_get_client.return_value = client

        result = await apply_preset(preset_type="color", preset_id=3, group_id=99)
        data = json.loads(result)

        # Only the selection command was sent — the apply never ran.
        calls = client.send_command_with_response.call_args_list
        assert [c[0][0] for c in calls] == ["group 99"]
        assert data["commands_sent"] == ["group 99"]
        # The failing reply is what comes back...
        assert "Error #14" in data["raw_response"]
        # ...with the failure made explicit (additive fields only).
        assert data["error_code"] == 14
        assert data["error_text"] == "OBJECT DOES NOT EXIST"
        # ``ok`` is owned by the annotation layer — and it says False.
        assert data["ok"] is False
        assert data["console_errors"][0]["code"] == 14

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_selection_failure_fixture_range(self, mock_get_client):
        """Same abort behavior for the fixture-range selection form."""
        from src.server import apply_preset

        client = _client_with_replies(
            "Error #14: OBJECT DOES NOT EXIST\r\n[Channel]>", "[Fixture]>"
        )
        mock_get_client.return_value = client

        result = await apply_preset(
            preset_type="gobo", preset_id=5, fixture_id=1, fixture_end=10
        )
        data = json.loads(result)

        calls = client.send_command_with_response.call_args_list
        assert [c[0][0] for c in calls] == ["selfix fixture 1 thru 10"]
        assert data["ok"] is False
        assert data["error_code"] == 14

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_apply_failure_surfaces(self, mock_get_client):
        """Selection OK but apply rejected → failure surfaces, ok=False."""
        from src.server import apply_preset

        client = _client_with_replies(
            "[Channel]>", "\x1b[31mError #66 CANNOT ASSIGN\x1b[0m\r\n[Channel]>"
        )
        mock_get_client.return_value = client

        result = await apply_preset(preset_type="color", preset_id=3, group_id=2)
        data = json.loads(result)

        calls = client.send_command_with_response.call_args_list
        assert [c[0][0] for c in calls] == ["group 2", "at preset 4.3"]
        assert data["commands_sent"] == ["group 2", "at preset 4.3"]
        assert data["ok"] is False
        assert data["console_errors"][0]["code"] == 66
        assert data["error_code"] == 66
        assert data["error_text"] == "CANNOT ASSIGN"

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_rights_denial_format_surfaces(self, mock_get_client):
        """ERROR #72 : COMMAND NOT EXECUTED (real fork format) is caught."""
        from src.server import apply_preset

        client = _client_with_replies(
            "[Channel]>", "ERROR #72 : COMMAND NOT EXECUTED\r\n[Channel]>"
        )
        mock_get_client.return_value = client

        result = await apply_preset(preset_type="color", preset_id=3, group_id=2)
        data = json.loads(result)

        assert data["ok"] is False
        assert data["error_code"] == 72
        assert data["error_text"] == "COMMAND NOT EXECUTED"

    @pytest.mark.asyncio
    @patch("src.server.get_client")
    async def test_success_shape_unchanged(self, mock_get_client):
        """Success keeps the existing JSON shape; no error fields added."""
        from src.server import apply_preset

        client = _client_with_replies("[Channel]>", "[Channel]>")
        mock_get_client.return_value = client

        result = await apply_preset(preset_type="position", preset_id=1, group_id=2)
        data = json.loads(result)

        assert data["commands_sent"] == ["group 2", "at preset 2.1"]
        assert data["raw_response"] == "[Channel]>"
        assert data["ok"] is True
        assert "error_code" not in data
        assert "error_text" not in data
