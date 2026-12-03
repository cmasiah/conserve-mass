"""Where hauling revenue comes from: one line per delivered courier and per bulk-job
payment, so the dashboard's revenue and volume figures can be traced item by item.

Counting rules:
- Couriers: the reward, when the contract completes.
- Bulk jobs paid upfront (the requester put ISK on the contracts, e.g. Gotime): the
  reward lands in the corp wallet when the corp accepts each contract, so it counts then,
  whatever the return contract later pays (often 0 ISK).
- Bulk jobs priced after (0-ISK contracts, e.g. Small Industries): the price of the
  return item exchange, when the requester accepts it (or the agreed reward you entered,
  once the job is marked delivered).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BulkJob, Contract
from app.models.couriers import FINISHED_EX
from app.services.customers import FINISHED


@dataclass
class Line:
    kind: str                  # courier | upfront | return
    when: datetime
    isk: float
    customer: str
    customer_id: int | None
    what: str                  # route or job title
    href: str
    m3: float = 0.0
    value: float = 0.0         # collateral / goods value moved


def bulk_events(db: Session, since: datetime | None = None) -> list[tuple[datetime, float, BulkJob]]:
    """(when, ISK, job) for bulk-job earnings since a date."""
    out = []
    for job in db.scalars(select(BulkJob).where(BulkJob.status != "closed")):
        if job.price_mode == "upfront":
            for c in job.live:
                when = c.date_completed or c.date_accepted
                if c.status in FINISHED_EX and c.reward_isk and when:
                    out.append((when, c.reward_isk, job))
        elif job.status == "delivered" and job.agreed_reward_isk:
            when = job.paid_at or job.delivered_at
            if when:
                out.append((when, job.agreed_reward_isk, job))
    return [e for e in out if since is None or e[0] >= since]


def _who(c_or_job) -> tuple[str, int | None]:
    cust = c_or_job.customer
    name = (cust.corporation_name or cust.name) if cust else None
    return name or "Unknown", getattr(cust, "character_id", None)


def lines(db: Session, since: datetime | None = None) -> list[Line]:
    out: list[Line] = []
    q = select(Contract).where(Contract.type == "courier", Contract.status.in_(FINISHED))
    if since is not None:
        q = q.where(Contract.date_completed >= since)
    for c in db.scalars(q):
        if not c.date_completed:
            continue
        who, cid = _who(c)
        a = c.start_location.system_name if c.start_location else "?"
        b = c.end_location.system_name if c.end_location else "?"
        out.append(Line("courier", c.date_completed, c.reward_isk or 0, who, cid,
                        f"{a} → {b}", f"/contracts/{c.contract_id}",
                        c.volume_m3 or 0, c.collateral_isk or 0))
    per_job: dict[int, Line] = {}
    for when, isk, job in bulk_events(db, since):
        who, cid = _who(job)
        line = per_job.get(job.id)
        if line is None:
            delivered = job.status == "delivered"
            line = per_job[job.id] = Line(
                "upfront" if job.price_mode == "upfront" else "return", when, 0.0, who, cid,
                job.title or f"Bulk job #{job.id}", f"/contracts/bulk/{job.id}",
                job.m3 if delivered else 0.0,
                (job.return_collateral_isk or job.value_isk) if delivered else 0.0)
        line.isk += isk
        line.when = max(line.when, when)
    out.extend(per_job.values())
    out.sort(key=lambda r: r.when, reverse=True)
    return out


def moved(db: Session, since: datetime | None = None) -> tuple[float, float]:
    """(m³, collateral/value) moved: delivered couriers plus delivered bulk jobs."""
    q = select(Contract).where(Contract.type == "courier", Contract.status.in_(FINISHED))
    if since is not None:
        q = q.where(Contract.date_completed >= since)
    m3 = value = 0.0
    for c in db.scalars(q):
        m3 += c.volume_m3 or 0
        value += c.collateral_isk or 0
    for job in db.scalars(select(BulkJob).where(BulkJob.status == "delivered")):
        if since is None or (job.delivered_at and job.delivered_at >= since):
            m3 += job.m3
            value += job.return_collateral_isk or job.value_isk
    return m3, value


def summarize(rows: list[Line]) -> dict:
    by_kind: dict[str, dict] = {}
    by_customer: dict[str, dict] = {}
    for r in rows:
        k = by_kind.setdefault(r.kind, {"count": 0, "isk": 0.0, "m3": 0.0})
        k["count"] += 1
        k["isk"] += r.isk
        k["m3"] += r.m3
        c = by_customer.setdefault(r.customer, {"count": 0, "isk": 0.0, "id": r.customer_id})
        c["count"] += 1
        c["isk"] += r.isk
    total = sum(r.isk for r in rows)
    customers = sorted(by_customer.items(), key=lambda kv: -kv[1]["isk"])
    return {"total": total, "by_kind": by_kind, "customers": customers}


def fuel_cost(db: Session, since: datetime | None = None) -> float:
    """Jump fuel booked from the trips you marked done in the haul planner, priced at
    Jita buy when they were booked. An estimate: couriers flown outside the planner
    aren't in it."""
    from sqlalchemy import func

    from app.models import BulkCost
    q = select(func.coalesce(func.sum(BulkCost.fuel_isk), 0))
    if since is not None:
        q = q.where(BulkCost.at >= since)
    return float(db.scalar(q) or 0)


def daily(db: Session, now: datetime, days: int = 30) -> list[dict]:
    """Per day for the last `days` days (the last one is today): m³ delivered and ISK
    earned, from the same events the dashboard totals count."""
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    out = [{"day": start + timedelta(days=i), "m3": 0.0, "isk": 0.0} for i in range(days)]

    def put(when, m3=0.0, isk=0.0):
        if when is None or when < start:
            return
        i = min((when - start).days, days - 1)
        out[i]["m3"] += m3
        out[i]["isk"] += isk
    for c in db.scalars(select(Contract).where(
            Contract.type == "courier", Contract.status.in_(FINISHED),
            Contract.date_completed >= start)):
        put(c.date_completed, c.volume_m3 or 0, c.reward_isk or 0)
    for when, isk, _job in bulk_events(db, start):
        put(when, 0.0, isk)
    for job in db.scalars(select(BulkJob).where(BulkJob.status == "delivered",
                                                BulkJob.delivered_at >= start)):
        put(job.delivered_at, job.m3)
    for key in ("m3", "isk"):
        peak = max((d[key] for d in out), default=0) or 1
        for d in out:
            d[key + "_pct"] = round(100 * d[key] / peak)
    return out
