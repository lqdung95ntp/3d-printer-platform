"""Unit tests for OctoEverywhere AI detection service (#3169, #3428)."""

from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from backend.app.schemas.settings import AppSettingsUpdate
from backend.app.services.octoeverywhere_detection import OctoEverywhereDetectionService


class TestOctoEverywhereSettingsValidators:
    """Validation tests for OctoEverywhere settings."""

    def test_provider_validator(self):
        assert AppSettingsUpdate(ai_detection_provider="obico").ai_detection_provider == "obico"
        assert AppSettingsUpdate(ai_detection_provider="octoeverywhere").ai_detection_provider == "octoeverywhere"
        with pytest.raises(ValueError, match="ai_detection_provider"):
            AppSettingsUpdate(ai_detection_provider="invalid_ai")

    def test_confidence_validator(self):
        for val in ("lowest", "low", "medium", "high", "highest"):
            assert AppSettingsUpdate(octoeverywhere_confidence=val).octoeverywhere_confidence == val
        with pytest.raises(ValueError, match="octoeverywhere_confidence"):
            AppSettingsUpdate(octoeverywhere_confidence="super_high")

    def test_action_validator(self):
        for val in ("notify", "pause", "pause_and_off"):
            assert AppSettingsUpdate(octoeverywhere_action=val).octoeverywhere_action == val
        with pytest.raises(ValueError, match="octoeverywhere_action"):
            AppSettingsUpdate(octoeverywhere_action="destroy")


class TestOctoEverywhereService:
    """Tests for OctoEverywhere detection lifecycle and API."""

    @pytest.mark.asyncio
    async def test_test_key_empty(self):
        svc = OctoEverywhereDetectionService()
        res = await svc.test_key("")
        assert res["ok"] is False
        assert "required" in res["error"]

    @pytest.mark.asyncio
    async def test_test_key_success(self):
        svc = OctoEverywhereDetectionService()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"contextId": "ctx-123"}

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_resp
            res = await svc.test_key("oe_test_key_123")

        assert res["ok"] is True
        assert "valid" in res["message"]

    @pytest.mark.asyncio
    async def test_test_key_unauthorized(self):
        svc = OctoEverywhereDetectionService()
        mock_resp = MagicMock()
        mock_resp.status_code = 401

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_resp
            res = await svc.test_key("invalid_key")

        assert res["ok"] is False
        assert "Invalid" in res["error"]

    @pytest.mark.asyncio
    async def test_trigger_action_pauses_printer(self):
        svc = OctoEverywhereDetectionService()
        settings = {"action": "pause"}
        status = MagicMock()
        status.name = "Bambu X1C"
        status.task_name = ""

        with patch("backend.app.services.obico_actions.execute_action", new_callable=AsyncMock) as mock_action:
            await svc._trigger_action(
                printer_id=1,
                status=status,
                settings=settings,
                reason="Spaghetti detected",
                suggested_action="pause",
            )

            mock_action.assert_awaited_once_with(1, "pause", "", 0.9)
