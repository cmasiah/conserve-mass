"""Hauling v2 competitor quotes: the table behind "what would they have charged?".

Quotes used to live in code and in a setting saved from the old Quote page. They were copied
into the table once (SEED_ROUTES and the saved setting); the table is the only list now.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import HaulCompetitorQuote
from app.services.hauling_v2.pricing import _rk

# Quotes the app shipped with, copied into the table the first time it is read (same price either
# direction). Volume (m3) behind a quote, where known, goes in the note column.
SEED_ROUTES: list[tuple[str, str, float]] = [
    ("AC2E-3", "C-N4OD", 43_888_800), ("B32-14", "C-N4OD", 30_000_000), ("3WE-KY", "C-N4OD", 37_124_000),
    ("K8L-X7", "C-N4OD", 35_017_600), ("Y-2ANO", "C-N4OD", 91_916_800),
    ("RE-C26", "6F-H3W", 49_865_600), ("YZS5-4", "YVBE-E", 51_982_400),
    ("9-VO0Q", "NDH-NV", 50_947_200),
    # 2026-12-06, all at 250k m3. The two to C-N4OD sit on the same line as the older ones
    # (about 26M + 3.2M per LY, + about 25M once it takes a second jump); the two that don't
    # touch C-N4OD came in about 21M above it.
    ("LJ-TZW", "C-N4OD", 57_733_600), ("ZUE-NS", "C-N4OD", 84_294_400),
    ("KVN-36", "6F-H3W", 79_868_800), ("TEG-SD", "YVBE-E", 78_396_000),
]
# Volume (m3) behind a built-in quote, where known. Shown on the Quote page so a volume effect
# can be spotted; the price model doesn't use it yet (one route, AC2E-3, read the same from 5k to
# 230k m3, but that is a single route).
SEED_VOLUMES: dict = {frozenset(("b32-14", "c-n4od")): 55_000, frozenset(("y-2ano", "c-n4od")): 100_000,
                            frozenset(("9-vo0q", "ndh-nv")): 300_000,
                            frozenset(("lj-tzw", "c-n4od")): 250_000, frozenset(("zue-ns", "c-n4od")): 250_000,
                            frozenset(("kvn-36", "6f-h3w")): 250_000, frozenset(("teg-sd", "yvbe-e")): 250_000}
LEGACY_ROUTES_KEY = "jfq:competitor_routes"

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
    from app.services.jump import _get_json, _set_json
    if _get_json(db, SEEDED_KEY, False):
        return 0
    volumes = dict(SEED_VOLUMES)
    saved = _get_json(db, LEGACY_ROUTES_KEY, []) or []
    for r in saved:
        if len(r) > 3 and r[3]:
            volumes[_rk(r[0], r[1])] = float(r[3])
    rows = {_rk(a, b): (a, b, f) for a, b, f in SEED_ROUTES}
    for r in saved:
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


def saved_details(db: Session, competitor: str = COMPETITOR_1) -> dict:
    """{route: the newest quote row} (either direction), for showing what a price was quoted
    against: its load, direction, date and note."""
    seed(db)
    out: dict = {}
    for q in db.scalars(select(HaulCompetitorQuote).where(HaulCompetitorQuote.competitor == competitor)
                        .order_by(HaulCompetitorQuote.quoted_on.is_(None).desc(),
                                  HaulCompetitorQuote.quoted_on, HaulCompetitorQuote.id)):
        out[_rk(q.from_system, q.to_system)] = q
    return out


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
