"""Unit tests for resolve_bambu_printer and resolve_ip_by_serial fallback."""

from unittest.mock import AsyncMock, patch

import pytest

from backend.app.services.discovery import (
    PrinterDiscoveryService,
    resolve_bambu_printer,
)


@pytest.mark.asyncio
async def test_resolve_bambu_printer_finds_host_by_tls(monkeypatch):
    target_serial = "20P6BJ650801484"

    # Mock open_connection so only 192.168.1.24 has port 8883 open
    async def mock_open_connection(ip, port):
        if ip == "192.168.1.24" and port == 8883:
            writer = AsyncMock()
            writer.close = lambda: None
            writer.wait_closed = AsyncMock()
            return None, writer
        raise OSError("Connection refused")

    monkeypatch.setattr("asyncio.open_connection", mock_open_connection)

    # Mock _get_printer_info_tls on subnet_scanner
    async def mock_tls_info(ip, timeout=1.5):
        if ip == "192.168.1.24":
            return target_serial, "Bambu X2D (1484)", "N6"
        return None, None, None

    with patch("backend.app.services.discovery.subnet_scanner._get_printer_info_tls", side_effect=mock_tls_info):
        result = await resolve_bambu_printer(
            serial_number=target_serial,
            subnet="192.168.1.0/27",  # Subnet covering .1 to .30 including .24
            current_ip="192.168.1.8",
        )

    # Even though .24 is outside .0/29, current_ip's subnet will be probed or .24 is in the hosts
    assert result is not None
    assert result["ip_address"] == "192.168.1.24"
    assert result["serial_number"] == target_serial
    assert result["model"] == "N6"


@pytest.mark.asyncio
async def test_resolve_ip_by_serial_uses_fallback_in_docker(monkeypatch):
    target_serial = "20P6BJ650801484"
    service = PrinterDiscoveryService()

    # Simulate running in docker
    monkeypatch.setattr("backend.app.services.discovery.is_running_in_docker", lambda: True)

    fake_hit = {
        "ip_address": "192.168.1.24",
        "serial_number": target_serial,
        "name": "Bambu X2D (1484)",
        "model": "N6",
    }
    mock_resolve = AsyncMock(return_value=fake_hit)
    monkeypatch.setattr("backend.app.services.discovery.resolve_bambu_printer", mock_resolve)

    resolved_ip = await service.resolve_ip_by_serial(target_serial, current_ip="192.168.1.8")
    assert resolved_ip == "192.168.1.24"
    assert service._discovered[target_serial].ip_address == "192.168.1.24"


@pytest.mark.asyncio
async def test_resolve_bambu_printer_never_probes_current_ip(monkeypatch):
    probed_ips: list[str] = []

    async def mock_open_connection(ip, port):
        probed_ips.append(ip)
        raise OSError("Connection refused")

    monkeypatch.setattr("asyncio.open_connection", mock_open_connection)

    result = await resolve_bambu_printer(
        serial_number="20P6BJ650801484",
        subnet="192.168.1.0/29",
        current_ip="192.168.1.3",
    )

    assert result is None
    assert "192.168.1.3" not in probed_ips

