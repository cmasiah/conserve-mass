"""Hauling v2 competitor quotes: the table behind "what would they have charged?".

Quotes used to live in code (jf_pricing.COMPETITOR_ROUTES) and in a setting saved from the
Quote page. They are copied into the table once; the current Quote page keeps its own list
until it is retired, so nothing it shows changes.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import HaulCompetitorQuote
from app.services.hauling_v2.pricing import _rk

COMPETITOR_1 = "Competitor 1"
SEEDED_KEY = "hv2:competitors_seeded"


def add(db: Session, frm: str, to: str, price: float, *, m3: float | None = None,
        quoted_on: datetime | None = None, competitor: str = COMPETITOR_1,
        note: str | None = None) -> HaulCompetitorQuote:
    row = HaulCompetitorQuote(competitor=competitor, from_system=frm.strip(), to_system=to.strip(),
                              price=float(price), m3=m3 or None, quoted_on=quoted_on, note=note)
    db.add(row)
    db.flush()
    return row


def seed(db: Session) -> int:
    """Copy the quotes the app already holds into the table, once. Returns how many."""
    from app.services import jf_pricing
    from app.services.jump import _get_json, _set_json
    if _get_json(db, SEEDED_KEY, False):
        return 0
    volumes = jf_pricing.route_volume_map(db)
    rows = {_rk(a, b): (a, b, f) for a, b, f in jf_pricing.COMPETITOR_ROUTES}
    for r in _get_json(db, jf_pricing.ROUTES_KEY, []) or []:
        rows[_rk(r[0], r[1])] = (r[0], r[1], float(r[2]))
    for key, (a, b, fee) in sorted(rows.items(), key=lambda kv: kv[1]):
        add(db, a, b, fee, m3=volumes.get(key), note="carried over from the Quote page")
    _set_json(db, SEEDED_KEY, True)
    return len(rows)


def ensure_seeded(db: Session) -> None:
    """For pages: do the one-time copy now and save it, so later reads only read. (A page
    that merely looks never commits; without this it would redo the copy on every load.)"""
    from app.services.jump import _get_json
    if not _get_json(db, SEEDED_KEY, False):
        seed(db)
        db.commit()


def saved_map(db: Session, competitor: str = COMPETITOR_1) -> dict:
    """{route: price} for pricing.competitor_price: the newest quote per route, either
    direction. Seeds the table on first use."""
    seed(db)
    out: dict = {}
    rows = db.scalars(select(HaulCompetitorQuote).where(HaulCompetitorQuote.competitor == competitor)
                      .order_by(HaulCompetitorQuote.quoted_on.is_(None).desc(),
                                HaulCompetitorQuote.quoted_on, HaulCompetitorQuote.id))
    for q in rows:
        out[_rk(q.from_system, q.to_system)] = q.price        # later rows overwrite earlier ones
    return out


def history(db: Session, frm: str, to: str) -> list[HaulCompetitorQuote]:
    """Every quote on file for a route, from any competitor, newest first (to see how an
    estimate held up)."""
    key = _rk(frm, to)
    rows = [q for q in db.scalars(select(HaulCompetitorQuote)) if _rk(q.from_system, q.to_system) == key]
    # undated ones (carried over from before dates were kept) count as the oldest
    return sorted(rows, key=lambda q: (q.quoted_on is not None, q.quoted_on or q.created_at, q.id), reverse=True)
