"""OctoEverywhere Gadget AI print-failure detection service (#3169, #3428).

Interacts with OctoEverywhere's cloud-based Gadget API using a free API key.
Uploads active print camera frames, monitors failure status, and triggers
configured actions (notify, pause, pause_and_off) across all printer models
(Bambu Lab, Klipper, Prusa, Elegoo, Snapmaker).
"""

import asyncio
from collections import deque
from datetime import datetime, timezone
import json
import logging
from typing import Any

import httpx
from sqlalchemy import select

from backend.app.core.database import async_session
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings

logger = logging.getLogger(__name__)

HISTORY_MAX = 50
GADGET_API_BASE = "https://gadget-pv1-oeapi.octoeverywhere.com/api/gadget/v1"
SNAPSHOT_CAPTURE_TIMEOUT = 20  # seconds


class OctoEverywhereDetectionService:
    """Singleton service that polls OctoEverywhere Gadget API for failure detection."""

    def __init__(self):
        self._task: asyncio.Task | None = None
        # printer_id -> contextId string
        self._contexts: dict[int, str] = {}
        # printer_id -> active task/subtask name
        self._state_keys: dict[int, str] = {}
        # printer_id -> whether action has fired for current print
        self._action_fired: dict[int, bool] = {}
        # printer_id -> last status dict
        self._last_status: dict[int, dict[str, Any]] = {}
        # Global history log
        self._history: deque = deque(maxlen=HISTORY_MAX)
        self._last_error: str | None = None

    async def start(self):
        """Start the background polling task."""
        if self._task is not None:
            return
        logger.info("Starting OctoEverywhere detection service")
        self._task = asyncio.create_task(self._loop())

    def stop(self):
        """Stop the background polling task."""
        if self._task:
            self._task.cancel()
            self._task = None
            logger.info("Stopped OctoEverywhere detection service")

    async def _load_settings(self) -> dict[str, Any]:
        """Load OctoEverywhere configuration from settings table."""
        keys = [
            "ai_detection_provider",
            "octoeverywhere_api_key",
            "octoeverywhere_confidence",
            "octoeverywhere_action",
            "octoeverywhere_interval",
            "obico_enabled",
            "obico_enabled_printers",
        ]
        async with async_session() as db:
            result = await db.execute(select(Settings).where(Settings.key.in_(keys)))
            rows = {r.key: r.value for r in result.scalars().all()}

        enabled_printers_raw = rows.get("obico_enabled_printers", "")
        if enabled_printers_raw:
            try:
                enabled_printers = set(json.loads(enabled_printers_raw))
            except json.JSONDecodeError:
                enabled_printers = set()
        else:
            enabled_printers = None

        provider = rows.get("ai_detection_provider", "obico")
        obico_on = rows.get("obico_enabled", "false").lower() == "true"
        # Enabled if AI detection is active and OctoEverywhere is chosen
        is_enabled = obico_on and provider == "octoeverywhere"

        return {
            "enabled": is_enabled,
            "api_key": (rows.get("octoeverywhere_api_key") or "").strip(),
            "confidence": rows.get("octoeverywhere_confidence", "medium"),
            "action": rows.get("octoeverywhere_action", "notify"),
            "poll_interval": int(rows.get("octoeverywhere_interval", "15")),
            "enabled_printers": enabled_printers,
        }

    async def _loop(self):
        """Main detection loop running periodically."""
        while True:
            try:
                settings = await self._load_settings()
                interval = max(5, settings.get("poll_interval", 15))
                if not settings["enabled"] or not settings["api_key"]:
                    await asyncio.sleep(interval)
                    continue

                await self._poll_once(settings)
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("OctoEverywhere detection loop error: %s", e)
                self._last_error = str(e) or type(e).__name__
                await asyncio.sleep(30)

    async def _poll_once(self, settings: dict[str, Any]):
        """Inspect running printers."""
        from backend.app.services.printer_manager import printer_manager

        statuses = printer_manager.get_all_statuses()
        for printer_id, status in list(statuses.items()):
            if settings["enabled_printers"] is not None and printer_id not in settings["enabled_printers"]:
                continue
            if not printer_manager.is_connected(printer_id):
                continue
            if not status or getattr(status, "state", None) != "RUNNING":
                # Clear context when print is finished or stopped
                self._contexts.pop(printer_id, None)
                self._state_keys.pop(printer_id, None)
                self._action_fired.pop(printer_id, None)
                continue

            await self._check_printer(printer_id, status, settings)

    async def _capture_frame(self, printer_id: int) -> bytes | None:
        """Capture one camera frame from the printer (Bambu or multi-vendor)."""
        from backend.app.services.camera import capture_camera_frame_bytes
        from backend.app.services.external_camera import capture_frame as capture_external_frame
        from backend.app.api.routes.camera import is_stream_active, try_get_active_buffered_frame

        async with async_session() as db:
            printer = await db.get(Printer, printer_id)
        if printer is None:
            return None

        if printer.external_camera_enabled and printer.external_camera_url:
            return await capture_external_frame(
                printer.external_camera_url,
                printer.external_camera_type,
                timeout=SNAPSHOT_CAPTURE_TIMEOUT,
                snapshot_url=printer.external_camera_snapshot_url,
            )

        if is_stream_active(printer_id):
            buffered = try_get_active_buffered_frame(printer_id)
            if buffered:
                return buffered

        return await capture_camera_frame_bytes(
            ip_address=printer.ip_address,
            access_code=printer.access_code,
            model=printer.model,
            timeout=SNAPSHOT_CAPTURE_TIMEOUT,
        )

    async def _get_or_create_context(self, printer_id: int, api_key: str) -> str | None:
        """Retrieve existing contextId or create a new one for current print."""
        if printer_id in self._contexts:
            return self._contexts[printer_id]

        url = f"{GADGET_API_BASE}/createcontext"
        headers = {"X-API-Key": api_key, "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(url, headers=headers, json={})
                if res.status_code == 200:
                    data = res.json()
                    context_id = data.get("contextId") or data.get("context_id") or data.get("id")
                    if context_id:
                        self._contexts[printer_id] = str(context_id)
                        return self._contexts[printer_id]
                logger.warning("OctoEverywhere createcontext failed: HTTP %s: %s", res.status_code, res.text[:200])
        except Exception as e:
            logger.warning("OctoEverywhere createcontext error: %s", e)
        return None

    async def _check_printer(self, printer_id: int, status: Any, settings: dict[str, Any]):
        """Inspect snapshot via Gadget API."""
        task_name = getattr(status, "task_name", None) or getattr(status, "subtask_name", "") or ""
        key = f"{task_name}"
        if self._state_keys.get(printer_id) != key:
            self._contexts.pop(printer_id, None)
            self._state_keys[printer_id] = key
            self._action_fired[printer_id] = False

        frame = await self._capture_frame(printer_id)
        if not frame:
            return

        api_key = settings["api_key"]
        context_id = await self._get_or_create_context(printer_id, api_key)
        if not context_id:
            return

        process_url = f"{GADGET_API_BASE}/process"
        headers = {"X-API-Key": api_key}
        files = {
            "image": ("snapshot.jpg", frame, "image/jpeg"),
        }
        data = {
            "contextId": context_id,
            "confidence": settings.get("confidence", "medium"),
        }

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(process_url, headers=headers, data=data, files=files)
                if resp.status_code != 200:
                    logger.warning("OctoEverywhere process error HTTP %s: %s", resp.status_code, resp.text[:200])
                    return
                result = resp.json()

            has_failure = result.get("hasFailure", False)
            suggested_action = (result.get("suggestedAction") or "None").lower()
            confidence_score = float(result.get("confidence", 0.0))
            reason = result.get("reason", "Print anomaly detected")

            self._last_status[printer_id] = {
                "has_failure": has_failure,
                "suggested_action": suggested_action,
                "confidence": confidence_score,
                "reason": reason,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

            self._history.appendleft({
                "printer_id": printer_id,
                "task_name": task_name,
                "has_failure": has_failure,
                "action": suggested_action,
                "score": confidence_score,
                "reason": reason,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

            if has_failure or suggested_action in ("warning", "pause"):
                await self._trigger_action(printer_id, status, settings, reason, suggested_action)

        except Exception as e:
            logger.warning("OctoEverywhere inspection failed for printer %s: %s", printer_id, e)

    async def _trigger_action(
        self,
        printer_id: int,
        status: Any,
        settings: dict[str, Any],
        reason: str,
        suggested_action: str,
    ):
        """Execute failure mitigation action."""
        if self._action_fired.get(printer_id, False):
            return
        self._action_fired[printer_id] = True

        action = settings.get("action", "notify")
        raw_name = getattr(status, "task_name", None) or getattr(status, "subtask_name", None) or ""
        task_name = str(raw_name) if isinstance(raw_name, str) else ""
        confidence = float(self._last_status.get(printer_id, {}).get("confidence", 0.9))

        logger.warning(
            "OctoEverywhere detected failure on printer %s (action=%s, suggestion=%s): %s",
            printer_id,
            action,
            suggested_action,
            reason,
        )

        from backend.app.services.obico_actions import execute_action
        try:
            await execute_action(printer_id, action, task_name, confidence)
        except Exception as e:
            logger.error("Failed to execute OctoEverywhere failure action: %s", e)

    async def test_key(self, api_key: str) -> dict[str, Any]:
        """Test Gadget API key validity."""
        if not api_key:
            return {"ok": False, "error": "API key is required"}
        url = f"{GADGET_API_BASE}/createcontext"
        headers = {"X-API-Key": api_key, "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                res = await client.post(url, headers=headers, json={})
                if res.status_code == 200:
                    return {"ok": True, "message": "OctoEverywhere API key is valid"}
                elif res.status_code in (401, 403):
                    return {"ok": False, "error": "Invalid OctoEverywhere API key"}
                else:
                    return {"ok": False, "error": f"HTTP {res.status_code}: {res.text[:200]}"}
        except Exception as e:
            return {"ok": False, "error": f"Connection error: {e}"}

    def get_status(self) -> dict[str, Any]:
        """Return runtime status for UI."""
        return {
            "is_running": self._task is not None and not self._task.done(),
            "per_printer": self._last_status,
            "recent_events": list(self._history),
            "last_error": self._last_error,
        }


octoeverywhere_detection_service = OctoEverywhereDetectionService()
