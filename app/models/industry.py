"""Industry: character skills, industry jobs, blueprints."""
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, UTCDateTime, utcnow


class CharacterSkill(Base):
    """One row per (character, skill). Names come from the shared entity_names cache."""

    __tablename__ = "character_skills"

    character_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("characters.character_id", ondelete="CASCADE"), primary_key=True)
    skill_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    trained_level: Mapped[int] = mapped_column(Integer, default=0)
    active_level: Mapped[int] = mapped_column(Integer, default=0)  # alpha clones can be lower
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class IndustryJob(Base):
    """Active / ready jobs only; rows disappear once ESI stops listing them."""

    __tablename__ = "industry_jobs"

    job_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_type: Mapped[str] = mapped_column(String(12))       # character | corporation
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    installer_id: Mapped[int] = mapped_column(BigInteger, index=True)
    activity_id: Mapped[int] = mapped_column(Integer)
    blueprint_type_id: Mapped[int] = mapped_column(BigInteger)
    blueprint_id: Mapped[int | None] = mapped_column(BigInteger, index=True)   # the blueprint item in the job
    product_type_id: Mapped[int | None] = mapped_column(BigInteger)
    runs: Mapped[int] = mapped_column(Integer, default=1)
    cost: Mapped[float | None] = mapped_column(Float)         # ISK the game charged to install it
    status: Mapped[str] = mapped_column(String(16))           # active | ready | paused ...
    location_id: Mapped[int | None] = mapped_column(BigInteger)
    facility_id: Mapped[int | None] = mapped_column(BigInteger)
    start_date: Mapped[datetime] = mapped_column(UTCDateTime)
    end_date: Mapped[datetime] = mapped_column(UTCDateTime)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class JobHistory(Base):
    """Every industry job the app has seen, kept after the game stops listing it: what it
    made, who ran it, what the game charged and how it ended. A job counted towards a started
    build (Planner) carries that build's id, which is what a build's actual job fees are
    added up from."""

    __tablename__ = "industry_job_history"

    job_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_type: Mapped[str] = mapped_column(String(12))       # character | corporation
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    installer_id: Mapped[int] = mapped_column(BigInteger, index=True)
    activity_id: Mapped[int] = mapped_column(Integer)
    blueprint_type_id: Mapped[int] = mapped_column(BigInteger)
    product_type_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    runs: Mapped[int] = mapped_column(Integer, default=1)
    cost: Mapped[float | None] = mapped_column(Float)         # ISK the game charged to install it
    location_id: Mapped[int | None] = mapped_column(BigInteger)
    facility_id: Mapped[int | None] = mapped_column(BigInteger)
    start_date: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    end_date: Mapped[datetime] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(16))           # active | ready | paused, then delivered | cancelled
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)   # when the game stopped listing it
    build_id: Mapped[str | None] = mapped_column(String(16), index=True)   # the started build it counts towards
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Blueprint(Base):
    __tablename__ = "blueprints"

    item_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_type: Mapped[str] = mapped_column(String(12))       # character | corporation
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)
    location_id: Mapped[int] = mapped_column(BigInteger)
    location_flag: Mapped[str] = mapped_column(String(32))    # e.g. CorpSAG1..7, Hangar
    quantity: Mapped[int] = mapped_column(Integer)            # -1 original, -2 copy, >0 stack
    material_efficiency: Mapped[int] = mapped_column(Integer, default=0)
    time_efficiency: Mapped[int] = mapped_column(Integer, default=0)
    runs: Mapped[int] = mapped_column(Integer, default=-1)    # -1 = infinite (original)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    @property
    def is_copy(self) -> bool:
        return self.quantity == -2


