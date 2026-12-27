"""Manufacturing: CCP's static blueprint data, industry cost indices, adjusted prices,
the structures you build in, and saved build projects."""
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Float, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, UTCDateTime, utcnow


# ------------------------------------------------------------------ static data (SDE)

class SdeType(Base):
    """Every published item type: name, group, volume. From CCP's static data."""
    __tablename__ = "sde_types"

    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(160), index=True)
    group_id: Mapped[int] = mapped_column(Integer, index=True)
    category_id: Mapped[int | None] = mapped_column(Integer)
    volume: Mapped[float | None] = mapped_column(Float)
    packaged_volume: Mapped[float | None] = mapped_column(Float)
    portion_size: Mapped[int] = mapped_column(Integer, default=1)
    meta_group_id: Mapped[int | None] = mapped_column(Integer)
    tech_level: Mapped[int | None] = mapped_column(Integer)
    market_group_id: Mapped[int | None] = mapped_column(Integer)
    published: Mapped[bool] = mapped_column(Boolean, default=True)


class SdeGroup(Base):
    __tablename__ = "sde_groups"

    group_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(120))
    category_id: Mapped[int] = mapped_column(Integer)


class SdeCategory(Base):
    __tablename__ = "sde_categories"

    category_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(120))


class SdeBlueprint(Base):
    """A blueprint (or reaction formula) and how many runs one copy can hold."""
    __tablename__ = "sde_blueprints"

    blueprint_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    max_runs: Mapped[int] = mapped_column(Integer)           # maxProductionLimit


class SdeActivity(Base):
    """One activity of a blueprint: manufacturing, reaction, invention or copying."""
    __tablename__ = "sde_activities"

    blueprint_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    activity: Mapped[str] = mapped_column(String(20), primary_key=True)
    time: Mapped[int] = mapped_column(Integer, default=0)    # seconds per run


class SdeMaterial(Base):
    __tablename__ = "sde_materials"

    blueprint_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    activity: Mapped[str] = mapped_column(String(20), primary_key=True)
    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    quantity: Mapped[int] = mapped_column(BigInteger)


class SdeProduct(Base):
    __tablename__ = "sde_products"

    blueprint_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    activity: Mapped[str] = mapped_column(String(20), primary_key=True)
    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False,
                                         index=True)
    quantity: Mapped[int] = mapped_column(BigInteger)
    probability: Mapped[float | None] = mapped_column(Float)


class SdeSkill(Base):
    __tablename__ = "sde_skills"

    blueprint_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    activity: Mapped[str] = mapped_column(String(20), primary_key=True)
    skill_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    level: Mapped[int] = mapped_column(Integer)


class SdeDecryptor(Base):
    """Invention decryptors: how they change the invented copy."""
    __tablename__ = "sde_decryptors"

    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(120))
    probability: Mapped[float] = mapped_column(Float, default=1.0)   # multiplier
    me: Mapped[int] = mapped_column(Integer, default=0)
    te: Mapped[int] = mapped_column(Integer, default=0)
    runs: Mapped[int] = mapped_column(Integer, default=0)


# ------------------------------------------------------------------ live public data

class CostIndex(Base):
    """A system's industry cost index for one activity (ESI /industry/systems, hourly)."""
    __tablename__ = "cost_indices"

    system_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    activity: Mapped[str] = mapped_column(String(40), primary_key=True)
    cost_index: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AdjustedPrice(Base):
    """CCP's adjusted price per item: what job costs are worked out from (ESI /markets/prices)."""
    __tablename__ = "adjusted_prices"

    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    adjusted: Mapped[float | None] = mapped_column(Float)
    average: Mapped[float | None] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


# ------------------------------------------------------------------ your setup

