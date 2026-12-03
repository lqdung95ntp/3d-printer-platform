"""Tests for features synced from bee-printer-farm to print scheduler."""

import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services.print_scheduler import PrintScheduler


@pytest.fixture
def scheduler():
    return PrintScheduler()


class TestStrandedPrintingSweep:
    @pytest.mark.asyncio
    @patch("backend.app.services.print_scheduler.printer_manager")
    async def test_stranded_printing_closed_when_printer_finish(self, mock_pm, scheduler, db_session):
        """A queue item stuck in 'printing' while the printer is in FINISH state is closed."""
        printer = Printer(id=10, name="Test P1S", serial_number="TEST_P1S_10", access_code="12345678", ip_address="192.168.1.50", model="P1S")
        db_session.add(printer)
        await db_session.flush()

        item = PrintQueueItem(
            printer_id=10,
            status="printing",
            position=1,
            started_at=datetime.now(timezone.utc),
        )
        db_session.add(item)
        await db_session.commit()

        # Mock printer status as FINISH
        mock_pm.get_status.return_value = MagicMock(connected=True, state="FINISH")

        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def mock_async_session():
            yield db_session

        with patch("backend.app.services.print_scheduler.async_session", side_effect=mock_async_session):
            await scheduler._close_stranded_printing_items()
            res = await db_session.get(PrintQueueItem, item.id)
            assert res.status == "printing"  # Not yet expired grace period

            # Fast forward monotonic time past 180s
            scheduler._terminal_since[10] = time.monotonic() - 190.0

            # Second pass should close the item as 'completed'
            await scheduler._close_stranded_printing_items()
            await db_session.commit()
            res = await db_session.get(PrintQueueItem, item.id)
            assert res.status == "completed"
            assert res.completed_at is not None


class TestCheckPreviousSuccessCascadePrevention:
    @pytest.mark.asyncio
    async def test_skipped_item_does_not_cascade_skip(self, scheduler, db_session):
        """A predecessor with status 'skipped' must not cause downstream items to skip (#1667)."""
        printer = Printer(id=11, name="Test A1", serial_number="TEST_A1_11", access_code="12345678", ip_address="192.168.1.51", model="A1")
        db_session.add(printer)
        await db_session.flush()

        # Previous item was skipped
        item1 = PrintQueueItem(
            printer_id=11,
            status="skipped",
            position=1,
            completed_at=datetime.now(timezone.utc),
        )
        # Current item
        item2 = PrintQueueItem(
            printer_id=11,
            status="pending",
            position=2,
            require_previous_success=True,
        )
        db_session.add_all([item1, item2])
        await db_session.commit()

        # _check_previous_success should return True because skipped items are ignored
        can_print = await scheduler._check_previous_success(db_session, item2)
        assert can_print is True

    @pytest.mark.asyncio
    async def test_cancelled_item_treated_as_neutral(self, scheduler, db_session):
        """A user-cancelled item does not block subsequent jobs."""
        printer = Printer(id=12, name="Test A1-2", serial_number="TEST_A1_12", access_code="12345678", ip_address="192.168.1.52", model="A1")
        db_session.add(printer)
        await db_session.flush()

        item1 = PrintQueueItem(
            printer_id=12,
            status="cancelled",
            position=1,
            completed_at=datetime.now(timezone.utc),
        )
        item2 = PrintQueueItem(
            printer_id=12,
            status="pending",
            position=2,
            require_previous_success=True,
        )
        db_session.add_all([item1, item2])
        await db_session.commit()

        can_print = await scheduler._check_previous_success(db_session, item2)
        assert can_print is True
