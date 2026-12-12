"""Hauling v2 price snapshots: the three prices frozen when a price is set, for the job
strip and the Ledger. A snapshot is written once and never recalculated."""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import HaulPriceSnapshot
from app.services.hauling_v2.pricing import Quote


def record(db: Session, quote: Quote, *, label: str = "", contract_id: int | None = None,
           job_id: int | None = None, group_id: int | None = None, source: str = "job",
           who: dict | None = None) -> HaulPriceSnapshot:
    """`who`: for a Discord quote, {discord_user_id, character_id, pickup, dest, m3, collateral}."""
    row = HaulPriceSnapshot(kind=quote.kind, source=source, contract_id=contract_id, job_id=job_id, **(who or {}),
                            group_id=group_id, label=label[:160], price=quote.price,
                            competitor=quote.competitor, competitor_source=quote.competitor_source,
                            rate_card=quote.rate_card, fuel=quote.fuel, rule=quote.rule,
                            data=json.dumps(quote.snapshot()))
    db.add(row)
    db.flush()
    return row


def latest(db: Session, *, contract_id: int | None = None, job_id: int | None = None) -> HaulPriceSnapshot | None:
    q = select(HaulPriceSnapshot).order_by(HaulPriceSnapshot.created_at.desc(), HaulPriceSnapshot.id.desc())
    if contract_id is not None:
        q = q.where(HaulPriceSnapshot.contract_id == contract_id)
    if job_id is not None:
        q = q.where(HaulPriceSnapshot.job_id == job_id)
    return db.scalar(q.limit(1))


def strip(row: HaulPriceSnapshot) -> dict:
    """The job strip, private to the owner: YOU · COMPETITOR · gap · RATE CARD · gap."""
    gap = lambda theirs: (row.price / theirs - 1) if theirs else None  # noqa: E731
    return {"you": row.price, "competitor": row.competitor, "competitor_source": row.competitor_source,
            "vs_competitor": gap(row.competitor), "rate_card": row.rate_card,
            "vs_rate_card": gap(row.rate_card), "fuel": row.fuel, "profit": row.price - row.fuel,
            "rule": row.rule}


def totals(rows: list[HaulPriceSnapshot]) -> dict:
    """Ledger totals for a set of snapshots."""
    priced = [r for r in rows if r.price > 0 and r.competitor > 0]
    gaps = [r.price / r.competitor - 1 for r in priced]
    card = [r.price / r.rate_card - 1 for r in priced if r.rate_card > 0]
    return {"count": len(rows),
            "avg_vs_competitor": sum(gaps) / len(gaps) if gaps else None,
            "avg_vs_rate_card": sum(card) / len(card) if card else None,
            "under": sum(1 for g in gaps if g < -0.005), "level": sum(1 for g in gaps if abs(g) <= 0.005),
            "over": sum(1 for g in gaps if g > 0.005),
            # more than 10% under both: money left on the table
            "left_on_table": sum(min(r.competitor, r.rate_card) * 0.9 - r.price for r in priced
                                 if r.rate_card > 0 and r.price < min(r.competitor, r.rate_card) * 0.9),
            "floor_over_competitor": sum(1 for r in priced if r.rule == "floor" and r.price > r.competitor),
            "revenue": sum(r.price for r in rows), "fuel": sum(r.fuel for r in rows),
            "profit": sum(r.price - r.fuel for r in rows)}