class MfgStructure(Base):
    """A structure you build in: an Engineering Complex or a Refinery, its rigs and tax.
    One per system can be pinned for manufacturing and one for reactions."""
    __tablename__ = "mfg_structures"

    structure_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(160))
    type_id: Mapped[int | None] = mapped_column(BigInteger)
    system_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    tax: Mapped[float] = mapped_column(Float, default=0.0)            # facility tax, %
    me_rig: Mapped[str] = mapped_column(String(4), default="t2")      # none | t1 | t2
    te_rig: Mapped[str] = mapped_column(String(4), default="t2")
    research_rig: Mapped[str] = mapped_column(String(4), default="none", server_default="none")  # ME/TE research rigs
    rig_families: Mapped[str] = mapped_column(Text, default="")       # JSON list; "" = all
    pinned_manufacturing: Mapped[bool] = mapped_column(Boolean, default=False)
    pinned_reaction: Mapped[bool] = mapped_column(Boolean, default=False)
    pinned_research: Mapped[bool] = mapped_column(Boolean, default=False)
    added_by_hand: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MfgProject(Base):
    """A saved build: its items (with ME/TE, runs, copy or original...) and settings."""
    __tablename__ = "mfg_projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(36), default="", index=True)   # the account that owns it
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="")
    data: Mapped[str] = mapped_column(Text, default="{}")             # JSON
    is_draft: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MfgPriceNote(Base):
    """A price you set by hand, kept with its history: what a product sells for (capital
    hulls have no Jita market) or what a blueprint copy costs per run. The newest one for
    a (kind, type) is the one used."""
    __tablename__ = "mfg_price_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(8), index=True)        # sell | bpc
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)    # the product
    value: Mapped[float] = mapped_column(Float)                     # ISK (bpc: per run)
    note: Mapped[str] = mapped_column(String(200), default="")
    set_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MfgTask(Base):
    """A to-do from a build, e.g. haul these items from one stockpile to another."""
    __tablename__ = "mfg_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), default="haul")
    title: Mapped[str] = mapped_column(String(200), default="")
    from_label: Mapped[str] = mapped_column(String(200), default="")
    from_system: Mapped[str] = mapped_column(String(64), default="")
    to_label: Mapped[str] = mapped_column(String(200), default="")
    to_system: Mapped[str] = mapped_column(String(64), default="")
    items: Mapped[str] = mapped_column(Text, default="[]")        # JSON [{type_id, name, qty}]
    volume: Mapped[float] = mapped_column(Float, default=0.0)     # m3
    value: Mapped[float] = mapped_column(Float, default=0.0)      # ISK
    project: Mapped[str] = mapped_column(String(120), default="")   # its name, for showing
    project_id: Mapped[int | None] = mapped_column(Integer, index=True)   # None: the unsaved build
    owner_id: Mapped[str] = mapped_column(String(36), default="", index=True)
    status: Mapped[str] = mapped_column(String(8), default="open", index=True)  # open | done
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    done_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # For closing itself: the destination stockpile and what it held when the task was
    # made; done once it holds that plus what was hauled.
    to_watch_id: Mapped[int | None] = mapped_column(Integer)
    to_site_id: Mapped[int | None] = mapped_column(BigInteger)    # structure hauled to
    baseline: Mapped[str] = mapped_column(Text, default="{}")     # JSON {type_id: qty}
    done_how: Mapped[str] = mapped_column(String(12), default="")  # "" | by hand | arrived


class SdeTypeMaterial(Base):
    """What an item reprocesses into (per portion), from CCP's static data. Used for
    unrefined (alchemy) reactions."""
    __tablename__ = "sde_type_materials"

    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    material_type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    quantity: Mapped[int] = mapped_column(Integer)


class HomeDepth(Base):
    """The sell orders for an item in the home market (manufacturing's Fountain market):
    price and volume, cheapest first, to price buying a build's materials there. An item
    looked up and not for sale there has an empty list."""
    __tablename__ = "home_depth"

    location_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    levels: Mapped[str] = mapped_column(Text, default="[]")      # JSON [[price, volume], ...]
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MarketDepth(Base):
    """The cheapest Jita 4-4 sell orders for an item (price, volume), cheapest first, to
    price buying a large quantity."""
    __tablename__ = "market_depth"

    type_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    levels: Mapped[str] = mapped_column(Text, default="[]")      # JSON [[price, volume], ...]
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
