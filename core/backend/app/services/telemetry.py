"""
Privacy-First Anonymous Telemetry Service for BeE Printer Platform.

Sends strictly aggregated, non-PII installation metrics (one-way SHA-256 hardware
device_id, OS/architecture, printer model counts, 7-day aggregate usage counters)
to BeE STEM Solutions to help prioritize hardware kit manufacturing and platform
improvements.

Guarantees:
- NEVER sends filenames, camera images, serial numbers, LAN IPs, access codes,
  or user credentials.
- Can be completely disabled via UI Settings (`telemetry_enabled = false`) or
  environment variable (`BEE_TELEMETRY_ENABLED=false`).
- Runs asynchronously with short timeouts and swallows all network errors so
  offline / LAN-only farms are never affected.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import httpx
from sqlalchemy import func, select

from backend.app.core.config import APP_VERSION
from backend.app.core.device import get_device_id
from backend.app.models.archive import PrintArchive
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.smart_plug import SmartPlug

logger = logging.getLogger(__name__)

BEE_CLOUD_URL = os.environ.get("BEE_CLOUD_URL", "https://beestemsolutions.com.vn").rstrip("/")
BEE_PRO_URL = os.environ.get("BEE_PRO_URL", "http://localhost:8001").rstrip("/")
HEARTBEAT_ENDPOINT = f"{BEE_CLOUD_URL}/api/product/farm/heartbeat/"

INITIAL_DELAY_SECONDS = 20
HEARTBEAT_INTERVAL_SECONDS = 6 * 3600  # Every 6 hours
SEVEN_DAYS_SECONDS = 7 * 86400


def _is_env_telemetry_enabled() -> bool:
    raw = os.environ.get("BEE_TELEMETRY_ENABLED", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _detect_os_info() -> tuple[str, str, bool, str]:
    """Return (os_type, arch, is_raspberry_pi, install_method)."""
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        os_type = "macos"
    elif sys_name in ("linux", "windows"):
        os_type = sys_name
    else:
        os_type = sys_name or "other"

    raw_arch = platform.machine().lower()
    if raw_arch in ("x86_64", "amd64"):
        arch = "amd64"
    elif raw_arch in ("aarch64", "arm64"):
        arch = "arm64"
    else:
        arch = raw_arch or "unknown"

    is_pi = False
    for probe in ("/proc/device-tree/model", "/sys/firmware/devicetree/base/model", "/proc/cpuinfo"):
        try:
            p = Path(probe)
            if p.exists() and p.is_file():
                content = p.read_bytes()[:4096].decode("utf-8", errors="ignore").lower()
                if "raspberry pi" in content:
                    is_pi = True
                    break
        except Exception:
            continue

    install_method = os.environ.get("BEE_INSTALL_METHOD", "").strip().lower()
    if not install_method:
        if os.environ.get("BEE_PI_BOX", "").strip().lower() in ("1", "true", "yes"):
            install_method = "pi_box"
        elif Path("/.dockerenv").exists():
            install_method = "docker"
        else:
            install_method = "native"

    return os_type, arch, is_pi, install_method


def _detect_timezone() -> str:
    tz = os.environ.get("TZ", "").strip()
    if tz:
        return tz[:100]
    try:
        tz_file = Path("/etc/timezone")
        if tz_file.exists():
            content = tz_file.read_text(encoding="utf-8").strip()
            if content:
                return content[:100]
    except Exception:
        pass
    try:
        name = datetime.now().astimezone().tzname()
        if name:
            return str(name)[:100]
    except Exception:
        pass
    return ""


def _normalize_model_name(raw_model: str | None) -> str:
    if not raw_model:
        return "UNKNOWN"
    clean = str(raw_model).strip().upper().replace("BAMBU LAB ", "").replace("BAMBULAB ", "")
    clean = clean.replace("-", "_").replace(" ", "_")
    while "__" in clean:
        clean = clean.replace("__", "_")
    return clean[:40] or "UNKNOWN"


class TelemetryService:
    """Background service sending anonymous, aggregated farm heartbeats."""

    def __init__(self) -> None:
        self._session_factory: Callable | None = None
        self._printer_manager: Any = None
        self._task: asyncio.Task | None = None
        self._counters_file = self._resolve_counters_file()

    def _resolve_counters_file(self) -> Path:
        for candidate in (Path("/app/data/.bee_telemetry_counters.json"), Path("data/.bee_telemetry_counters.json")):
            if candidate.parent.exists():
                return candidate
        return Path("data/.bee_telemetry_counters.json")

    def set_dependencies(self, session_factory: Callable, printer_manager: Any = None) -> None:
        self._session_factory = session_factory
        self._printer_manager = printer_manager

    def _load_counters(self) -> dict[str, list[int]]:
        try:
            if self._counters_file.exists():
                data = json.loads(self._counters_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {"skip_objects": []}

    def _save_counters(self, data: dict[str, list[int]]) -> None:
        try:
            self._counters_file.parent.mkdir(parents=True, exist_ok=True)
            self._counters_file.write_text(json.dumps(data), encoding="utf-8")
        except Exception:
            pass

    def record_skip_object_use(self) -> None:
        """Record an anonymous timestamp when Skip Objects is used (pruned to 7 days)."""
        now_ts = int(time.time())
        cutoff = now_ts - SEVEN_DAYS_SECONDS
        data = self._load_counters()
        events = [int(t) for t in data.get("skip_objects", []) if isinstance(t, (int, float)) and t >= cutoff]
        events.append(now_ts)
        data["skip_objects"] = events[-5000:]
        self._save_counters(data)

    def get_skip_objects_used_7d(self) -> int:
        cutoff = int(time.time()) - SEVEN_DAYS_SECONDS
        data = self._load_counters()
        return sum(1 for t in data.get("skip_objects", []) if isinstance(t, (int, float)) and t >= cutoff)

    async def _fetch_pro_metadata(self) -> dict[str, Any]:
        """Fetch non-PII plan/version/peripherals counts from local Pro Sidecar."""
        meta: dict[str, Any] = {
            "pro_version": "",
            "plan": "solo",
            "swap_kit_count": 0,
            "ai_assistant_count": 0,
        }
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                res = await client.get(f"{BEE_PRO_URL}/pro/api/v1/status")
                if res.status_code == 200:
                    body = res.json()
                    meta["pro_version"] = str(body.get("sidecar_version") or "")[:50]
                    lic = body.get("license") or {}
                    if isinstance(lic, dict) and lic.get("plan"):
                        meta["plan"] = str(lic.get("plan")).strip().lower()[:50]

                periph_res = await client.get(f"{BEE_PRO_URL}/pro/api/v1/peripherals")
                if periph_res.status_code == 200:
                    p_body = periph_res.json()
                    kits = p_body.get("swap_kits") or []
                    ais = p_body.get("ai_assistants") or []
                    meta["swap_kit_count"] = sum(
                        1 for k in kits if isinstance(k, dict) and k.get("status") == "active"
                    )
                    meta["ai_assistant_count"] = sum(
                        1 for a in ais if isinstance(a, dict) and a.get("status") == "active"
                    )
        except Exception:
            pass
        return meta

    def _count_live_ams(self) -> int:
        if not self._printer_manager:
            return 0
        total_ams = 0
        try:
            clients = getattr(self._printer_manager, "_clients", None) or {}
            for client in clients.values():
                state = getattr(client, "state", None)
                ams_list = getattr(state, "ams", None) if state else None
                if isinstance(ams_list, list):
                    total_ams += len(ams_list)
        except Exception:
            pass
        return total_ams

    async def is_enabled(self) -> bool:
        if not _is_env_telemetry_enabled():
            return False
        if not self._session_factory:
            return True
        try:
            async with self._session_factory() as db:
                res = await db.execute(select(Settings).where(Settings.key == "telemetry_enabled"))
                row = res.scalar_one_or_none()
                if row and row.value.strip().lower() == "false":
                    return False
        except Exception:
            pass
        return True

    async def collect_payload(self) -> dict[str, Any]:
        """Collect strictly anonymous, aggregated metrics (zero PII)."""
        os_type, arch, is_pi, install_method = _detect_os_info()
        pro_meta = await self._fetch_pro_metadata()

        ui_language = "vi"
        spoolman_enabled = False
        printer_count = 0
        printer_models: dict[str, int] = {}
        active_printers_7d = 0
        prints_7d = 0
        print_hours_7d = 0.0
        smart_plug_count = 0
        queue_enabled = False

        if self._session_factory:
            cutoff_7d = datetime.utcnow() - timedelta(days=7)
            try:
                async with self._session_factory() as db:
                    # Settings: language & spoolman_enabled only
                    settings_res = await db.execute(
                        select(Settings).where(Settings.key.in_(["language", "spoolman_enabled"]))
                    )
                    for s in settings_res.scalars().all():
                        if s.key == "language" and s.value:
                            ui_language = s.value.strip()[:20]
                        elif s.key == "spoolman_enabled":
                            spoolman_enabled = s.value.strip().lower() == "true"

                    # Printers: count & model counts only (NO serials, NO names, NO IPs)
                    printers_res = await db.execute(select(Printer.model))
                    for (model_val,) in printers_res.all():
                        printer_count += 1
                        norm = _normalize_model_name(model_val)
                        printer_models[norm] = printer_models.get(norm, 0) + 1

                    # 7-day aggregated print stats (NO filenames, NO print names)
                    archive_res = await db.execute(
                        select(
                            func.count(PrintArchive.id),
                            func.coalesce(func.sum(PrintArchive.print_time_seconds), 0),
                            func.count(func.distinct(PrintArchive.printer_id)),
                        ).where(PrintArchive.created_at >= cutoff_7d)
                    )
                    row = archive_res.one_or_none()
                    if row:
                        prints_7d = int(row[0] or 0)
                        print_hours_7d = round(float(row[1] or 0) / 3600.0, 2)
                        active_printers_7d = int(row[2] or 0)

                    # Smart plugs count
                    plug_res = await db.execute(select(func.count(SmartPlug.id)))
                    smart_plug_count = int(plug_res.scalar() or 0)

                    # Queue usage flag (boolean only)
                    queue_res = await db.execute(select(func.count(PrintQueueItem.id)))
                    queue_enabled = int(queue_res.scalar() or 0) > 0
            except Exception as e:
                logger.debug("Telemetry DB aggregation partial error: %s", e)

        return {
            "device_id": get_device_id(),
            "os_type": os_type,
            "arch": arch,
            "is_raspberry_pi": is_pi,
            "install_method": install_method,
            "core_version": APP_VERSION,
            "pro_version": pro_meta["pro_version"],
            "plan": pro_meta["plan"],
            "ui_language": ui_language,
            "timezone_name": _detect_timezone(),
            "printer_count": printer_count,
            "active_printers_7d": active_printers_7d,
            "printer_models": printer_models,
            "ams_count": self._count_live_ams(),
            "prints_7d": prints_7d,
            "print_hours_7d": print_hours_7d,
            "skip_objects_used_7d": self.get_skip_objects_used_7d(),
            "smart_plug_count": smart_plug_count,
            "swap_kit_count": pro_meta["swap_kit_count"],
            "ai_assistant_count": pro_meta["ai_assistant_count"],
            "queue_enabled": queue_enabled,
            "spoolman_enabled": spoolman_enabled,
        }

    async def send_heartbeat(self) -> bool:
        """Send one anonymous heartbeat if telemetry is enabled. Never raises."""
        try:
            if not await self.is_enabled():
                logger.debug("Anonymous telemetry disabled; skipping heartbeat.")
                return False

            payload = await self.collect_payload()
            async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                res = await client.post(HEARTBEAT_ENDPOINT, json=payload)
                if res.status_code == 200:
                    logger.debug("Anonymous telemetry heartbeat sent successfully.")
                    return True
                logger.debug("Telemetry heartbeat returned HTTP %s", res.status_code)
        except Exception as e:
            logger.debug("Telemetry heartbeat skipped (offline/unreachable): %s", e)
        return False

    async def _loop(self) -> None:
        try:
            await asyncio.sleep(INITIAL_DELAY_SECONDS)
            while True:
                await self.send_heartbeat()
                await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            return

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())
        logger.info("Privacy-first anonymous telemetry scheduler started (opt-out supported).")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None


telemetry_service = TelemetryService()
