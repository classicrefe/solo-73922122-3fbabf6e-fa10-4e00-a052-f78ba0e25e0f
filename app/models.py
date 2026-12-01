"""ORM models.

The current state of each foot is stored on the ``Foot`` row (latest record),
while ``HeightRecord``/``TighteningRecord`` keep the audit trail.  Shim sheets
are snapshots: they store labels, stacks and usage so later edits to the stand
do not rewrite history.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ShimType(Base):
    __tablename__ = "shim_types"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    thickness_dmm: Mapped[int] = mapped_column(Integer, nullable=False)
    total_pieces: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class Foot(Base):
    __tablename__ = "feet"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    unshimmed_height_dmm: Mapped[int] = mapped_column(Integer, nullable=False)
    tightened: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # List of shim-type ids, one entry per physically installed piece.
    actual_stack: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    height_records: Mapped[list["HeightRecord"]] = relationship(
        back_populates="foot", cascade="all, delete-orphan"
    )
    tightening_records: Mapped[list["TighteningRecord"]] = relationship(
        back_populates="foot", cascade="all, delete-orphan"
    )


class HeightRecord(Base):
    __tablename__ = "height_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    foot_id: Mapped[int] = mapped_column(
        ForeignKey("feet.id", ondelete="CASCADE"), nullable=False, index=True
    )
    height_dmm: Mapped[int] = mapped_column(Integer, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    foot: Mapped[Foot] = relationship(back_populates="height_records")


class TighteningRecord(Base):
    __tablename__ = "tightening_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    foot_id: Mapped[int] = mapped_column(
        ForeignKey("feet.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tightened: Mapped[bool] = mapped_column(Boolean, nullable=False)
    actual_stack: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    foot: Mapped[Foot] = relationship(back_populates="tightening_records")


class ShimSheet(Base):
    __tablename__ = "shim_sheets"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    feasible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    target_height_dmm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rework_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_pieces: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    candidate_heights_dmm: Mapped[list[int]] = mapped_column(JSON, default=list)
    # Snapshot of the shim catalogue: [{id,label,thickness_dmm,total_pieces}]
    shim_types: Mapped[list[dict]] = mapped_column(JSON, default=list)
    # {"<shim_type_id>": count}
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    kept_usage: Mapped[dict] = mapped_column(JSON, default=dict)
    new_usage: Mapped[dict] = mapped_column(JSON, default=dict)
    # Snapshot of every foot's state at issue time: [{...}]
    foot_states: Mapped[list[dict]] = mapped_column(JSON, default=list)

    lines: Mapped[list["SheetLine"]] = relationship(
        back_populates="sheet",
        cascade="all, delete-orphan",
        order_by="SheetLine.id",
    )


class SheetLine(Base):
    __tablename__ = "sheet_lines"

    id: Mapped[int] = mapped_column(primary_key=True)
    sheet_id: Mapped[int] = mapped_column(
        ForeignKey("shim_sheets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    foot_id: Mapped[int | None] = mapped_column(
        ForeignKey("feet.id", ondelete="SET NULL"), nullable=True
    )
    foot_label: Mapped[str] = mapped_column(String(50), nullable=False)
    tightened: Mapped[bool] = mapped_column(Boolean, nullable=False)
    actual_stack: Mapped[list[int]] = mapped_column(JSON, default=list)
    required_add_dmm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stack: Mapped[list[int]] = mapped_column(JSON, default=list)
    rework: Mapped[bool] = mapped_column(Boolean, nullable=False)

    sheet: Mapped[ShimSheet] = relationship(back_populates="lines")


class StockCount(Base):
    """A two-round stocktake sheet for one shim type.

    The sheet snapshots the catalogue data at open time (``book_total`` is the
    账面总片数) so later edits or deletion of the shim type do not rewrite a
    stored count.  ``status`` walks ``round1`` -> ``round2`` -> ``closed``;
    submitting round 1 starts round 2 immediately.  While a sheet is open,
    every committed tightening submission and every foot deletion appends a
    :class:`StockCountEvent` with the in-use pieces of the counted type right
    after that operation, so each round can list its possible actual totals.
    """

    __tablename__ = "stock_counts"

    id: Mapped[int] = mapped_column(primary_key=True)
    shim_type_id: Mapped[int | None] = mapped_column(
        ForeignKey("shim_types.id", ondelete="SET NULL"), nullable=True
    )
    # Snapshots taken when the sheet is opened.
    shim_label: Mapped[str] = mapped_column(String(50), nullable=False)
    thickness_dmm: Mapped[int] = mapped_column(Integer, nullable=False)
    book_total: Mapped[int] = mapped_column(Integer, nullable=False)
    # "round1" -> "round2" -> "closed"
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="round1")
    # Set on close: "matched" (common actual totals exist) or "recount".
    result: Mapped[str | None] = mapped_column(String(10), nullable=True)
    round1_start_in_use: Mapped[int] = mapped_column(Integer, nullable=False)
    round1_loose: Mapped[int | None] = mapped_column(Integer, nullable=True)
    round1_candidates: Mapped[list[int]] = mapped_column(JSON, default=list)
    round1_submitted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    round2_start_in_use: Mapped[int | None] = mapped_column(Integer, nullable=True)
    round2_loose: Mapped[int | None] = mapped_column(Integer, nullable=True)
    round2_candidates: Mapped[list[int]] = mapped_column(JSON, default=list)
    round2_submitted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # [{"actual_pieces": n, "diff": n - book_total}] shared by both rounds.
    common: Mapped[list[dict]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    events: Mapped[list["StockCountEvent"]] = relationship(
        back_populates="count",
        cascade="all, delete-orphan",
        order_by="StockCountEvent.id",
    )


class StockCountEvent(Base):
    """One committed stock movement while a count sheet is open.

    ``in_use`` is the number of pieces of the counted shim type installed on
    tightened feet right after this operation; undoing a tightening or
    deleting a foot returns its pieces to the box, so those appear here too.
    """

    __tablename__ = "stock_count_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    count_id: Mapped[int] = mapped_column(
        ForeignKey("stock_counts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    round: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    detail: Mapped[str] = mapped_column(String(200), nullable=False)
    in_use: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    count: Mapped[StockCount] = relationship(back_populates="events")
