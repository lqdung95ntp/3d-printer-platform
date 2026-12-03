"""Regression tests for the [PLATE CHECK] mid-print G28 homing safety guard.

If on_print_start is ever invoked while a print is already underway (progress > 2%
or layer_num >= 1), [PLATE CHECK] must NEVER send G28 / home_axes or run plate
detection — homing mid-print interrupts the active print and risks crashing the
toolhead into the printed model.
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _make_printer(plate_detection_enabled: bool = True, model: str = "A1"):
    return SimpleNamespace(
        id=2,
        name="A1-4",
        model=model,
        serial_number="039299641000061",
        ip_address="192.168.1.30",
        access_code="12345678",
        plate_detection_enabled=plate_detection_enabled,
        plate_detection_roi_x=None,
        plate_detection_roi_y=None,
        plate_detection_roi_w=None,
        plate_detection_roi_h=None,
        plate_detection_threshold=None,
        external_camera_url=None,
        external_camera_type=None,
        external_camera_enabled=False,
        external_camera_snapshot_url=None,
        auto_archive=False,
        is_active=True,
    )


def _make_mock_session(printer):
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = printer
    mock_result.scalars.return_value.all.return_value = []

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(return_value=mock_result)

    @asynccontextmanager
    async def _session():
        yield mock_db

    return _session


def _make_mock_client(progress: float = 0.0, layer_num: int = 0, chamber_light: bool = False):
    client = MagicMock()
    client.state = SimpleNamespace(
        progress=progress,
        layer_num=layer_num,
        chamber_light=chamber_light,
        subtask_id="929088261",
        subtask_name="BMCU-cover_V3_plate_5",
        gcode_file="BMCU-cover_V3_plate_5.3mf",
        raw_data={},
    )
    client.home_axes = MagicMock(return_value=True)
    client.send_gcode = MagicMock(return_value=True)
    client.set_chamber_light = MagicMock(return_value=True)
    client.pause_print = MagicMock(return_value=True)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_data", "state_progress", "state_layer"),
    [
        ({"mc_percent": 45, "layer_num": 120}, 45.0, 0),
        ({"mc_percent": 49}, 49.0, 0),
        ({"mc_percent": 1, "layer_num": 1}, 1.0, 0),
        ({}, 10.0, 0),
        ({}, 0.0, 2),
    ],
)
async def test_plate_check_refuses_homing_mid_print(raw_data, state_progress, state_layer):
    """[PLATE CHECK] must skip G28 homing and vision check whenever progress > 2% or layer >= 1."""
    from backend.app import main as main_module

    printer = _make_printer(plate_detection_enabled=True, model="A1")
    client = _make_mock_client(progress=state_progress, layer_num=state_layer)
    mock_check_plate = AsyncMock()

    with (
        patch.object(main_module, "async_session", _make_mock_session(printer)),
        patch.object(main_module.printer_manager, "get_client", return_value=client),
        patch.object(main_module.printer_manager, "get_printer", return_value=None),
        patch.object(main_module, "notify_missing_spool_assignments_on_print_start", AsyncMock()),
        patch.object(main_module.smart_plug_manager, "on_print_start", AsyncMock()),
        patch.object(main_module, "_send_print_start_notification", AsyncMock()),
        patch("backend.app.services.plate_detection.check_plate_empty", mock_check_plate),
        patch("asyncio.sleep", AsyncMock()),
    ):
        await main_module.on_print_start(
            printer_id=2,
            data={
                "filename": "BMCU-cover_V3_plate_5.3mf",
                "subtask_name": "BMCU-cover_V3_plate_5",
                "remaining_time": 12000,
                "raw_data": raw_data,
            },
        )

    client.home_axes.assert_not_called()
    client.send_gcode.assert_not_called()
    client.set_chamber_light.assert_not_called()
    client.pause_print.assert_not_called()
    mock_check_plate.assert_not_called()


@pytest.mark.asyncio
async def test_plate_check_runs_normally_on_fresh_print():
    """Fresh print start (progress=0%, layer=0) must still run PEI plate check normally."""
    from backend.app import main as main_module

    printer = _make_printer(plate_detection_enabled=True, model="A1")
    client = _make_mock_client(progress=0.0, layer_num=0, chamber_light=False)
    mock_check_plate = AsyncMock(
        return_value=SimpleNamespace(has_pei=True, is_empty=True, confidence=0.85, difference_percent=3.1)
    )

    with (
        patch.object(main_module, "async_session", _make_mock_session(printer)),
        patch.object(main_module.printer_manager, "get_client", return_value=client),
        patch.object(main_module.printer_manager, "get_printer", return_value=None),
        patch.object(main_module, "notify_missing_spool_assignments_on_print_start", AsyncMock()),
        patch.object(main_module.smart_plug_manager, "on_print_start", AsyncMock()),
        patch.object(main_module, "_send_print_start_notification", AsyncMock()),
        patch("backend.app.services.plate_detection.check_plate_empty", mock_check_plate),
        patch("asyncio.sleep", AsyncMock()),
    ):
        await main_module.on_print_start(
            printer_id=2,
            data={
                "filename": "BMCU-cover_V3_plate_5.3mf",
                "subtask_name": "BMCU-cover_V3_plate_5",
                "remaining_time": 12000,
                "raw_data": {"mc_percent": 0, "layer_num": 0},
            },
        )

    client.home_axes.assert_called_once_with("all")
    mock_check_plate.assert_awaited_once()
    client.pause_print.assert_not_called()


@pytest.mark.parametrize(
    ("state", "progress", "layer_num", "gcode", "should_send"),
    [
        # Blocked: G28 while PAUSE / PREPARE / SLICING
        ("PAUSE", 0.0, 0, "G28", False),
        ("PREPARE", 0.0, 0, "G28", False),
        ("SLICING", 0.0, 0, "G28", False),
        # Blocked: G28 mid-print (layer >= 1 or progress > 2%)
        ("RUNNING", 45.0, 120, "G28", False),
        ("RUNNING", 3.0, 0, "G28", False),
        ("RUNNING", 1.0, 1, "G28 X Y", False),
        ("RUNNING", 50.0, 50, "M104 S0\nG28 Y;\nG1 Y100", False),
        # Allowed: non-G28 G-code or comment-only G28 while RUNNING
        ("RUNNING", 45.0, 120, "M104 S215", True),
        ("RUNNING", 45.0, 120, "; G28 comment only\nM140 S60", True),
        # Allowed: G28 when IDLE, FINISH, or pre-print layer 0 progress <= 2%
        ("IDLE", 0.0, 0, "G28", True),
        ("FINISH", 100.0, 200, "G28", True),
        ("RUNNING", 0.0, 0, "G28", True),
    ],
)
def test_mqtt_send_gcode_hardware_g28_safety_lock(state, progress, layer_num, gcode, should_send):
    """BambuMQTTClient.send_gcode must enforce the MQTT-layer G28 safety barrier."""
    from backend.app.services.bambu_mqtt import BambuMQTTClient

    client = BambuMQTTClient(ip_address="192.168.1.30", serial_number="039299641000061", access_code="12345678")
    client._client = MagicMock()
    client.state.connected = True
    client.state.state = state
    client.state.progress = progress
    client.state.layer_num = layer_num

    result = client.send_gcode(gcode)

    assert result is should_send
    if should_send:
        client._client.publish.assert_called_once()
    else:
        client._client.publish.assert_not_called()


@pytest.mark.parametrize("blocked_state", ["RUNNING", "PAUSE", "PREPARE", "SLICING", "FAILED", "unknown", ""])
def test_plate_calibration_ready_blocks_non_idle_or_finish(blocked_state):
    """Plate calibration endpoints must reject every state other than IDLE or FINISH."""
    from fastapi import HTTPException
    from backend.app.api.routes.camera import _require_printer_calibration_ready
    from backend.app.services import printer_manager as pm_mod

    mock_client = MagicMock()
    mock_client.state = SimpleNamespace(connected=True, state=blocked_state)

    with patch.object(pm_mod.printer_manager, "get_client", return_value=mock_client):
        with pytest.raises(HTTPException) as exc_info:
            _require_printer_calibration_ready(2)
        assert exc_info.value.status_code == 400


@pytest.mark.parametrize("allowed_state", ["IDLE", "FINISH", "idle", "finish"])
def test_plate_calibration_ready_allows_idle_and_finish(allowed_state):
    """Plate calibration endpoints must allow IDLE and FINISH when connected."""
    from backend.app.api.routes.camera import _require_printer_calibration_ready
    from backend.app.services import printer_manager as pm_mod

    mock_client = MagicMock()
    mock_client.state = SimpleNamespace(connected=True, state=allowed_state)

    with patch.object(pm_mod.printer_manager, "get_client", return_value=mock_client):
        assert _require_printer_calibration_ready(2) is mock_client


@pytest.mark.parametrize("blocked_state", ["RUNNING", "PAUSE", "PREPARE", "SLICING", "FAILED"])
def test_movement_ready_blocks_active_and_failed_states(blocked_state):
    """_check_printer_movement_ready must block RUNNING, PAUSE, PREPARE, SLICING, FAILED."""
    from fastapi import HTTPException
    from backend.app.api.routes.printers import _check_printer_movement_ready

    mock_client = MagicMock()
    mock_client.state = SimpleNamespace(state=blocked_state)

    with pytest.raises(HTTPException) as exc_info:
        _check_printer_movement_ready(mock_client)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_state", ["RUNNING", "PAUSE", "PREPARE", "SLICING", "UNKNOWN", ""])
async def test_pro_swap_pei_refuses_active_printer_states(blocked_state):
    """Pro Sidecar AutoSwapPeiEngine._execute_swap must refuse active/unknown printer states."""
    import sys
    from pathlib import Path

    pro_root = str(Path(__file__).resolve().parents[4] / "pro")
    if pro_root not in sys.path:
        sys.path.insert(0, pro_root)

    from app.modules.swap_pei.service import AutoSwapPeiEngine

    engine = AutoSwapPeiEngine()
    ok, msg = await engine._execute_swap({"id": 2, "model": "A1"}, {"state": blocked_state})
    assert ok is False
    assert "Cannot trigger Swap PEI" in msg
    assert 2 not in engine._swapping_printers

