"""Fountain system names for the quote forms and the /freight pickers."""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import MapSystem

REGION = "Fountain"


def fountain_system(db: Session, name: str) -> MapSystem | None:
    n = (name or "").strip()
    if not n:
        return None
    return db.scalars(select(MapSystem).where(func.lower(MapSystem.name) == n.lower(),
                                              MapSystem.region_name == REGION)).first()


def fountain_names(db: Session, prefix: str = "", limit: int = 25) -> list[str]:
    stmt = select(MapSystem.name).where(MapSystem.region_name == REGION)
    if prefix.strip():
        stmt = stmt.where(func.lower(MapSystem.name).like(prefix.strip().lower() + "%"))
    return list(db.scalars(stmt.order_by(MapSystem.name).limit(limit)))
