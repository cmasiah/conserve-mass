"""Cherry Repository: one other corp's blueprint copies and hangar stock, kept entirely
apart from the shared Blueprint / Asset tables so nothing leaks into the other pages."""
from datetime import datetime

from sqlalchemy import BigInteger, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, UTCDateTime, utcnow


class CherryBlueprint(Base):
    __tablename__ = "cherry_blueprints"

    item_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)
    quantity: Mapped[int] = mapped_column(Integer)            # -1 original, -2 copy, >0 stack
    material_efficiency: Mapped[int] = mapped_column(Integer, default=0)
    time_efficiency: Mapped[int] = mapped_column(Integer, default=0)
    runs: Mapped[int] = mapped_column(Integer, default=-1)
    division: Mapped[int | None] = mapped_column(Integer)     # hangar division 1-7, if known
    place: Mapped[str] = mapped_column(String(200), default="")   # container path
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class CherryAsset(Base):
    """Items sitting in the corp's hangar divisions (blueprints are listed apart)."""
    __tablename__ = "cherry_assets"

    item_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    type_id: Mapped[int] = mapped_column(BigInteger, index=True)
    quantity: Mapped[int] = mapped_column(BigInteger)
    division: Mapped[int | None] = mapped_column(Integer)
    place: Mapped[str] = mapped_column(String(200), default="")
    source: Mapped[str] = mapped_column(String(8), default="esi", server_default="esi")   # esi | paste
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
