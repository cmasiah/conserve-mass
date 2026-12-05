"""Cherry Repository: containers you pasted in and what each holds. Kept entirely apart from
the shared Asset / Blueprint tables so nothing leaks into the other pages."""
from datetime import datetime

from sqlalchemy import BigInteger, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UTCDateTime, utcnow


class CherryBox(Base):
    __tablename__ = "cherry_boxes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    pasted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)    # None = never filled
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    items: Mapped[list["CherryItem"]] = relationship(back_populates="box", cascade="all, delete-orphan")


class CherryItem(Base):
    __tablename__ = "cherry_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    box_id: Mapped[int] = mapped_column(Integer, ForeignKey("cherry_boxes.id", ondelete="CASCADE"), index=True)
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)
    quantity: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(4), default="item")      # item | bpc | bpo
    box: Mapped[CherryBox] = relationship(back_populates="items")
