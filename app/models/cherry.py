"""Cherry Orchard: containers you pasted in and what each holds. Kept entirely apart from
the shared Asset / Blueprint tables so nothing leaks into the other pages."""
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UTCDateTime, utcnow


class CherryBox(Base):
    __tablename__ = "cherry_boxes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    pasted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)    # None = never filled
    excluded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")  # searchable, never counted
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


class CherryPaste(Base):
    """One change to what a container holds (a paste, or "Empty it"), kept so the ins and
    outs of the whole Orchard can be looked back over. The container's name is copied, so
    the entry outlives the container."""
    __tablename__ = "cherry_pastes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    box_name: Mapped[str] = mapped_column(String(200), index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    who: Mapped[str] = mapped_column(String(100), default="")
    units_in: Mapped[int] = mapped_column(BigInteger, default=0)       # units that arrived (new types and more of old ones)
    units_out: Mapped[int] = mapped_column(BigInteger, default=0)      # units that left (gone types and fewer of old ones)
    summary: Mapped[str] = mapped_column(Text, default="[]")           # JSON [[words, tone], ...] as the row's badge showed it
    lines: Mapped[str] = mapped_column(Text, default="[]")             # JSON [[change, item, note], ...], every line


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


class OrchardMember(Base):
    """A corp mate who signed in to the public Orchard page (EVE SSO, no scopes: nothing of
    theirs is stored but who they are). role: member | officer, set by the admin."""
    __tablename__ = "orchard_members"

    character_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(100))
    corporation_id: Mapped[int | None] = mapped_column(BigInteger)
    role: Mapped[str] = mapped_column(String(12), default="member")
    first_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)   # corp membership last confirmed


class OrchardOrder(Base):
    """A blueprint request from the Orchard page: pending, then filled or declined by the admin."""
    __tablename__ = "orchard_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    character_id: Mapped[int] = mapped_column(BigInteger, index=True)
    name: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)   # pending | contracted | delivered | declined
    note: Mapped[str] = mapped_column(String(300), default="")           # theirs
    reply: Mapped[str] = mapped_column(String(300), default="")          # yours, on fill / decline
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    contract_id: Mapped[int | None] = mapped_column(BigInteger)          # the contract that filled it, if seen
    contract_to: Mapped[str] = mapped_column(String(100), default="")   # "Contract to:" an alt corp or character, typed by them
    contract_to_id: Mapped[int | None] = mapped_column(BigInteger)      # who that is; 0 = EVE knows no such name; None = not checked yet
    member_hidden: Mapped[bool] = mapped_column(Boolean, default=False)  # taken off their own history (you still see it)
    lines: Mapped[list["OrchardOrderLine"]] = relationship(cascade="all, delete-orphan")


class OrchardOrderLine(Base):
    __tablename__ = "orchard_order_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(Integer, ForeignKey("orchard_orders.id", ondelete="CASCADE"), index=True)
    type_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(String(200))
    asked: Mapped[int] = mapped_column(Integer)        # what they typed
    runs: Mapped[int] = mapped_column(Integer)         # rounded up to whole copies
    copies: Mapped[int] = mapped_column(Integer, default=1)   # blueprint copies that makes (what a contract holds)


class OrchardMark(Base):
    """A blueprint marked unavailable (or available again) by hand, by you or an officer:
    the latest mark per type decides, and every mark stays as history."""
    __tablename__ = "orchard_marks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)        # the tile's type (a hull, or the blueprint)
    unavailable: Mapped[bool] = mapped_column(Boolean, default=True)
    by_name: Mapped[str] = mapped_column(String(100), default="")
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class CherryCopyJob(Base):
    """A copying job of a corporation that has "copy jobs" on: only what the Orchard's
    being-copied bars need, in its own table so the Jobs views and alerts never see it."""

    __tablename__ = "cherry_copy_jobs"

    job_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    corporation_id: Mapped[int] = mapped_column(BigInteger, index=True)
    installer_id: Mapped[int] = mapped_column(BigInteger)
    blueprint_type_id: Mapped[int] = mapped_column(BigInteger)
    blueprint_id: Mapped[int | None] = mapped_column(BigInteger, index=True)   # the blueprint item being copied
    runs: Mapped[int] = mapped_column(Integer, default=1)      # copies being made
    status: Mapped[str] = mapped_column(String(16))
    start_date: Mapped[datetime] = mapped_column(UTCDateTime)
    end_date: Mapped[datetime] = mapped_column(UTCDateTime)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class CherryCopyLog(Base):
    """Every copying job seen for a corporation that has "copy jobs" on, kept after the game
    stops listing it: who copied what, and how many copies. (CherryCopyJob holds only the
    jobs running now.)"""

    __tablename__ = "cherry_copy_log"

    job_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    corporation_id: Mapped[int] = mapped_column(BigInteger, index=True)
    installer_id: Mapped[int] = mapped_column(BigInteger, index=True)
    blueprint_type_id: Mapped[int] = mapped_column(BigInteger)
    runs: Mapped[int] = mapped_column(Integer, default=1)               # copies made
    licensed_runs: Mapped[int | None] = mapped_column(Integer)          # runs on each copy
    status: Mapped[str] = mapped_column(String(16))
    start_date: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    end_date: Mapped[datetime] = mapped_column(UTCDateTime)
