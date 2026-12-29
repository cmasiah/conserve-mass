"""Hauling v2 intake: the recent contracts as v2 sees them. Read-only apart from queueing
the purchase ping; the current Hauls intake keeps grouping jobs until v2 takes over."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import Contract
from app.services.hauling_v2 import customers, triage
from app.services.hauling_v2.pricing import Settings, load_settings

WINDOW_DAYS = 30


def exposure(db: Session) -> float:
    """Collateral held right now: couriers accepted and not yet delivered."""
    rows = db.scalars(select(Contract.collateral_isk).where(Contract.type == "courier",
                                                           Contract.status == "in_progress"))
    return float(sum(v or 0.0 for v in rows))


def sweep(db: Session, s: Settings | None = None, days: int = WINDOW_DAYS) -> list[tuple]:
    """[(contract, who, triage)] for every recent contract v2 has an opinion on, newest
    first. Contracts that are none of its business (ignored) are left out."""
    from app.services import bulk, corps
    s = s or load_settings(db)
    home = corps.home_corp(db)
    home_id = home.corporation_id if home else None
    allowed = bulk._allowed(db)
    held = exposure(db)
    out = []
    rows = db.scalars(select(Contract).where(Contract.date_issued >= utcnow() - timedelta(days=days))
                      .order_by(Contract.date_issued.desc()))
    for c in rows:
        who = customers.profile_of(db, c, allowed)
        t = triage.triage(c, who, home_corp_id=home_id, exposure_isk=held, s=s)
        if t.lane != triage.LANE_IGNORED:
            out.append((c, who, t))
    return out


def inbox(db: Session, s: Settings | None = None) -> list[tuple]:
    """What needs the owner: purchases that arrived, untrusted or outside senders, couriers
    over a cap."""
    return [row for row in sweep(db, s) if row[2].needs_owner]

