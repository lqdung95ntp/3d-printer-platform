"""Model for storing manual slot filament overrides for non-AMS / non-Bambu printers."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.app.core.database import Base


class SlotOverride(Base):
    """Maps a printer slot to a user-configured filament type, brand and color."""

    __tablename__ = "slot_overrides"
    __table_args__ = (UniqueConstraint("printer_id", "ams_id", "tray_id", name="uq_slot_override"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    printer_id: Mapped[int] = mapped_column(ForeignKey("printers.id", ondelete="CASCADE"))
    ams_id: Mapped[int] = mapped_column(Integer, default=0)
    tray_id: Mapped[int] = mapped_column(Integer)
    tray_type: Mapped[str] = mapped_column(String(50))
    tray_sub_brands: Mapped[str | None] = mapped_column(String(100), nullable=True)
    tray_color: Mapped[str | None] = mapped_column(String(20), nullable=True)
    nozzle_temp_min: Mapped[int | None] = mapped_column(Integer, nullable=True)
    nozzle_temp_max: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    printer: Mapped["Printer"] = relationship()


from backend.app.models.printer import Printer  # noqa: E402, F401

