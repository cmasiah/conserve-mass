"""Wallet, market orders and planetary industry, synced from ESI."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, UTCDateTime, utcnow


class WalletTransaction(Base):
    """A market buy or sell (character or corp wallet division)."""
    __tablename__ = "wallet_transactions"

    transaction_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_type: Mapped[str] = mapped_column(String(12))            # character | corporation
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    division: Mapped[int] = mapped_column(Integer, default=0)       # corp wallet 1-7
    date: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)
    quantity: Mapped[int] = mapped_column(BigInteger)
    unit_price: Mapped[float] = mapped_column(Float)
    is_buy: Mapped[bool] = mapped_column(Boolean)
    location_id: Mapped[int | None] = mapped_column(BigInteger)
    journal_ref_id: Mapped[int | None] = mapped_column(BigInteger)


class WalletJournal(Base):
    """A wallet journal line: fees, taxes, payments. Kept per wallet: both sides of a transfer
    between two of your wallets carry the same reference id."""
    __tablename__ = "wallet_journal"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_type: Mapped[str] = mapped_column(String(12), primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, index=True)
    division: Mapped[int] = mapped_column(Integer, primary_key=True, default=0)
    date: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    ref_type: Mapped[str] = mapped_column(String(48), index=True)
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    context_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    context_id_type: Mapped[str] = mapped_column(String(32), default="")
    description: Mapped[str] = mapped_column(String(300), default="")
    balance: Mapped[float | None] = mapped_column(Float)            # the wallet's balance after this line


class WalletBalance(Base):
    """A wallet's balance at a moment, taken at each sync, so the history outlives ESI's
    30 days of journal. division 0 = a character wallet."""
    __tablename__ = "wallet_balances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_type: Mapped[str] = mapped_column(String(12), index=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    division: Mapped[int] = mapped_column(Integer, default=0)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    balance: Mapped[float] = mapped_column(Float)


class MarketOrder(Base):
    """An open market order of ours (character or corp)."""
    __tablename__ = "market_orders"

    order_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_type: Mapped[str] = mapped_column(String(12))
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    character_id: Mapped[int | None] = mapped_column(BigInteger)    # who placed it
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)
    location_id: Mapped[int] = mapped_column(BigInteger)
    region_id: Mapped[int] = mapped_column(BigInteger)
    price: Mapped[float] = mapped_column(Float)
    volume_remain: Mapped[int] = mapped_column(BigInteger)
    volume_total: Mapped[int] = mapped_column(BigInteger)
    is_buy: Mapped[bool] = mapped_column(Boolean, default=False)
    issued: Mapped[datetime] = mapped_column(UTCDateTime)
    duration: Mapped[int] = mapped_column(Integer, default=90)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class OrderRecord(Base):
    """Every market order we've seen, open or closed. MarketOrder only holds what is open now;
    this keeps the order after it closes, past ESI's 90 days."""
    __tablename__ = "order_records"

    order_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_type: Mapped[str] = mapped_column(String(12))
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    character_id: Mapped[int | None] = mapped_column(BigInteger)    # who placed it
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)
    location_id: Mapped[int] = mapped_column(BigInteger)
    region_id: Mapped[int] = mapped_column(BigInteger)
    price: Mapped[float] = mapped_column(Float)                     # the last price it had
    volume_remain: Mapped[int] = mapped_column(BigInteger)
    volume_total: Mapped[int] = mapped_column(BigInteger)
    is_buy: Mapped[bool] = mapped_column(Boolean, default=False)
    placed: Mapped[datetime] = mapped_column(UTCDateTime, index=True)   # the earliest issue date seen
    issued: Mapped[datetime] = mapped_column(UTCDateTime)           # as ESI has it: a price change moves it
    duration: Mapped[int] = mapped_column(Integer, default=90)
    # open | filled | cancelled | expired | closed (gone from the open list, ESI hasn't said why yet)
    state: Mapped[str] = mapped_column(String(12), default="open", index=True)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)     # when known
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MarketBest(Base):
    """Cheapest sell / dearest buy order by anyone at a location, for undercut checks."""
    __tablename__ = "market_best"

    location_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    best_sell: Mapped[float | None] = mapped_column(Float)
    best_buy: Mapped[float | None] = mapped_column(Float)
    sell_ids: Mapped[str] = mapped_column(Text, default="")   # order ids at the best sell price
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class PiColony(Base):
    """A character's planetary colony, with its pins (extractors, factories) as JSON."""
    __tablename__ = "pi_colonies"

    character_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    planet_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    planet_type: Mapped[str] = mapped_column(String(20), default="")
    solar_system_id: Mapped[int] = mapped_column(BigInteger)
    upgrade_level: Mapped[int] = mapped_column(Integer, default=0)
    num_pins: Mapped[int] = mapped_column(Integer, default=0)
    last_update: Mapped[datetime | None] = mapped_column(UTCDateTime)
    pins: Mapped[str] = mapped_column(Text, default="[]")
    layout: Mapped[str] = mapped_column(Text, default="")      # {"routes": [[from, to, item, units]], "links": [[from, to, level]]}
    forecast: Mapped[str] = mapped_column(Text, default="")    # pi_sim.play from last_update on; "" = not worked out
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class PiSample(Base):
    """What one colony looked like at one planet sync: storage contents, which factories ran,
    the extractor programs and Jita prices then. Real output is worked out from these."""
    __tablename__ = "pi_samples"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    character_id: Mapped[int] = mapped_column(BigInteger, index=True)
    planet_id: Mapped[int] = mapped_column(BigInteger, index=True)
    taken_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    data: Mapped[str] = mapped_column(Text, default="{}")


