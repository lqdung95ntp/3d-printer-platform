"""Unit tests for features and fixes ported from Printbuddy v0.2.5.6."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from backend.app.schemas.printer import retarget_api_url_host
from backend.app.services.bambu_mqtt import merge_vt_tray
from backend.app.services.camera_fanout import (
    get_or_create_broadcaster,
    get_subscriber_count,
    shutdown_broadcaster,
)
from backend.app.services.printer_providers.moonraker import MoonrakerPrinterClient


class TestRetargetApiUrlHost:
    def test_retargets_matching_ip_preserving_port_and_path(self):
        assert (
            retarget_api_url_host("http://192.168.1.20:7125/api", "192.168.1.20", "192.168.1.55")
            == "http://192.168.1.55:7125/api"
        )

    def test_preserves_credentials_and_scheme(self):
        assert (
            retarget_api_url_host("https://admin:secret@printer.local:7125", "printer.local", "10.0.0.12")
            == "https://admin:secret@10.0.0.12:7125"
        )

    def test_leaves_custom_proxy_url_untouched(self):
        assert retarget_api_url_host("https://proxy.example.com/klipper", "192.168.1.20", "192.168.1.55") is None

    def test_wraps_ipv6_host_in_brackets(self):
        assert retarget_api_url_host("http://192.168.1.20:7125", "192.168.1.20", "fe80::1") == "http://[fe80::1]:7125"

    def test_retargets_on_device_camera_urls_and_skips_separate_camera_host(self):
        # Snapmaker U1 / Elegoo CC1 derived stream URLs follow the printer IP
        assert (
            retarget_api_url_host("http://192.168.1.20:3031/video", "192.168.1.20", "192.168.1.88")
            == "http://192.168.1.88:3031/video"
        )
        assert (
            retarget_api_url_host("rtsp://192.168.1.20:8554/stream", "192.168.1.20", "192.168.1.88")
            == "rtsp://192.168.1.88:8554/stream"
        )
        # External webcam on a separate Raspberry Pi is left untouched
        assert retarget_api_url_host("http://192.168.1.99:8080/?action=stream", "192.168.1.20", "192.168.1.88") is None


class TestMergeVtTray:
    def test_merges_incremental_push_into_stored_slot(self):
        existing = [
            {
                "id": "254",
                "tray_type": "PLA",
                "tray_info_idx": "GFL99",
                "tray_color": "FF0000FF",
                "nozzle_temp_min": "190",
                "nozzle_temp_max": "230",
            }
        ]
        incoming = [{"id": "254", "nozzle_temp_max": "270"}]
        merged = merge_vt_tray(existing, incoming)
        assert merged == [
            {
                "id": "254",
                "tray_type": "PLA",
                "tray_info_idx": "GFL99",
                "tray_color": "FF0000FF",
                "nozzle_temp_min": "190",
                "nozzle_temp_max": "270",
            }
        ]

    def test_explicit_clear_still_clears(self):
        existing = [{"id": "254", "tray_type": "PLA", "tray_color": "FF0000FF"}]
        incoming = [{"id": "254", "tray_type": "", "tray_color": ""}]
        merged = merge_vt_tray(existing, incoming)
        assert merged == [{"id": "254", "tray_type": "", "tray_color": ""}]

    def test_merges_without_id_when_single_slot_stored(self):
        existing = [{"id": "254", "tray_type": "PETG"}]
        incoming = [{"nozzle_temp_max": "260"}]
        merged = merge_vt_tray(existing, incoming)
        assert merged == [{"id": "254", "tray_type": "PETG", "nozzle_temp_max": "260"}]


class TestCameraFanoutSubscriberCount:
    @pytest.mark.asyncio
    async def test_subscriber_count_tracks_live_viewers(self):
        key = "printer-test-v0256-count"

        async def _upstream(disconnect_event):
            await disconnect_event.wait()
            if False:  # pragma: no cover
                yield b""

        assert get_subscriber_count(key) == 0
        bc = await get_or_create_broadcaster(key, _upstream)
        q1 = await bc.subscribe()
        q2 = await bc.subscribe()
        assert get_subscriber_count(key) == 2

        await bc.unsubscribe(q1)
        assert get_subscriber_count(key) == 1

        await bc.unsubscribe(q2)
        assert get_subscriber_count(key) == 0
        await shutdown_broadcaster(key)


class TestMoonrakerDownloadFileTo:
    def _make_client(self) -> MoonrakerPrinterClient:
        return MoonrakerPrinterClient(base_url="http://192.168.1.50:7125")

    def test_streams_gcode_to_destination(self, tmp_path: Path):
        client = self._make_client()
        dest = tmp_path / "benchy.gcode"

        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.headers = {"content-length": "10"}
        fake_resp.iter_bytes.return_value = [b"G28\n", b"G1 X10"]
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        with patch("backend.app.services.printer_providers.moonraker.httpx.stream", return_value=fake_resp):
            written = client.download_file_to("benchy.gcode", dest, max_bytes=1024)

        assert written == 10
        assert dest.read_bytes() == b"G28\nG1 X10"

    def test_rejects_file_over_declared_limit(self, tmp_path: Path):
        client = self._make_client()
        dest = tmp_path / "huge.gcode"

        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.headers = {"content-length": "999999"}
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        with patch("backend.app.services.printer_providers.moonraker.httpx.stream", return_value=fake_resp):
            written = client.download_file_to("huge.gcode", dest, max_bytes=100)

        assert written is None
        assert not dest.exists()

    def test_returns_none_on_404(self, tmp_path: Path):
        client = self._make_client()
        dest = tmp_path / "missing.gcode"

        fake_resp = MagicMock()
        fake_resp.status_code = 404
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False

        with patch("backend.app.services.printer_providers.moonraker.httpx.stream", return_value=fake_resp):
            written = client.download_file_to("missing.gcode", dest, max_bytes=1024)

        assert written is None
        assert not dest.exists()
