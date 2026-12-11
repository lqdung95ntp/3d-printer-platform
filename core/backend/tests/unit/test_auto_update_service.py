"""Unit tests for AutoUpdateService."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.auto_update import (
    AutoUpdateService,
    DEFAULT_RETRY_DELAY,
    DEFAULT_TIMEOUT_MINUTES,
    DEFAULT_UPDATE_TIME,
)


@pytest.fixture
def service():
    srv = AutoUpdateService()
    yield srv
    srv.stop_scheduler()


@pytest.mark.asyncio
async def test_auto_update_service_defaults(service):
    assert service._current_phase == "idle"
    assert service._is_checking is False


@pytest.mark.asyncio
async def test_is_system_busy_when_idle(service):
    with patch("backend.app.services.background_dispatch.background_dispatch") as mock_dispatch:
        mock_dispatch._active_jobs = {}
        mock_dispatch._running_tasks = {}
        mock_dispatch._queued_jobs = []

        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar.return_value = 0
        mock_db.execute.return_value = mock_result

        with patch("backend.app.services.printer_manager.printer_manager") as mock_pm:
            mock_pm._clients = {}

            busy, reason = await service.is_system_busy(mock_db)
            assert busy is False
            assert reason == "System is idle"


@pytest.mark.asyncio
async def test_is_system_busy_when_dispatch_active(service):
    with patch("backend.app.services.background_dispatch.background_dispatch") as mock_dispatch:
        mock_dispatch._active_jobs = {1: MagicMock()}
        mock_dispatch._running_tasks = {}
        mock_dispatch._queued_jobs = []

        busy, reason = await service.is_system_busy(None)
        assert busy is True
        assert "dispatch" in reason.lower() or "upload" in reason.lower()


@pytest.mark.asyncio
async def test_is_system_busy_when_swapping_pei(service):
    with patch("backend.app.services.background_dispatch.background_dispatch") as mock_dispatch:
        mock_dispatch._active_jobs = {}
        mock_dispatch._running_tasks = {}
        mock_dispatch._queued_jobs = []

        mock_db = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalar.return_value = 0
        mock_db.execute.return_value = mock_result

        mock_client = MagicMock()
        mock_client.is_swapping_pei = True

        with patch("backend.app.services.printer_manager.printer_manager") as mock_pm:
            mock_pm._clients = {1: mock_client}

            busy, reason = await service.is_system_busy(mock_db)
            assert busy is True
            assert "Auto Swap PEI" in reason


@pytest.mark.asyncio
async def test_run_safe_update_flow_idle_triggers_update(service):
    mock_db = AsyncMock()

    with patch.object(service, "_get_auto_update_settings", return_value={
        "enabled": True,
        "time": "03:00",
        "retry_delay": 5,
        "timeout_minutes": 1,
    }), patch.object(service, "is_system_busy", return_value=(False, "System is idle")), \
       patch.object(service, "_trigger_update_execution", return_value={"ok": True}) as mock_exec:

        result = await service.run_safe_update_flow(mock_db, target_ref="v99.0.0", force=True)
        assert result["status"] == "updating"
        assert result["target"] == "v99.0.0"
        mock_exec.assert_called_once()


@pytest.mark.asyncio
async def test_run_safe_update_flow_timeout_postpones(service):
    mock_db = AsyncMock()

    time_values = [100.0, 100.0, 200.0, 300.0]

    def fake_monotonic():
        if time_values:
            return time_values.pop(0)
        return 999.0

    with patch.object(service, "_get_auto_update_settings", return_value={
        "enabled": True,
        "time": "03:00",
        "retry_delay": 1,
        "timeout_minutes": 1,
    }), patch.object(service, "is_system_busy", return_value=(True, "File dispatch in progress")), \
       patch("backend.app.services.auto_update.time.monotonic", side_effect=fake_monotonic):

        result = await service.run_safe_update_flow(mock_db, target_ref="v99.0.0", force=True)
        assert result["status"] == "postponed"
        assert "postponed" in result["message"].lower()
        assert service._current_phase == "postponed"


@pytest.mark.asyncio
async def test_trigger_update_execution_uses_watchtower_when_configured(service):
    mock_db = AsyncMock()
    with (
        patch("backend.app.services.auto_update.app_settings.self_update_enabled", True, create=True),
        patch(
            "backend.app.api.routes.updates._resolve_self_update_backend",
            return_value=("watchtower", "http://watchtower:8080", "wt-token"),
        ),
        patch(
            "backend.app.api.routes.updates.trigger_watchtower_update",
            new_callable=AsyncMock,
            return_value={"accepted": True, "job_id": "wt_123", "mode": "watchtower"},
        ) as mock_wt,
    ):
        res = await service._trigger_update_execution(mock_db, "v1.2.3")
        assert res["accepted"] is True
        assert res["mode"] == "watchtower"
        mock_wt.assert_awaited_once_with("http://watchtower:8080", "wt-token")


@pytest.mark.asyncio
async def test_trigger_update_execution_skips_git_on_termux_without_sidecar(service):
    mock_db = AsyncMock()
    with (
        patch("backend.app.services.auto_update.app_settings.self_update_enabled", False, create=True),
        patch("backend.app.api.routes.updates._is_termux_environment", return_value=True),
        patch("backend.app.api.routes.updates._is_docker_environment", return_value=False),
        patch("backend.app.api.routes.updates._perform_update", new_callable=AsyncMock) as mock_git,
    ):
        res = await service._trigger_update_execution(mock_db, "v1.2.3")
        assert "Termux" in res["message"]
        mock_git.assert_not_called()