class PiVisit(Base):
    """One visit to a colony that makes a single finished product: what the forecast said it
    had made since the last one, and what it really made (what was there, plus what the customs
    tax in the wallet says was taken off). closed: nothing more is waited for."""
    __tablename__ = "pi_visits"

    character_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    planet_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    seen_at: Mapped[datetime] = mapped_column(UTCDateTime, primary_key=True)
    before_at: Mapped[datetime] = mapped_column(UTCDateTime)
    type_id: Mapped[int] = mapped_column(Integer)
    had: Mapped[float] = mapped_column(Float)
    forecast: Mapped[float] = mapped_column(Float)
    remained: Mapped[float] = mapped_column(Float)
    made: Mapped[float | None] = mapped_column(Float)
    rate: Mapped[float | None] = mapped_column(Float)           # export tax, percent
    closed: Mapped[bool] = mapped_column(Boolean, default=False)


class SdePlanet(Base):
    """Every planet's number in its system and its size. From CCP's static data."""
    __tablename__ = "sde_planets"

    planet_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    number: Mapped[int] = mapped_column(Integer)
    radius: Mapped[float | None] = mapped_column(Float)


class PiScan(Base):
    """One planet of one of your scan sheets: how dense each raw is there, and its customs tax."""
    __tablename__ = "pi_scans"

    system_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    number: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    sheet: Mapped[str] = mapped_column(String(100), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    tax: Mapped[float | None] = mapped_column(Float)
    owner: Mapped[str] = mapped_column(String(64), default="")
    density: Mapped[str] = mapped_column(Text, default="{}")      # JSON {raw: density}


class PiDay(Base):
    """What one planet made on one day, added up from its snapshots (pi.roll_up). These lines
    stay; the snapshots behind them go after two weeks."""
    __tablename__ = "pi_days"

    character_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    planet_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    made: Mapped[float] = mapped_column(Float, default=0.0)
    hauled: Mapped[float] = mapped_column(Float, default=0.0)
    down_h: Mapped[float] = mapped_column(Float, default=0.0)
    full_h: Mapped[float] = mapped_column(Float, default=0.0)
    units: Mapped[str] = mapped_column(Text, default="{}")     # {type_id: units made}