class TypeInfo(Base):
    """Cached ESI type → group lookup, used to decide which industry jobs to alert on."""

    __tablename__ = "type_info"

    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str | None] = mapped_column(String(128))
    group_id: Mapped[int | None] = mapped_column(BigInteger)
    group_name: Mapped[str | None] = mapped_column(String(128))
    category_id: Mapped[int | None] = mapped_column(BigInteger)
    # Market group, for sorting blueprints into categories. NULL = not looked up yet,
    # 0 = the type has none (e.g. some faction BPCs).
    market_group_id: Mapped[int | None] = mapped_column(BigInteger)
    resolved_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MarketGroup(Base):
    """Cached /markets/groups tree (names + parents). Static game data, fetched once."""

    __tablename__ = "market_groups"

    market_group_id: Mapped[int] = mapped_column(BigInteger, primary_key=True,
                                                 autoincrement=False)
    name: Mapped[str] = mapped_column(String(128))
    parent_id: Mapped[int | None] = mapped_column(BigInteger)


class AssetNode(Base):
    """A place inside an owner's assets that holds other items: a corp office, a
    container, a ship. Only what's needed to say which structure a blueprint is in."""

    __tablename__ = "asset_nodes"

    item_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_type: Mapped[str] = mapped_column(String(12))
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    parent_id: Mapped[int] = mapped_column(BigInteger)        # where this node sits
    parent_flag: Mapped[str] = mapped_column(String(32), default="")
    type_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str | None] = mapped_column(String(128))     # container's in-game name
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class SkillQueue(Base):
    """Per-character skill queue summary (not every entry; Home only needs the gist)."""

    __tablename__ = "skill_queues"

    character_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("characters.character_id", ondelete="CASCADE"), primary_key=True)
    length: Mapped[int] = mapped_column(Integer, default=0)
    current_skill_id: Mapped[int | None] = mapped_column(BigInteger)
    current_level: Mapped[int | None] = mapped_column(Integer)
    current_end: Mapped[datetime | None] = mapped_column(UTCDateTime)
    queue_end: Mapped[datetime | None] = mapped_column(UTCDateTime)  # None + length>0 = paused
    # JSON {skill_id: highest level queued}, for showing queued levels on the Slots page
    queued: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Asset(Base):
    """One stack of items owned by a character or corp (ESI assets), with where it sits
    worked out at sync time so searching and totals never call ESI."""

    __tablename__ = "assets"

    item_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_type: Mapped[str] = mapped_column(String(12))          # character | corporation
    owner_id: Mapped[int] = mapped_column(BigInteger, index=True)
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)
    quantity: Mapped[int] = mapped_column(BigInteger)
    location_id: Mapped[int] = mapped_column(BigInteger, index=True)  # as ESI gives it
    location_flag: Mapped[str] = mapped_column(String(40), default="")
    is_singleton: Mapped[bool] = mapped_column(Boolean, default=False)
    is_bpc: Mapped[bool] = mapped_column(Boolean, default=False)   # blueprint copy
    # Worked out from the owner's asset tree:
    site_id: Mapped[int] = mapped_column(BigInteger, index=True)  # station / structure / system
    division: Mapped[str] = mapped_column(String(12), default="")  # CorpSAG1..7, or ""
    container_id: Mapped[int | None] = mapped_column(BigInteger, index=True)  # innermost
    container_path: Mapped[str] = mapped_column(String(200), default="")  # ",outer,inner,"
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AssetWatch(Base):
    """A place marked for stockpile tracking: a system, a structure/station, one corp
    division inside a structure, or a single container."""

    __tablename__ = "asset_watches"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))      # system | site | division | container
    target_id: Mapped[int] = mapped_column(BigInteger)  # system / site / container item id
    owner_id: Mapped[int | None] = mapped_column(BigInteger)   # division: the corp
    division: Mapped[str] = mapped_column(String(12), default="")
    label: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MaterialTarget(Base):
    """Stock levels for one item: below min -> shopping list, above max -> sell list."""

    __tablename__ = "material_targets"

    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    min_qty: Mapped[int | None] = mapped_column(BigInteger)
    max_qty: Mapped[int | None] = mapped_column(BigInteger)


