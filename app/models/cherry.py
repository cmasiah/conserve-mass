"""Cherry Repository: containers you pasted in and what each holds. Kept entirely apart from
the shared Asset / Blueprint tables so nothing leaks into the other pages."""
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Float, ForeignKey, Integer, String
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


class CherryContract(Base):
    """One of the tracked character's item-exchange contracts (read through ESI)."""
    __tablename__ = "cherry_contracts"

    contract_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    status: Mapped[str] = mapped_column(String(24))
    title: Mapped[str] = mapped_column(String(200), default="")
    price: Mapped[float] = mapped_column(Float, default=0)
    date_issued: Mapped[datetime] = mapped_column(UTCDateTime)
    date_completed: Mapped[datetime | None] = mapped_column(UTCDateTime)
    acceptor_id: Mapped[int | None] = mapped_column(BigInteger)
    assignee_id: Mapped[int | None] = mapped_column(BigInteger)
    availability: Mapped[str] = mapped_column(String(16), default="")
    relevant: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")   # blueprint copies only
    logged: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")    # its history line was written
    returned: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")  # items came back (cancelled)
    items: Mapped[list["CherryContractItem"]] = relationship(cascade="all, delete-orphan")


class CherryContractItem(Base):
    __tablename__ = "cherry_contract_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contract_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("cherry_contracts.contract_id", ondelete="CASCADE"), index=True)
    type_id: Mapped[int] = mapped_column(BigInteger)
    quantity: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(4), default="item")      # item | bpc | bpo


class CherryHistory(Base):
    """Recent stock changes from contracts: -3 Capital Armor Plates, 12 -> 9. Kept three months."""
    __tablename__ = "cherry_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    contract_id: Mapped[int] = mapped_column(BigInteger)
    type_id: Mapped[int] = mapped_column(BigInteger)
    delta: Mapped[int] = mapped_column(Integer)
    before: Mapped[int] = mapped_column(Integer)
    after: Mapped[int] = mapped_column(Integer)
