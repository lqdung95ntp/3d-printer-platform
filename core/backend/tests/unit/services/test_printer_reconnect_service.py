"""Tests for automatic recovery of active offline printer connections."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.app.services.printer_reconnect import PrinterReconnectService


@pytest.mark.asyncio
async def test_reconnects_an_active_printer_without_a_client_when_due():
    printer = SimpleNamespace(id=7, name="CORE One", is_active=True, reconnect_interval_seconds=30)
    manager = SimpleNamespace(get_client=lambda printer_id: None, connect_printer=AsyncMock(return_value=True))
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([printer], now=100.0)

    manager.connect_printer.assert_awaited_once_with(printer)
    assert service.next_attempt_at[printer.id] == 130.0


@pytest.mark.asyncio
async def test_does_not_reconnect_a_healthy_printer():
    printer = SimpleNamespace(id=7, name="CORE One", is_active=True, reconnect_interval_seconds=30)
    manager = SimpleNamespace(
        get_client=lambda printer_id: SimpleNamespace(state=SimpleNamespace(connected=True)),
        connect_printer=AsyncMock(),
    )
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([printer], now=100.0)

    manager.connect_printer.assert_not_awaited()
    assert printer.id not in service.next_attempt_at


@pytest.mark.asyncio
async def test_leaves_an_existing_disconnected_bambu_client_to_paho_reconnect():
    printer = SimpleNamespace(
        id=7,
        name="P1P",
        provider="bambu",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    manager = SimpleNamespace(
        get_client=lambda printer_id: SimpleNamespace(state=SimpleNamespace(connected=False)),
        connect_printer=AsyncMock(),
    )
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([printer], now=100.0)

    manager.connect_printer.assert_not_awaited()
    assert printer.id not in service.next_attempt_at


@pytest.mark.asyncio
async def test_recreates_a_bambu_printer_when_no_client_exists():
    printer = SimpleNamespace(
        id=7,
        name="P1P",
        provider="bambu",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    manager = SimpleNamespace(get_client=lambda printer_id: None, connect_printer=AsyncMock(return_value=True))
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([printer], now=100.0)

    manager.connect_printer.assert_awaited_once_with(printer)


@pytest.mark.asyncio
async def test_startup_grace_defers_reconnects_until_initial_connections_settle():
    printer = SimpleNamespace(
        id=7,
        name="Klipper",
        provider="klipper",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    manager = SimpleNamespace(get_client=lambda printer_id: None, connect_printer=AsyncMock(return_value=True))
    service = PrinterReconnectService(manager, session_factory=None)
    service._reconnect_not_before = 160.0

    await service.reconnect_due_printers([printer], now=100.0)
    manager.connect_printer.assert_not_awaited()

    await service.reconnect_due_printers([printer], now=160.0)
    manager.connect_printer.assert_awaited_once_with(printer)


@pytest.mark.asyncio
async def test_waits_for_the_printer_specific_interval_before_retrying_again():
    printer = SimpleNamespace(id=7, name="CORE One", is_active=True, reconnect_interval_seconds=45)
    manager = SimpleNamespace(get_client=lambda printer_id: None, connect_printer=AsyncMock(return_value=False))
    service = PrinterReconnectService(manager, session_factory=None)

    await service.reconnect_due_printers([printer], now=100.0)
    await service.reconnect_due_printers([printer], now=144.9)
    await service.reconnect_due_printers([printer], now=145.0)

    assert manager.connect_printer.await_count == 2


@pytest.mark.asyncio
async def test_drops_retry_schedule_for_inactive_printer():
    printer = SimpleNamespace(id=7, name="CORE One", is_active=False, reconnect_interval_seconds=30)
    manager = SimpleNamespace(get_client=lambda printer_id: None, connect_printer=AsyncMock())
    service = PrinterReconnectService(manager, session_factory=None)
    service.next_attempt_at[printer.id] = 20.0

    await service.reconnect_due_printers([printer], now=100.0)

    manager.connect_printer.assert_not_awaited()
    assert printer.id not in service.next_attempt_at


@pytest.mark.asyncio
async def test_moonraker_ip_recovery_updates_db_and_reconnects(monkeypatch):
    printer = SimpleNamespace(
        id=8,
        name="Snapmaker U1-1",
        model="Snapmaker U1",
        provider="klipper",
        ip_address="192.168.1.21",
        api_url="http://192.168.1.21:7125",
        serial_number="KLIPPER-192-168-1-21",
        external_camera_url="http://192.168.1.21:7125/server/files/camera/monitor.jpg",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    fake_hit = {
        "ip_address": "192.168.1.15",
        "port": 7125,
        "api_url": "http://192.168.1.15:7125",
        "serial_number": "8110026082500051I2J8",
        "model": "Snapmaker U1",
        "hostname": "lava",
    }

    mock_resolve = AsyncMock(return_value=fake_hit)
    monkeypatch.setattr("backend.app.services.discovery.resolve_moonraker_printer", mock_resolve)

    manager = SimpleNamespace(
        get_client=lambda printer_id: None,
        connect_printer=AsyncMock(side_effect=[False, True]),
    )
    mock_db = AsyncMock()
    mock_db.add = lambda x: None
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()

    service = PrinterReconnectService(manager, session_factory=None)
    await service.reconnect_due_printers([printer], now=100.0, db=mock_db)

    assert printer.ip_address == "192.168.1.15"
    assert printer.api_url == "http://192.168.1.15:7125"
    assert printer.serial_number == "8110026082500051I2J8"
    assert "192.168.1.15" in printer.external_camera_url
    assert manager.connect_printer.await_count == 2
    mock_db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_sync_moonraker_hardware_info_upgrades_placeholder_serial():
    printer = SimpleNamespace(
        id=8,
        name="Snapmaker U1-1",
        model="Snapmaker U1",
        provider="klipper",
        ip_address="192.168.1.15",
        serial_number="KLIPPER-192-168-1-21",
        is_active=True,
    )
    fake_client = SimpleNamespace(
        state=SimpleNamespace(connected=True),
        get_hardware_identifiers=lambda: {"serial_number": "8110026082500051I2J8"},
    )
    manager = SimpleNamespace(get_client=lambda pid: fake_client)
    mock_db = AsyncMock()
    mock_db.add = lambda x: None
    mock_db.commit = AsyncMock()

    service = PrinterReconnectService(manager, session_factory=None)
    await service._sync_moonraker_hardware_info(printer, mock_db)

    assert printer.serial_number == "8110026082500051I2J8"
    mock_db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_bambu_ip_recovery_updates_db_and_reconnects(monkeypatch):
    printer = SimpleNamespace(
        id=1,
        name="X2D",
        model="X2D",
        provider="bambu",
        ip_address="192.168.1.8",
        serial_number="20P6BJ650801484",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    fake_hit = {
        "ip_address": "192.168.1.24",
        "serial_number": "20P6BJ650801484",
        "name": "Bambu X2D (1484)",
        "model": "N6",
    }
    mock_resolve = AsyncMock(return_value=fake_hit)
    monkeypatch.setattr("backend.app.services.discovery.resolve_bambu_printer", mock_resolve)

    manager = SimpleNamespace(
        get_client=lambda printer_id: SimpleNamespace(state=SimpleNamespace(connected=False)),
        connect_printer=AsyncMock(return_value=True),
    )
    mock_db = AsyncMock()
    mock_db.add = lambda x: None
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()

    service = PrinterReconnectService(manager, session_factory=None)
    await service.reconnect_due_printers([printer], now=100.0, db=mock_db)

    assert printer.ip_address == "192.168.1.24"
    mock_db.commit.assert_awaited_once()
    manager.connect_printer.assert_awaited_once_with(printer)


@pytest.mark.asyncio
async def test_bambu_ip_recovery_leaves_client_when_ip_unchanged(monkeypatch):
    printer = SimpleNamespace(
        id=1,
        name="X2D",
        model="X2D",
        provider="bambu",
        ip_address="192.168.1.8",
        serial_number="20P6BJ650801484",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    mock_resolve = AsyncMock(return_value=None)
    monkeypatch.setattr("backend.app.services.discovery.resolve_bambu_printer", mock_resolve)

    manager = SimpleNamespace(
        get_client=lambda printer_id: SimpleNamespace(state=SimpleNamespace(connected=False)),
        connect_printer=AsyncMock(),
    )
    mock_db = AsyncMock()
    mock_db.commit = AsyncMock()

    service = PrinterReconnectService(manager, session_factory=None)
    await service.reconnect_due_printers([printer], now=100.0, db=mock_db)

    assert printer.ip_address == "192.168.1.8"
    mock_db.commit.assert_not_awaited()
    manager.connect_printer.assert_not_awaited()
    mock_resolve.assert_awaited_once_with(
        serial_number="20P6BJ650801484",
        current_ip="192.168.1.8",
        known_ips=set(),
    )


@pytest.mark.asyncio
async def test_bambu_transient_reconnect_does_not_bypass_recovery_cooldown(monkeypatch):
    printer = SimpleNamespace(
        id=1,
        name="X2D",
        model="X2D",
        provider="bambu",
        ip_address="192.168.1.3",
        serial_number="20P6BJ650801484",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    mock_resolve = AsyncMock(return_value=None)
    monkeypatch.setattr("backend.app.services.discovery.resolve_bambu_printer", mock_resolve)

    state = SimpleNamespace(connected=False)
    manager = SimpleNamespace(
        get_client=lambda printer_id: SimpleNamespace(state=state),
        connect_printer=AsyncMock(),
    )
    mock_db = AsyncMock()
    service = PrinterReconnectService(manager, session_factory=None)

    # First disconnect triggers recovery probe at t=100, scheduling next attempt at t=130
    await service.reconnect_due_printers([printer], now=100.0, db=mock_db)
    assert mock_resolve.await_count == 1
    assert service.next_attempt_at[printer.id] == 130.0

    # Brief reconnect at t=101 must NOT wipe the 130.0 cooldown
    state.connected = True
    await service.reconnect_due_printers([printer], now=101.0, db=mock_db)
    assert service.next_attempt_at[printer.id] == 130.0

    # Subsequent disconnect at t=102 must NOT re-trigger recovery probe before t=130
    state.connected = False
    await service.reconnect_due_printers([printer], now=102.0, db=mock_db)
    assert mock_resolve.await_count == 1

    # Once connected at or after t=130, cooldown is cleared
    state.connected = True
    await service.reconnect_due_printers([printer], now=130.0, db=mock_db)
    assert printer.id not in service.next_attempt_at


@pytest.mark.asyncio
async def test_bambu_ip_recovery_reclaims_ip_from_offline_printer(monkeypatch):
    printer1 = SimpleNamespace(
        id=1,
        name="A1-2",
        model="A1",
        provider="bambu",
        ip_address="192.168.1.18",
        serial_number="03900D610211051",
        is_active=True,
        reconnect_interval_seconds=30,
    )
    printer2 = SimpleNamespace(
        id=2,
        name="A1-4",
        model="A1",
        provider="bambu",
        ip_address="192.168.1.20",
        serial_number="039299641000061",
        is_active=True,
        reconnect_interval_seconds=30,
    )

    async def fake_resolve(serial_number, **kwargs):
        if serial_number == "03900D610211051":
            return {
                "ip_address": "192.168.1.20",
                "serial_number": "03900D610211051",
                "name": "BBL A1-2",
                "model": "A1",
            }
        return None

    mock_resolve = AsyncMock(side_effect=fake_resolve)
    monkeypatch.setattr("backend.app.services.discovery.resolve_bambu_printer", mock_resolve)

    manager = SimpleNamespace(
        get_client=lambda pid: SimpleNamespace(state=SimpleNamespace(connected=False)),
        connect_printer=AsyncMock(return_value=True),
        broadcast_printer_status=AsyncMock(),
        is_connected=lambda pid: False,
    )
    mock_db = AsyncMock()
    mock_db.commit = AsyncMock()
    mock_db.refresh = AsyncMock()
    added_objects = []
    mock_db.add = lambda obj: added_objects.append(obj)

    service = PrinterReconnectService(manager, session_factory=None)
    await service.reconnect_due_printers([printer1, printer2], now=100.0, db=mock_db)

    # Known IPs passed to resolve_bambu_printer should NOT include 192.168.1.20 because printer2 is offline
    assert mock_resolve.await_args_list[0].kwargs == {
        "serial_number": "03900D610211051",
        "current_ip": "192.168.1.18",
        "known_ips": set(),
    }
    # Printer 1 must take 192.168.1.20
    assert printer1.ip_address == "192.168.1.20"
    # Printer 2's stale IP must be cleared
    assert printer2.ip_address == "0.0.0.0"
    # Reconnect and broadcast must be called
    manager.connect_printer.assert_awaited_once_with(printer1)
    manager.broadcast_printer_status.assert_awaited_once_with(1)
    mock_db.commit.assert_awaited()




