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
from datetime import datetime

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
