"""Hauling v2 Ledger: every finished job and saved quote with the three prices frozen when
it was done, and the totals for a period.

A finished courier or bulk job is frozen once: what was paid, what the competitor and the
rate card would have charged that day, the fuel (what you booked, else the plan's) and the
rule the engine would have used. It is never recalculated afterwards.
"""
from __future__ import annotations

import json
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import BulkCost, BulkJob, Contract, HaulCreditEntry, HaulCustomerGroup, HaulPriceSnapshot
from app.services import jump
from app.services.hauling_v2 import customers, pricing, quoting, snapshots
from app.services.hauling_v2.planner import PlanError

SKIP_KEY = "hv2:ledger_skip"          # jobs that couldn't be priced (unknown route): not retried every sync
LOOK_BACK_DAYS = 120
PERIODS = ((30, "30 days"), (90, "90 days"), (0, "All"))


def _frozen(db: Session) -> tuple[set[int], set[int]]:
    rows = db.execute(select(HaulPriceSnapshot.contract_id, HaulPriceSnapshot.job_id)
                      .where(HaulPriceSnapshot.source == "job")).all()
    return {c for c, _j in rows if c}, {j for _c, j in rows if j}


def _stamp(db: Session, quote: pricing.Quote, *, paid: float, fuel: float, at, label: str, group_id=None,
           contract_id=None, job_id=None) -> HaulPriceSnapshot:
    row = snapshots.record(db, quote, label=label, contract_id=contract_id, job_id=job_id, group_id=group_id)
    data = json.loads(row.data)
    data.update(engine_price=quote.price, paid=paid, plan_fuel=quote.fuel)
    row.price, row.fuel, row.data = paid, fuel or quote.fuel, json.dumps(data)
    if at is not None:
        row.created_at = at
    db.flush()
    return row


def freeze(db: Session, limit: int = 25, s: pricing.Settings | None = None) -> int:
    """Freeze finished couriers and paid-for bulk jobs that have no snapshot yet. Returns
    how many were written; at most `limit` a call, so a sync never stalls on a backlog."""
    s = s or pricing.load_settings(db)
    since = utcnow() - timedelta(days=LOOK_BACK_DAYS)
    done_c, done_j = _frozen(db)
    skip = set(jump._get_json(db, SKIP_KEY, []) or [])
    wrote, skipped = 0, False
    couriers = db.scalars(select(Contract).where(Contract.type == "courier", Contract.status == "finished",
                                                 Contract.date_completed >= since).order_by(Contract.date_completed))
    for c in couriers:
        key = f"c{c.contract_id}"
        if wrote >= limit or c.contract_id in done_c or key in skip:
            continue
        a, b = c.start_location, c.end_location
        if not (a and b and a.system_name and b.system_name):
            continue                                  # not resolved yet: try again later
        who = customers.profile_of(db, c)
        try:
            quote, _plan = quoting.courier(db, a.system_name, b.system_name, c.volume_m3 or 0.0,
                                           collateral=c.collateral_isk or 0.0, tier=who.tier, discount=who.discount, s=s,
                                           live=False)                  # already flown: price it as it was
        except PlanError:
            skip.add(key)
            skipped = True
            continue
        booked = sum(r.fuel_isk or 0.0 for r in db.scalars(select(BulkCost).where(
            BulkCost.contract_id == c.contract_id, BulkCost.kind != "auto")))
        _stamp(db, quote, paid=c.reward_isk or 0.0, fuel=booked, at=c.date_completed, group_id=who.group_id,
               label=f"{who.name} · {a.system_name} → {b.system_name} · {c.volume_m3 or 0:,.0f} m³",
               contract_id=c.contract_id)
        wrote += 1
    jobs = db.scalars(select(BulkJob).where(BulkJob.status.in_(("delivered", "closed")),
                                            BulkJob.last_issued_at >= since).order_by(BulkJob.last_issued_at))
    for job in jobs:
        key = f"j{job.id}"
        if wrote >= limit or job.id in done_j or key in skip:
            continue
        r = quoting.reprice_job(db, job, s=s)
        if r["charged"] <= 0:
            continue                                  # no price agreed yet: wait for it
        if r["quote"] is None:
            skip.add(key)
            skipped = True
            continue
        who = customers.profile_of(db, job.live[0]) if job.live else None
        _stamp(db, r["quote"], paid=r["charged"], fuel=r["booked_fuel"], at=job.delivered_at or job.last_issued_at,
               label=f"{job.requester} · {' + '.join(n for n, _m in r['pickups'])} → {r['hub']} · {job.m3:,.0f} m³",
               job_id=job.id, group_id=who.group_id if who else None)
        wrote += 1
    if skipped:
        jump._set_json(db, SKIP_KEY, sorted(skip))
    return wrote + true_up(db)


def true_up(db: Session) -> int:
    """A job's row was written when it was delivered, at the reward agreed. The return contract
    can be accepted later, and for less (a discount when the goods went back): the row follows
    what was really paid. Returns how many rows changed."""
    changed = 0
    for row in db.scalars(select(HaulPriceSnapshot).where(HaulPriceSnapshot.source == "job", HaulPriceSnapshot.job_id.is_not(None))):
        job = db.get(BulkJob, row.job_id)
        if job is None or job.paid_isk is None or abs((row.price or 0.0) - job.earned_isk) < 0.5:
            continue
        data = json.loads(row.data or "{}")
        data["paid"] = job.earned_isk
        row.price, row.data = job.earned_isk, json.dumps(data)
        changed += 1
    if changed:
        db.flush()
    return changed


def rows(db: Session, days: int = 30) -> list[dict]:
    """One row per job or quote, newest first: the three prices with the gaps, fuel, profit."""
    q = select(HaulPriceSnapshot).order_by(HaulPriceSnapshot.created_at.desc(), HaulPriceSnapshot.id.desc())
    if days:
        q = q.where(HaulPriceSnapshot.created_at >= utcnow() - timedelta(days=days))
    out = []
    for snap in db.scalars(q):
        row = snapshots.strip(snap)
        row.update(id=snap.id, at=snap.created_at, label=snap.label, kind=snap.kind, source=snap.source, snap=snap,
                   href=(f"/contracts/{snap.contract_id}" if snap.contract_id
                         else f"/contracts/bulk/{snap.job_id}" if snap.job_id else None))
        out.append(row)
    return out


def totals(found: list[dict]) -> dict:
    """Period totals. Money counts jobs only; a saved quote was never paid."""
    jobs = [r["snap"] for r in found if r["source"] == "job"]
    t = snapshots.totals(jobs)
    t["quotes"] = len(found) - len(jobs)
    return t


def credit(db: Session) -> list[dict]:
    """The private credit ledger, newest first."""
    out = []
    for e in db.scalars(select(HaulCreditEntry).order_by(HaulCreditEntry.created_at.desc()).limit(200)):
        group = db.get(HaulCustomerGroup, e.group_id)
        out.append({"at": e.created_at, "who": group.display_name if group else f"Customer {e.group_id}", "entry": e})
    return out
