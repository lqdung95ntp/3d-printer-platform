"""Automated Safe Update Service for Bee Printer Platform.

Checks on a daily schedule (configured in Settings, default 03:00) whether a new release
is available. When an update is detected, it enters a graceful verification loop:
- Verifies that no backend workloads or transmissions are currently in progress:
  * File uploads to printers (BackgroundDispatchService)
  * Print queue dispatching (PrintQueueItem.dispatching_at)
  * Printers in active pre-print preparation or plate swap (client.is_swapping_pei)
  * System backups (Local and GitHub backup services)
- If the backend is busy, waits 30 seconds (configurable) and re-checks.
- If the system remains continuously busy for 15 minutes (configurable timeout),
  it postpones the update attempt to the next calendar day without interrupting users.
- When the system is verified idle, triggers the upgrade (via the updater sidecar or git updater).
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import time
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core import database as _database
from backend.app.core.config import APP_VERSION, settings as app_settings
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings

logger = logging.getLogger(__name__)

AUTO_UPDATE_ENABLED_KEY = "auto_update_enabled"
AUTO_UPDATE_TIME_KEY = "auto_update_time"
AUTO_UPDATE_RETRY_DELAY_KEY = "auto_update_retry_delay"
AUTO_UPDATE_TIMEOUT_KEY = "auto_update_timeout_minutes"

DEFAULT_UPDATE_TIME = "03:00"
DEFAULT_RETRY_DELAY = 30
DEFAULT_TIMEOUT_MINUTES = 15


class AutoUpdateService:
    def __init__(self):
        self._scheduler_task: asyncio.Task | None = None
        self._is_checking: bool = False
        self._current_phase: str = "idle"  # idle, checking, waiting_idle, updating, postponed
        self._last_checked_date: str | None = None
        self._last_status_message: str | None = None
        self._last_run_timestamp: float | None = None
        self._stop_event = asyncio.Event()

    def start_scheduler(self):
        """Start the background auto-update schedule loop."""
        if self._scheduler_task and not self._scheduler_task.done():
            return
        self._stop_event.clear()
        self._scheduler_task = asyncio.create_task(
            self._scheduler_loop(), name="bee-auto-update-scheduler"
        )
        logger.info("Auto-update scheduler background worker started")

    def stop_scheduler(self):
        """Stop the background auto-update schedule loop."""
        self._stop_event.set()
        if self._scheduler_task:
            self._scheduler_task.cancel()
            self._scheduler_task = None
        logger.info("Auto-update scheduler background worker stopped")

    async def get_service_status(self, db: AsyncSession | None = None) -> dict[str, Any]:
        """Return the current auto-update state and whether backend is currently busy."""
        busy, busy_reason = await self.is_system_busy(db)
        return {
            "current_phase": self._current_phase,
            "is_busy": busy,
            "busy_reason": busy_reason if busy else None,
            "last_checked_date": self._last_checked_date,
            "last_status_message": self._last_status_message,
            "last_run_timestamp": self._last_run_timestamp,
        }

    async def is_system_busy(self, db: AsyncSession | None = None) -> tuple[bool, str]:
        """Verify whether any critical background tasks are active.

        Returns (is_busy: bool, reason: str).
        """
        # 1. Background Dispatch Service (file uploads & printer dispatches)
        try:
            from backend.app.services.background_dispatch import background_dispatch

            if (
                len(background_dispatch._active_jobs) > 0
                or len(background_dispatch._running_tasks) > 0
                or len(background_dispatch._queued_jobs) > 0
            ):
                return True, "File dispatch / upload to printer in progress"
        except Exception as e:
            logger.debug("Error checking background dispatch status: %s", e)

        # 2. Database PrintQueueItem actively dispatching (FTP upload)
        try:
            if db is not None:
                query = select(func.count(PrintQueueItem.id)).where(
                    PrintQueueItem.dispatching_at.is_not(None)
                )
                result = await db.execute(query)
                dispatching_count = result.scalar() or 0
                if dispatching_count > 0:
                    return True, f"{dispatching_count} print job(s) actively dispatching/uploading"
            else:
                async with _database.async_session() as session:
                    query = select(func.count(PrintQueueItem.id)).where(
                        PrintQueueItem.dispatching_at.is_not(None)
                    )
                    result = await session.execute(query)
                    dispatching_count = result.scalar() or 0
                    if dispatching_count > 0:
                        return True, f"{dispatching_count} print job(s) actively dispatching/uploading"
        except Exception as e:
            logger.debug("Error checking queue dispatching status: %s", e)

        # 3. Active backups
        try:
            from backend.app.services.local_backup import local_backup_service
            if getattr(local_backup_service, "_running", False):
                return True, "Local backup is currently in progress"
        except Exception:
            pass

        try:
            from backend.app.services.github_backup import github_backup_service
            if getattr(github_backup_service, "_running_backup", False):
                return True, "GitHub backup is currently in progress"
        except Exception:
            pass

        # 4. Printers in active plate-swap or pre-print preparation
        try:
            from backend.app.services.printer_manager import printer_manager
            for printer_id, client in getattr(printer_manager, "_clients", {}).items():
                if getattr(client, "is_swapping_pei", False):
                    return True, f"Printer #{printer_id} is executing Auto Swap PEI plate clearing"
                state = getattr(client, "state", None)
                if state and getattr(state, "state", None) in ("PREPARE", "STARTING"):
                    return True, f"Printer #{printer_id} is in preparation/starting phase"
        except Exception as e:
            logger.debug("Error checking printer statuses: %s", e)

        return False, "System is idle"

    async def _get_auto_update_settings(self, db: AsyncSession) -> dict[str, Any]:
        """Fetch auto-update settings from database."""
        result = await db.execute(
            select(Settings).where(
                Settings.key.in_([
                    AUTO_UPDATE_ENABLED_KEY,
                    AUTO_UPDATE_TIME_KEY,
                    AUTO_UPDATE_RETRY_DELAY_KEY,
                    AUTO_UPDATE_TIMEOUT_KEY,
                ])
            )
        )
        settings_map = {s.key: s.value for s in result.scalars().all()}
        enabled = settings_map.get(AUTO_UPDATE_ENABLED_KEY, "true").lower() == "true"
        update_time = settings_map.get(AUTO_UPDATE_TIME_KEY, DEFAULT_UPDATE_TIME)
        try:
            retry_delay = int(settings_map.get(AUTO_UPDATE_RETRY_DELAY_KEY, DEFAULT_RETRY_DELAY))
        except ValueError:
            retry_delay = DEFAULT_RETRY_DELAY
        try:
            timeout_minutes = int(settings_map.get(AUTO_UPDATE_TIMEOUT_KEY, DEFAULT_TIMEOUT_MINUTES))
        except ValueError:
            timeout_minutes = DEFAULT_TIMEOUT_MINUTES

        return {
            "enabled": enabled,
            "time": update_time,
            "retry_delay": max(5, retry_delay),
            "timeout_minutes": max(1, timeout_minutes),
        }

    async def run_safe_update_flow(
        self,
        db: AsyncSession,
        target_ref: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run the safe update sequence with retry delay and timeout.

        If force=True, ignores the enabled/time schedule check (e.g. triggered manually).
        """
        if self._is_checking:
            return {"status": "in_progress", "message": "Another update flow is already running"}

        self._is_checking = True
        self._current_phase = "checking"
        today_str = datetime.now().strftime("%Y-%m-%d")

        try:
            cfg = await self._get_auto_update_settings(db)
            retry_delay = cfg["retry_delay"]
            timeout_minutes = cfg["timeout_minutes"]
            timeout_seconds = timeout_minutes * 60

            # 1. Discover target release if not provided
            from backend.app.api.routes.updates import _discover_target_release, is_newer_version

            if not target_ref:
                target_ref = await _discover_target_release(db)

            if not target_ref:
                self._current_phase = "idle"
                self._last_status_message = "No update target found"
                return {"status": "up_to_date", "message": "No new release available"}

            latest_version = target_ref.lstrip("v")
            if not force and not is_newer_version(latest_version, APP_VERSION):
                self._current_phase = "idle"
                self._last_status_message = (
                    f"Already up to date (current: {APP_VERSION}, latest: {latest_version})"
                )
                return {"status": "up_to_date", "message": self._last_status_message}

            logger.info(
                "[AutoUpdate] Target release %s detected. Initiating safe verification (timeout: %dm, retry: %ds)...",
                target_ref,
                timeout_minutes,
                retry_delay,
            )

            # 2. Safe check loop
            self._current_phase = "waiting_idle"
            start_mono = time.monotonic()

            while True:
                busy, reason = await self.is_system_busy(db)
                if not busy:
                    logger.info("[AutoUpdate] System verified 100% idle. Triggering platform upgrade...")
                    self._current_phase = "updating"
                    self._last_status_message = f"System idle. Applying update to {target_ref}."
                    self._last_run_timestamp = time.time()
                    self._last_checked_date = today_str

                    # Execute upgrade
                    result = await self._trigger_update_execution(db, target_ref)
                    return {"status": "updating", "target": target_ref, "result": result}

                elapsed = time.monotonic() - start_mono
                if elapsed >= timeout_seconds:
                    logger.warning(
                        "[AutoUpdate] System remained busy (%s) for %d minutes. Deferring update to tomorrow.",
                        reason,
                        timeout_minutes,
                    )
                    self._current_phase = "postponed"
                    self._last_status_message = (
                        f"Postponed: system was busy ({reason}) throughout the {timeout_minutes}m window."
                    )
                    self._last_checked_date = today_str
                    return {
                        "status": "postponed",
                        "reason": reason,
                        "message": self._last_status_message,
                    }

                logger.info(
                    "[AutoUpdate] Backend busy (%s). Waiting %ds before re-checking (elapsed: %ds/%ds)...",
                    reason,
                    retry_delay,
                    int(elapsed),
                    timeout_seconds,
                )
                self._last_status_message = (
                    f"Waiting for tasks to finish ({reason}). Retrying in {retry_delay}s."
                )

                # Wait for retry delay or until cancelled
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=retry_delay)
                    self._current_phase = "idle"
                    return {"status": "cancelled", "message": "Auto-update service stopped"}
                except asyncio.TimeoutError:
                    pass

        finally:
            self._is_checking = False
            if self._current_phase not in ("updating", "postponed"):
                self._current_phase = "idle"

    async def _trigger_update_execution(self, db: AsyncSession, target_ref: str) -> dict[str, Any]:
        """Trigger the update through Watchtower, Docker Sidecar, or git updater."""
        from backend.app.api.routes.updates import (
            _is_docker_environment,
            _is_termux_environment,
            _perform_update,
            _resolve_self_update_backend,
            trigger_watchtower_update,
        )

        mode, backend_url, backend_token = _resolve_self_update_backend()
        if app_settings.self_update_enabled and backend_url and backend_token:
            if mode == "watchtower":
                return await trigger_watchtower_update(backend_url, backend_token)

            headers = {"Authorization": f"Bearer {backend_token}"}
            payload = {"target_image": f"ghcr.io/lqdung95ntp/bee-core:{target_ref}"}
            async with httpx.AsyncClient() as client:
                res = await client.post(
                    f"{backend_url.rstrip('/')}/update",
                    headers=headers,
                    json=payload,
                    timeout=5.0,
                )
                res.raise_for_status()
                return res.json()
        else:
            # Fallback to local git update if bare-metal
            if _is_termux_environment():
                logger.warning(
                    "[AutoUpdate] Running on Android (Termux) without Termux self-updater sidecar configured. "
                    "Run 'bee update' in Termux or re-run install-android.sh to enable 1-click updates."
                )
                return {"message": "Termux updater backend not configured"}
            if not _is_docker_environment():
                asyncio.create_task(_perform_update(target_ref))
                return {"message": "Local git update started"}
            else:
                logger.warning(
                    "[AutoUpdate] Running in Docker but no self-update backend (Watchtower or updater sidecar) is configured. "
                    "Cannot automatically execute docker compose recreate."
                )
                return {"message": "Docker updater backend not configured"}

    async def _scheduler_loop(self):
        """Scheduler loop running once per minute to check if scheduled time arrived."""
        logger.info("Auto-update scheduler loop active")
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(45)

                now = datetime.now()
                today_str = now.strftime("%Y-%m-%d")
                current_hh_mm = now.strftime("%H:%M")

                if self._last_checked_date == today_str:
                    continue

                async with _database.async_session() as db:
                    cfg = await self._get_auto_update_settings(db)
                    if not cfg["enabled"]:
                        continue

                    target_time = cfg["time"]  # e.g. "03:00"
                    if current_hh_mm == target_time:
                        logger.info(
                            "[AutoUpdate] Scheduled time %s reached. Running safe auto-update check...",
                            current_hh_mm,
                        )
                        await self.run_safe_update_flow(db)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("[AutoUpdate] Error in scheduler loop: %s", e, exc_info=True)
                await asyncio.sleep(60)


auto_update_service = AutoUpdateService()