class PlaceTarget(Base):
    """Stock levels for one item in one watched place (a stockpile of its own)."""

    __tablename__ = "place_targets"

    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    watch_id: Mapped[int] = mapped_column(ForeignKey("asset_watches.id", ondelete="CASCADE"),
                                          primary_key=True)
    min_qty: Mapped[int | None] = mapped_column(BigInteger)
    max_qty: Mapped[int | None] = mapped_column(BigInteger)


class MarketPrice(Base):
    """Jita 4-4 prices per item type, refreshed about hourly when something needs them
    (bulk job values, collateral, fuel)."""
    __tablename__ = "market_prices"

    type_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    jita_buy: Mapped[float | None] = mapped_column(Float)
    jita_sell: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(16))      # fuzzwork | esi
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class BuildSale(Base):
    """A build's product sold off the market: one item kind in a finished contract one of your
    characters (or its corporation) put up, or a sale you typed in. The Planner gives it to
    the oldest build of that item that still has units to sell, unless you moved it."""

    __tablename__ = "build_sales"
    __table_args__ = (UniqueConstraint("contract_id", "type_id", name="uq_build_sales_contract_type"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    contract_id: Mapped[int | None] = mapped_column(BigInteger, index=True)      # None: typed by hand
    seller_id: Mapped[int | None] = mapped_column(BigInteger)                   # the character that put it up
    buyer_id: Mapped[int | None] = mapped_column(BigInteger)
    date: Mapped[datetime] = mapped_column(UTCDateTime, index=True)             # when it was accepted
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    price: Mapped[float] = mapped_column(Float, default=0.0)                    # ISK for these units, as the contract paid
    price_typed: Mapped[float | None] = mapped_column(Float)                    # your own figure, when you retyped it
    build_id: Mapped[str | None] = mapped_column(String(16), index=True)        # moved by hand; "none" = not a build's sale
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class BuildBuy(Base):
    """Materials bought off the market for a build: one item kind in a finished item exchange
    one of your characters accepted and paid for (a corp mate selling minerals at about Jita
    buy, say). The Planner gives it to the oldest build that planned to buy that item and
    still has units of it to buy. The contract's price is shared between its items by their
    Jita buy value."""

    __tablename__ = "build_buys"
    __table_args__ = (UniqueConstraint("contract_id", "type_id", name="uq_build_buys_contract_type"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    contract_id: Mapped[int] = mapped_column(BigInteger, index=True)
    buyer_id: Mapped[int | None] = mapped_column(BigInteger)                    # your character that accepted it
    seller_id: Mapped[int | None] = mapped_column(BigInteger)
    date: Mapped[datetime] = mapped_column(UTCDateTime, index=True)             # when it was accepted
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)
    quantity: Mapped[int] = mapped_column(BigInteger, default=1)
    price: Mapped[float] = mapped_column(Float, default=0.0)                    # ISK for these units: this item's share of what was paid
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MiningEntry(Base):
    """One line of a character's mining ledger (ESI keeps 30 days): what it mined of one ore
    in one system on one day. The day's figure grows until the day is over."""

    __tablename__ = "mining_ledger"

    character_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    day: Mapped[str] = mapped_column(String(10), primary_key=True)               # 2026-12-27
    solar_system_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    quantity: Mapped[int] = mapped_column(BigInteger, default=0)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class GameNotification(Base):
    """One of the game's own notifications to a character that is worth acting on (a structure
    low on fuel or under attack, a moon extraction). Kept until it is old; one you have dealt
    with is marked and leaves the list."""

    __tablename__ = "game_notifications"

    notification_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    character_id: Mapped[int] = mapped_column(BigInteger, index=True)
    type: Mapped[str] = mapped_column(String(64), index=True)
    timestamp: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    text: Mapped[str] = mapped_column(Text, default="")
    dismissed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

