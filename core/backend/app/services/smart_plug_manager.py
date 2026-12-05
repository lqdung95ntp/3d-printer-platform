"""Manager for smart plug automation and delayed turn-off."""

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.services.homeassistant import homeassistant_service
from backend.app.services.printer_manager import printer_manager
from backend.app.services.rest_smart_plug import rest_smart_plug_service
from backend.app.services.tasmota import tasmota_service

if TYPE_CHECKING:
    from backend.app.models.smart_plug import SmartPlug

logger = logging.getLogger(__name__)

# Background polling & in-memory status cache settings
STATUS_POLL_INTERVAL = 10.0  # Seconds between background polls
STATUS_CACHE_TTL = 25.0  # Max age for cached status served to UI
DB_STATE_SYNC_INTERVAL = 60.0  # Min seconds between DB last_checked writes when state is unchanged
STATUS_POLL_CONCURRENCY = 10  # Max concurrent device HTTP polls


@dataclass
class CachedPlugStatus:
    """In-memory cached status for a smart plug."""

    status: dict[str, Any]
    updated_at: float  # time.monotonic()
    fingerprint: tuple[Any, ...]


class SmartPlugManager:
    """Manages smart plug automation, status caching, and delayed turn-off."""

    def __init__(self):
        self._pending_off: dict[int, asyncio.Task] = {}  # plug_id -> task
        self._loop: asyncio.AbstractEventLoop | None = None
        self._scheduler_task: asyncio.Task | None = None
        self._snapshot_task: asyncio.Task | None = None
        self._status_poll_task: asyncio.Task | None = None
        self._refresh_tasks: dict[int, asyncio.Task] = {}  # plug_id -> ad-hoc refresh task
        self._status_cache: dict[int, CachedPlugStatus] = {}  # plug_id -> cached status
        self._last_schedule_check: dict[int, str] = {}  # plug_id -> "HH:MM" last executed

    @staticmethod
    def _plug_fingerprint(plug: "SmartPlug") -> tuple[Any, ...]:
        """Return a config fingerprint so cache invalidates if plug settings or ID reuse change."""
        return (
            plug.plug_type,
            plug.ip_address,
            plug.ha_entity_id,
            plug.ha_power_entity,
            plug.ha_energy_today_entity,
            plug.ha_energy_total_entity,
            plug.rest_status_url,
            plug.rest_power_url,
            plug.rest_energy_url,
        )

    def get_cached_status(self, plug: "SmartPlug", max_age: float = STATUS_CACHE_TTL) -> dict[str, Any] | None:
        """Return cached status dict for a plug if fresh and matching its current config."""
        entry = self._status_cache.get(plug.id)
        if entry is None:
            return None
        if entry.fingerprint != self._plug_fingerprint(plug):
            self._status_cache.pop(plug.id, None)
            return None
        if (time.monotonic() - entry.updated_at) > max_age:
            return None
        return entry.status

    def set_cached_status(self, plug: "SmartPlug", status: dict[str, Any]) -> None:
        """Store a plug's status in the in-memory cache."""
        self._status_cache[plug.id] = CachedPlugStatus(
            status=status,
            updated_at=time.monotonic(),
            fingerprint=self._plug_fingerprint(plug),
        )

    def update_cached_state(self, plug: "SmartPlug", state: str | None) -> None:
        """Immediately update cached ON/OFF state after a control action (or invalidate on toggle)."""
        if state is None:
            self._status_cache.pop(plug.id, None)
            return
        entry = self._status_cache.get(plug.id)
        if entry is not None and entry.fingerprint == self._plug_fingerprint(plug):
            updated = dict(entry.status)
            updated["state"] = state
            updated["reachable"] = True
            if state == "OFF" and isinstance(updated.get("energy"), dict):
                energy = dict(updated["energy"])
                if energy.get("power") is not None:
                    energy["power"] = 0.0
                updated["energy"] = energy
            entry.status = updated
            entry.updated_at = time.monotonic()
        else:
            self.set_cached_status(
                plug,
                {
                    "state": state,
                    "reachable": True,
                    "device_name": None,
                    "energy": None,
                },
            )

    def invalidate_status_cache(self, plug_id: int | None = None) -> None:
        """Invalidate cached status for one plug or all plugs."""
        if plug_id is None:
            self._status_cache.clear()
        else:
            self._status_cache.pop(plug_id, None)

    def schedule_status_refresh(self, plug_id: int, delay: float = 0.0) -> None:
        """Schedule a non-blocking background refresh for a single plug."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        existing = self._refresh_tasks.get(plug_id)
        if existing and not existing.done():
            existing.cancel()

        async def _run():
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                await self.poll_plugs_by_ids([plug_id])
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.debug("Background refresh failed for plug %s: %s", plug_id, e)
            finally:
                if self._refresh_tasks.get(plug_id) is asyncio.current_task():
                    self._refresh_tasks.pop(plug_id, None)

        self._refresh_tasks[plug_id] = loop.create_task(_run())

    async def get_service_for_plug(self, plug: "SmartPlug", db: AsyncSession | None = None):
        """Get the appropriate service for the plug type.

        For HA plugs, configures the service with current settings from DB.
        """
        if plug.plug_type == "homeassistant":
            # Configure HA service with current settings
            await self._configure_ha_service(db)
            return homeassistant_service
        if plug.plug_type == "rest":
            return rest_smart_plug_service
        return tasmota_service

    async def _configure_ha_service(self, db: AsyncSession | None = None):
        """Configure the HA service with URL and token from settings."""
        from backend.app.api.routes.settings import get_homeassistant_settings

        try:
            if db:
                # Use provided session
                ha_settings = await get_homeassistant_settings(db)
            else:
                # Create new session
                from backend.app.core.database import async_session

                async with async_session() as session:
                    ha_settings = await get_homeassistant_settings(session)

            homeassistant_service.configure(ha_settings["ha_url"], ha_settings["ha_token"])
        except Exception as e:
            logger.warning("Failed to configure HA service: %s", e)

    def set_event_loop(self, loop: asyncio.AbstractEventLoop):
        """Set the event loop for async operations."""
        self._loop = loop

    def start_scheduler(self):
        """Start the background scheduler for time-based plug control."""
        if self._scheduler_task is None:
            self._scheduler_task = asyncio.create_task(self._schedule_loop())
            logger.info("Smart plug scheduler started")
        if self._snapshot_task is None:
            self._snapshot_task = asyncio.create_task(self._snapshot_loop())
            logger.info("Smart plug energy snapshot loop started")
        if self._status_poll_task is None:
            self._status_poll_task = asyncio.create_task(self._status_poll_loop())
            logger.info("Smart plug status polling loop started")

    def stop_scheduler(self):
        """Stop the background scheduler."""
        if self._scheduler_task:
            self._scheduler_task.cancel()
            self._scheduler_task = None
            logger.info("Smart plug scheduler stopped")
        if self._snapshot_task:
            self._snapshot_task.cancel()
            self._snapshot_task = None
            logger.info("Smart plug energy snapshot loop stopped")
        if self._status_poll_task:
            self._status_poll_task.cancel()
            self._status_poll_task = None
            logger.info("Smart plug status polling loop stopped")
        for task in list(self._refresh_tasks.values()):
            task.cancel()
        self._refresh_tasks.clear()

    async def _status_poll_loop(self):
        """Background loop that polls all enabled smart plugs concurrently.

        Populates the in-memory status cache so page refreshes and API status
        reads return immediately instead of waiting for live device HTTP calls.
        """
        await asyncio.sleep(2)
        while True:
            try:
                await self.poll_all_plugs()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Error in smart plug status poll loop: %s", e)
            await asyncio.sleep(STATUS_POLL_INTERVAL)

    async def poll_all_plugs(self) -> None:
        """Poll all enabled smart plugs concurrently and update the status cache."""
        from backend.app.core.database import async_session
        from backend.app.models.smart_plug import SmartPlug

        async with async_session() as db:
            result = await db.execute(select(SmartPlug).where(SmartPlug.enabled.is_(True)))
            plugs = list(result.scalars().all())
            if not plugs:
                return
            if any(p.plug_type == "homeassistant" for p in plugs):
                await self._configure_ha_service(db)
            db.expunge_all()

        await self._poll_plugs(plugs)

    async def poll_plugs_by_ids(self, plug_ids: list[int]) -> None:
        """Poll specific smart plugs concurrently and update the status cache."""
        if not plug_ids:
            return
        from backend.app.core.database import async_session
        from backend.app.models.smart_plug import SmartPlug

        async with async_session() as db:
            result = await db.execute(select(SmartPlug).where(SmartPlug.id.in_(plug_ids)))
            plugs = list(result.scalars().all())
            if not plugs:
                return
            if any(p.plug_type == "homeassistant" for p in plugs):
                await self._configure_ha_service(db)
            db.expunge_all()

        await self._poll_plugs(plugs)

    async def _poll_single_plug(self, plug: "SmartPlug", semaphore: asyncio.Semaphore) -> tuple[int, dict[str, Any]] | None:
        """Poll a single plug over the network (or MQTT memory) and update cache."""
        async with semaphore:
            try:
                if plug.plug_type == "mqtt":
                    from backend.app.services.mqtt_relay import mqtt_relay

                    data = mqtt_relay.smart_plug_service.get_plug_data(plug.id)
                    is_reachable = mqtt_relay.smart_plug_service.is_reachable(plug.id)
                    if data:
                        energy_dict = None
                        if data.power is not None or data.energy is not None:
                            energy_dict = {
                                "power": data.power,
                                "today": data.energy,
                            }
                        status_dict: dict[str, Any] = {
                            "state": data.state,
                            "reachable": is_reachable,
                            "device_name": None,
                            "energy": energy_dict,
                        }
                    else:
                        status_dict = {
                            "state": None,
                            "reachable": False,
                            "device_name": None,
                            "energy": None,
                        }
                    self.set_cached_status(plug, status_dict)
                    return plug.id, status_dict

                if plug.plug_type == "homeassistant":
                    service = homeassistant_service
                elif plug.plug_type == "rest":
                    service = rest_smart_plug_service
                else:
                    service = tasmota_service

                status = await service.get_status(plug)
                energy_dict = None
                if status.get("reachable"):
                    energy = await service.get_energy(plug)
                    if energy:
                        energy_dict = energy

                status_dict = {
                    "state": status.get("state"),
                    "reachable": bool(status.get("reachable")),
                    "device_name": status.get("device_name"),
                    "energy": energy_dict,
                }
                self.set_cached_status(plug, status_dict)
                return plug.id, status_dict
            except Exception as e:
                logger.debug("Background poll failed for plug %s (%s): %s", plug.id, plug.name, e)
                return None

    async def _poll_plugs(self, plugs: list["SmartPlug"]) -> None:
        """Poll a batch of detached SmartPlug instances concurrently and persist changed state."""
        if not plugs:
            return

        semaphore = asyncio.Semaphore(STATUS_POLL_CONCURRENCY)
        results = await asyncio.gather(
            *(self._poll_single_plug(plug, semaphore) for plug in plugs),
            return_exceptions=True,
        )

        # Persist state changes / periodic last_checked + evaluate power alerts in one DB session
        now = datetime.now(timezone.utc)
        plug_by_id = {p.id: p for p in plugs}
        updates: dict[int, dict[str, Any]] = {}
        alert_checks: list[tuple[int, float]] = []

        for res in results:
            if isinstance(res, Exception) or res is None:
                continue
            plug_id, status_dict = res
            plug = plug_by_id.get(plug_id)
            if not plug:
                continue

            if status_dict.get("reachable"):
                state_changed = plug.last_state != status_dict.get("state")
                last_checked = plug.last_checked
                if last_checked is not None and last_checked.tzinfo is None:
                    last_checked = last_checked.replace(tzinfo=timezone.utc)
                stale_check = last_checked is None or (now - last_checked).total_seconds() >= DB_STATE_SYNC_INTERVAL
                if state_changed or stale_check:
                    updates[plug_id] = status_dict

            energy = status_dict.get("energy")
            if plug.power_alert_enabled and isinstance(energy, dict) and energy.get("power") is not None:
                alert_checks.append((plug_id, float(energy["power"])))

        if not updates and not alert_checks:
            return

        from backend.app.api.routes.smart_plugs import check_power_alerts
        from backend.app.core.database import async_session
        from backend.app.models.smart_plug import SmartPlug

        target_ids = list(set(updates.keys()) | {pid for pid, _ in alert_checks})
        try:
            async with async_session() as db:
                db_result = await db.execute(select(SmartPlug).where(SmartPlug.id.in_(target_ids)))
                db_plugs = {p.id: p for p in db_result.scalars().all()}

                dirty = False
                for plug_id, status_dict in updates.items():
                    db_plug = db_plugs.get(plug_id)
                    if db_plug is not None:
                        db_plug.last_state = status_dict.get("state")
                        db_plug.last_checked = now
                        dirty = True

                if dirty:
                    await db.commit()

                for plug_id, power_w in alert_checks:
                    db_plug = db_plugs.get(plug_id)
                    if db_plug is not None:
                        await check_power_alerts(db_plug, power_w, db)
        except Exception as e:
            logger.debug("Failed to persist polled smart plug states: %s", e)

    async def _schedule_loop(self):
        """Background loop that checks scheduled on/off times every minute."""
        while True:
            try:
                await self._check_schedules()
            except Exception as e:
                logger.error("Error in schedule check: %s", e)

            # Wait until the next minute
            await asyncio.sleep(60)

    async def _snapshot_loop(self):
        """Background loop that captures each plug's lifetime energy counter hourly.

        Powers date-range queries in "total consumption" energy mode (#941). Takes
        a snapshot shortly after startup so the first bucket isn't empty, then
        every hour.
        """
        # Short warm-up delay so other services finish booting; still gives us
        # an initial snapshot well before the first hour mark.
        await asyncio.sleep(30)
        while True:
            try:
                await self._capture_energy_snapshots()
            except Exception as e:
                logger.error("Error in energy snapshot capture: %s", e)
            await asyncio.sleep(3600)  # 1 hour

    async def _capture_energy_snapshots(self):
        """Capture one energy snapshot row per plug with a usable lifetime counter."""
        from datetime import timezone

        from backend.app.core.database import async_session
        from backend.app.models.smart_plug import SmartPlug
        from backend.app.models.smart_plug_energy_snapshot import SmartPlugEnergySnapshot

        async with async_session() as db:
            plugs_result = await db.execute(select(SmartPlug).where(SmartPlug.enabled.is_(True)))
            plugs = list(plugs_result.scalars().all())
            if not plugs:
                return

            now = datetime.now(timezone.utc)
            captured = 0
            for plug in plugs:
                # MQTT plugs only publish a "today" counter that resets at midnight —
                # they can never feed cumulative snapshots, so skip them outright to
                # avoid a noisy tasmota-service fallback attempt on an IP-less plug.
                if plug.plug_type == "mqtt":
                    continue
                try:
                    service = await self.get_service_for_plug(plug, db)
                    energy = await service.get_energy(plug)
                except Exception as e:
                    logger.debug("Snapshot: failed to read energy from plug %s: %s", plug.id, e)
                    continue
                if not energy:
                    continue
                lifetime = energy.get("total")
                if lifetime is None:
                    # MQTT / REST plugs that only expose "today" can't be used for
                    # cumulative snapshots — skip them.
                    continue
                db.add(
                    SmartPlugEnergySnapshot(
                        plug_id=plug.id,
                        recorded_at=now,
                        lifetime_kwh=float(lifetime),
                    )
                )
                captured += 1

            if captured:
                await db.commit()
                logger.info("Captured %d energy snapshot(s)", captured)

    async def _check_schedules(self):
        """Check all plugs for scheduled on/off times."""
        from backend.app.core.database import async_session
        from backend.app.models.smart_plug import SmartPlug

        current_time = datetime.now().strftime("%H:%M")

        async with async_session() as db:
            result = await db.execute(
                select(SmartPlug).where(
                    SmartPlug.enabled.is_(True),
                    SmartPlug.schedule_enabled.is_(True),
                )
            )
            plugs = result.scalars().all()

            for plug in plugs:
                service = await self.get_service_for_plug(plug, db)

                # Check if we should turn on
                if plug.schedule_on_time == current_time:
                    last_check = self._last_schedule_check.get(plug.id)
                    if last_check != f"on:{current_time}":
                        logger.info("Schedule: Turning on plug '%s' at %s", plug.name, current_time)
                        success = await service.turn_on(plug)
                        if success:
                            plug.last_state = "ON"
                            plug.last_checked = datetime.now(timezone.utc)
                            self._last_schedule_check[plug.id] = f"on:{current_time}"

                # Check if we should turn off
                if plug.schedule_off_time == current_time:
                    last_check = self._last_schedule_check.get(plug.id)
                    if last_check != f"off:{current_time}":
                        logger.info("Schedule: Turning off plug '%s' at %s", plug.name, current_time)
                        success = await service.turn_off(plug)
                        if success:
                            plug.last_state = "OFF"
                            plug.last_checked = datetime.now(timezone.utc)
                            self._last_schedule_check[plug.id] = f"off:{current_time}"
                            # Mark printer offline if linked
                            if plug.printer_id:
                                printer_manager.mark_printer_offline(plug.printer_id)

            await db.commit()

    async def _get_plugs_for_printer(self, printer_id: int, db: AsyncSession) -> list["SmartPlug"]:
        """Get all smart plugs linked to a printer for automation control."""
        from backend.app.models.smart_plug import SmartPlug

        result = await db.execute(select(SmartPlug).where(SmartPlug.printer_id == printer_id))
        return list(result.scalars().all())

    async def on_print_start(self, printer_id: int, db: AsyncSession):
        """Called when a print starts - turn on all plugs linked to this printer."""
        plugs = await self._get_plugs_for_printer(printer_id, db)

        if not plugs:
            return

        for plug in plugs:
            if not plug.enabled:
                logger.debug("Smart plug '%s' is disabled, skipping auto-on", plug.name)
                continue

            if not plug.auto_on:
                logger.debug("Smart plug '%s' auto_on is disabled", plug.name)
                continue

            # Cancel any pending off task
            self._cancel_pending_off(plug.id)

            # Turn on the plug
            logger.info("Print started on printer %s, turning on plug '%s'", printer_id, plug.name)
            try:
                service = await self.get_service_for_plug(plug, db)
                success = await service.turn_on(plug)

                if success:
                    plug.last_state = "ON"
                    plug.last_checked = datetime.now(timezone.utc)
                    plug.auto_off_executed = False  # Reset flag when turning on
            except Exception as e:
                logger.warning("Failed to turn on plug '%s' for printer %s: %s", plug.name, printer_id, e)

        await db.commit()

    async def on_print_complete(self, printer_id: int, status: str, db: AsyncSession):
        """Called when a print completes - schedule turn off for all plugs linked to this printer.

        Only triggers auto-off on successful completion (status='completed').
        Failed prints keep the printer powered on for user investigation.
        """
        # Only auto-off on successful completion, not on failures
        if status != "completed":
            logger.info(
                "Print on printer %s ended with status '%s', skipping auto-off to allow investigation",
                printer_id,
                status,
            )
            return

        plugs = await self._get_plugs_for_printer(printer_id, db)

        if not plugs:
            return

        for plug in plugs:
            if not plug.enabled:
                logger.debug("Smart plug '%s' is disabled, skipping auto-off", plug.name)
                continue

            if not plug.auto_off:
                logger.debug("Smart plug '%s' auto_off is disabled", plug.name)
                continue

            # Skip auto-off for HA script entities (scripts can only be triggered, not turned off)
            if plug.plug_type == "homeassistant" and plug.ha_entity_id and plug.ha_entity_id.startswith("script."):
                logger.debug("Smart plug '%s' is a HA script entity, skipping auto-off", plug.name)
                continue

            logger.info(
                "Print completed successfully on printer %s, scheduling turn-off for plug '%s'",
                printer_id,
                plug.name,
            )

            if plug.off_delay_mode == "time":
                self._schedule_delayed_off(plug, printer_id, plug.off_delay_minutes * 60)
            elif plug.off_delay_mode == "temperature":
                self._schedule_temp_based_off(plug, printer_id, plug.off_temp_threshold)

    async def on_drying_complete(self, printer_id: int, db: AsyncSession):
        """Schedule turn-off for plugs flagged ``auto_off_after_drying`` when
        an AMS drying cycle finishes on this printer (#1349).

        Mirrors :meth:`on_print_complete` but uses the drying-specific
        toggle and delay. Iterates every plug linked to the printer and
        fires only on the ones the user has opted-in via the per-plug
        toggle. Always uses the time-delay branch — temperature-based
        cooldown is about the printer's hotend, which isn't meaningful
        after a drying cycle (AMS chamber is the thing that's hot, and
        Printbuddy doesn't track its temperature).
        """
        plugs = await self._get_plugs_for_printer(printer_id, db)
        if not plugs:
            return

        for plug in plugs:
            if not plug.enabled:
                logger.debug("Smart plug '%s' is disabled, skipping drying auto-off", plug.name)
                continue

            if not plug.auto_off_after_drying:
                logger.debug("Smart plug '%s' auto_off_after_drying is disabled, skipping", plug.name)
                continue

            # HA script entities can only be triggered, not turned off — same
            # guard the print-finish path uses.
            if plug.plug_type == "homeassistant" and plug.ha_entity_id and plug.ha_entity_id.startswith("script."):
                logger.debug("Smart plug '%s' is a HA script entity, skipping drying auto-off", plug.name)
                continue

            logger.info(
                "Drying completed on printer %s, scheduling turn-off for plug '%s' in %d min",
                printer_id,
                plug.name,
                plug.off_delay_after_drying_minutes,
            )
            self._schedule_delayed_off(plug, printer_id, plug.off_delay_after_drying_minutes * 60)

    def _schedule_delayed_off(self, plug: "SmartPlug", printer_id: int, delay_seconds: int):
        """Schedule turn-off after delay."""
        # Cancel any existing task for this plug
        self._cancel_pending_off(plug.id)

        logger.info("Scheduling turn-off for plug '%s' in %s seconds", plug.name, delay_seconds)

        # Mark as pending in database (survives restarts)
        asyncio.create_task(self._mark_auto_off_pending(plug.id, True))

        task = asyncio.create_task(
            self._delayed_off(
                plug.id,
                plug.plug_type,
                plug.ip_address,
                plug.ha_entity_id,
                plug.username,
                plug.password,
                printer_id,
                delay_seconds,
                rest_off_url=plug.rest_off_url if plug.plug_type == "rest" else None,
                rest_off_body=plug.rest_off_body if plug.plug_type == "rest" else None,
                rest_method=plug.rest_method if plug.plug_type == "rest" else None,
                rest_headers=plug.rest_headers if plug.plug_type == "rest" else None,
            )
        )
        self._pending_off[plug.id] = task

    async def _delayed_off(
        self,
        plug_id: int,
        plug_type: str,
        ip_address: str | None,
        ha_entity_id: str | None,
        username: str | None,
        password: str | None,
        printer_id: int,
        delay_seconds: int,
        *,
        rest_off_url: str | None = None,
        rest_off_body: str | None = None,
        rest_method: str | None = None,
        rest_headers: str | None = None,
    ):
        """Wait and turn off."""
        try:
            await asyncio.sleep(delay_seconds)

            # Safety check: if printer has started printing again, is busy, or is heating, abort auto-off
            if printer_id:
                curr_status = printer_manager.get_status(printer_id)
                if curr_status:
                    if curr_status.state in ("RUNNING", "PREPARE", "SLICING", "PAUSE", "PRINTING", "BUSY"):
                        logger.info(
                            "Printer %s is active (%s), aborting scheduled auto-off for plug %s",
                            printer_id,
                            curr_status.state,
                            plug_id,
                        )
                        return
                    temps = getattr(curr_status, "temperatures", {}) or {}
                    if isinstance(temps, dict):
                        bed_target = temps.get("bed_target", 0) or 0
                        nozzle_target = temps.get("nozzle_target", 0) or 0
                        nozzle_2_target = temps.get("nozzle_2_target", 0) or 0
                        chamber_target = temps.get("chamber_target", 0) or 0
                        if (
                            bed_target > 30
                            or nozzle_target > 30
                            or nozzle_2_target > 30
                            or chamber_target > 30
                            or temps.get("bed_heating") is True
                            or temps.get("nozzle_heating") is True
                            or temps.get("nozzle_2_heating") is True
                            or temps.get("chamber_heating") is True
                        ):
                            logger.info(
                                "Printer %s is heating (bed_target=%s, nozzle_target=%s), aborting scheduled auto-off for plug %s",
                                printer_id,
                                bed_target,
                                nozzle_target,
                                plug_id,
                            )
                            return

            # Create a minimal plug-like object for the service
            class PlugInfo:
                def __init__(self):
                    self.plug_type = plug_type
                    self.ip_address = ip_address
                    self.ha_entity_id = ha_entity_id
                    self.username = username
                    self.password = password
                    self.name = f"plug_{plug_id}"
                    # REST fields
                    self.rest_off_url = rest_off_url
                    self.rest_off_body = rest_off_body
                    self.rest_method = rest_method
                    self.rest_headers = rest_headers

            plug_info = PlugInfo()
            service = await self.get_service_for_plug(plug_info)
            success = await service.turn_off(plug_info)
            logger.info("Turned off plug %s after time delay", plug_id)

            # Mark auto_off_executed in database and update printer status
            if success:
                await self._mark_auto_off_executed(plug_id)
                # Mark the printer as offline immediately
                printer_manager.mark_printer_offline(printer_id)

        except asyncio.CancelledError:
            logger.debug("Delayed turn-off cancelled for plug %s", plug_id)
        finally:
            self._pending_off.pop(plug_id, None)

    def _schedule_temp_based_off(self, plug: "SmartPlug", printer_id: int, temp_threshold: int):
        """Monitor temperature and turn off when below threshold."""
        # Cancel any existing task for this plug
        self._cancel_pending_off(plug.id)

        logger.info("Scheduling temperature-based turn-off for plug '%s' (threshold: %s°C)", plug.name, temp_threshold)

        # Mark as pending in database (survives restarts)
        asyncio.create_task(self._mark_auto_off_pending(plug.id, True))

        task = asyncio.create_task(
            self._temp_based_off(
                plug.id,
                plug.plug_type,
                plug.ip_address,
                plug.ha_entity_id,
                plug.username,
                plug.password,
                printer_id,
                temp_threshold,
                rest_off_url=plug.rest_off_url if plug.plug_type == "rest" else None,
                rest_off_body=plug.rest_off_body if plug.plug_type == "rest" else None,
                rest_method=plug.rest_method if plug.plug_type == "rest" else None,
                rest_headers=plug.rest_headers if plug.plug_type == "rest" else None,
            )
        )
        self._pending_off[plug.id] = task

    async def _temp_based_off(
        self,
        plug_id: int,
        plug_type: str,
        ip_address: str | None,
        ha_entity_id: str | None,
        username: str | None,
        password: str | None,
        printer_id: int,
        temp_threshold: int,
        *,
        rest_off_url: str | None = None,
        rest_off_body: str | None = None,
        rest_method: str | None = None,
        rest_headers: str | None = None,
    ):
        """Poll temperature until below threshold, then turn off.

        For dual-extruder printers (H2 series), checks both nozzles.
        """
        try:
            check_interval = 10  # seconds
            max_wait = 3600  # 1 hour max
            elapsed = 0

            while elapsed < max_wait:
                status = printer_manager.get_status(printer_id)

                if status:
                    if status.state in ("RUNNING", "PREPARE", "SLICING", "PAUSE", "PRINTING", "BUSY"):
                        logger.info(
                            "Printer %s became active (%s), aborting temp-based auto-off for plug %s",
                            printer_id,
                            status.state,
                            plug_id,
                        )
                        break

                    temps = status.temperatures or {}
                    # Check target temps: if printer is heating (e.g. bed heating for nozzle change), abort auto-off
                    bed_target = temps.get("bed_target", 0) or 0
                    nozzle_target = temps.get("nozzle_target", 0) or 0
                    nozzle_2_target = temps.get("nozzle_2_target", 0) or 0
                    chamber_target = temps.get("chamber_target", 0) or 0
                    if (
                        bed_target > 30
                        or nozzle_target > 30
                        or nozzle_2_target > 30
                        or chamber_target > 30
                        or temps.get("bed_heating") is True
                        or temps.get("nozzle_heating") is True
                        or temps.get("nozzle_2_heating") is True
                        or temps.get("chamber_heating") is True
                    ):
                        logger.info(
                            "Printer %s is actively heating (bed_target=%s, nozzle_target=%s), aborting temp-based auto-off for plug %s",
                            printer_id,
                            bed_target,
                            nozzle_target,
                            plug_id,
                        )
                        break

                    nozzle_temp = temps.get("nozzle", 999)
                    # Check second nozzle for dual-extruder printers (H2 series)
                    nozzle_2_temp = temps.get("nozzle_2")

                    # Get the maximum temperature across all nozzles
                    max_nozzle_temp = nozzle_temp
                    if nozzle_2_temp is not None:
                        max_nozzle_temp = max(nozzle_temp, nozzle_2_temp)
                        logger.info(
                            f"Temp check plug {plug_id}: nozzle1={nozzle_temp}°C, "
                            f"nozzle2={nozzle_2_temp}°C, max={max_nozzle_temp}°C, "
                            f"threshold={temp_threshold}°C"
                        )
                    else:
                        logger.info(
                            "Temp check plug %s: nozzle=%s°C, threshold=%s°C", plug_id, nozzle_temp, temp_threshold
                        )

                    if max_nozzle_temp < temp_threshold:
                        # All nozzles are below threshold, turn off
                        class PlugInfo:
                            def __init__(self):
                                self.plug_type = plug_type
                                self.ip_address = ip_address
                                self.ha_entity_id = ha_entity_id
                                self.username = username
                                self.password = password
                                self.name = f"plug_{plug_id}"
                                # REST fields
                                self.rest_off_url = rest_off_url
                                self.rest_off_body = rest_off_body
                                self.rest_method = rest_method
                                self.rest_headers = rest_headers

                        plug_info = PlugInfo()
                        service = await self.get_service_for_plug(plug_info)
                        success = await service.turn_off(plug_info)
                        logger.info(
                            f"Turned off plug {plug_id} after nozzle temp dropped to "
                            f"{max_nozzle_temp}°C (threshold: {temp_threshold}°C)"
                        )

                        # Mark auto_off_executed in database and update printer status
                        if success:
                            await self._mark_auto_off_executed(plug_id)
                            # Mark the printer as offline immediately
                            printer_manager.mark_printer_offline(printer_id)

                        break

                await asyncio.sleep(check_interval)
                elapsed += check_interval

            if elapsed >= max_wait:
                logger.warning("Temperature-based turn-off timed out for plug %s after %ss", plug_id, max_wait)

        except asyncio.CancelledError:
            logger.debug("Temperature-based turn-off cancelled for plug %s", plug_id)
        finally:
            self._pending_off.pop(plug_id, None)

    async def _mark_auto_off_pending(self, plug_id: int, pending: bool):
        """Mark a plug as having a pending auto-off (survives restarts)."""
        try:
            from backend.app.core.database import async_session
            from backend.app.models.smart_plug import SmartPlug

            async with async_session() as db:
                result = await db.execute(select(SmartPlug).where(SmartPlug.id == plug_id))
                plug = result.scalar_one_or_none()
                if plug:
                    plug.auto_off_pending = pending
                    plug.auto_off_pending_since = datetime.now(timezone.utc) if pending else None
                    await db.commit()
                    logger.debug("Marked plug %s auto_off_pending=%s", plug_id, pending)
        except Exception as e:
            logger.warning("Failed to update plug %s pending state: %s", plug_id, e)

    async def _mark_auto_off_executed(self, plug_id: int):
        """Disable auto-off after it was executed (one-shot behavior unless persistent)."""
        try:
            from backend.app.core.database import async_session
            from backend.app.models.smart_plug import SmartPlug

            async with async_session() as db:
                result = await db.execute(select(SmartPlug).where(SmartPlug.id == plug_id))
                plug = result.scalar_one_or_none()
                if plug:
                    if not plug.auto_off_persistent:
                        plug.auto_off = False  # Disable auto-off (one-shot behavior)
                    plug.auto_off_executed = False  # Reset the flag
                    plug.auto_off_pending = False  # Clear pending state
                    plug.auto_off_pending_since = None
                    plug.last_state = "OFF"
                    plug.last_checked = datetime.now(timezone.utc)
                    await db.commit()
                    if plug.auto_off_persistent:
                        logger.info("Auto-off executed for plug %s (persistent, stays enabled)", plug_id)
                    else:
                        logger.info("Auto-off executed and disabled for plug %s", plug_id)
        except Exception as e:
            logger.warning("Failed to update plug %s after auto-off: %s", plug_id, e)

    def _cancel_pending_off(self, plug_id: int):
        """Cancel any pending off task for this plug."""
        if plug_id in self._pending_off:
            logger.debug("Cancelling pending turn-off for plug %s", plug_id)
            self._pending_off[plug_id].cancel()
            del self._pending_off[plug_id]
            # Clear pending state in database
            asyncio.create_task(self._mark_auto_off_pending(plug_id, False))

    def cancel_all_pending(self):
        """Cancel all pending turn-off tasks."""
        for plug_id in list(self._pending_off.keys()):
            self._cancel_pending_off(plug_id)

    async def resume_pending_auto_offs(self):
        """Resume any pending auto-offs that were interrupted by a restart.

        Called on startup to check for plugs that had auto-off pending but
        never completed (e.g., due to service restart).
        """
        try:
            from backend.app.core.database import async_session
            from backend.app.models.smart_plug import SmartPlug

            async with async_session() as db:
                # Find all plugs with pending auto-off
                result = await db.execute(
                    select(SmartPlug).where(
                        SmartPlug.auto_off_pending.is_(True),
                        SmartPlug.printer_id.isnot(None),
                    )
                )
                pending_plugs = result.scalars().all()

                for plug in pending_plugs:
                    # Check how long it's been pending (timeout after 2 hours)
                    if plug.auto_off_pending_since:
                        pending_since = plug.auto_off_pending_since
                        if pending_since.tzinfo is None:
                            pending_since = pending_since.replace(tzinfo=timezone.utc)
                        elapsed = (datetime.now(timezone.utc) - pending_since).total_seconds()
                        if elapsed > 7200:  # 2 hours
                            logger.warning(
                                f"Auto-off for plug '{plug.name}' was pending for {elapsed / 60:.0f} minutes, "
                                f"clearing stale pending state"
                            )
                            plug.auto_off_pending = False
                            plug.auto_off_pending_since = None
                            await db.commit()
                            continue

                    logger.info("Resuming pending auto-off for plug '%s' (printer %s)", plug.name, plug.printer_id)

                    # Resume the appropriate off mode
                    if plug.off_delay_mode == "temperature":
                        self._schedule_temp_based_off(plug, plug.printer_id, plug.off_temp_threshold)
                    else:
                        # For time mode, just turn off immediately since delay already passed
                        logger.info("Time-based auto-off was pending, turning off plug '%s' now", plug.name)

                        service = await self.get_service_for_plug(plug, db)
                        success = await service.turn_off(plug)
                        if success:
                            await self._mark_auto_off_executed(plug.id)
                            printer_manager.mark_printer_offline(plug.printer_id)

                if pending_plugs:
                    logger.info("Resumed %s pending auto-off(s)", len(pending_plugs))

        except Exception as e:
            logger.warning("Failed to resume pending auto-offs: %s", e)


# Global singleton
smart_plug_manager = SmartPlugManager()
