"""Hauling v2 credit ledger (private): what flying one customer's couriers together saved.

Recorded only. When a booked run carried two or more couriers from the same customer, one
entry notes what they paid, the fuel flown for them, the fuel pairing saved against flying
each alone from home, and what the pair would have been quoted as one run. Nothing is
shown to customers or taken off a price; how much of a saving becomes credit is decided
later from these records. A payout made by hand is noted with `refund`.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Contract, HaulCreditEntry, HaulCustomerGroup
from app.services.hauling_v2 import competitors, customers, pricing, quoting
from app.services.hauling_v2.planner import Courier, PlanError

RECORDED, REFUNDED = "recorded", "refunded"


def _holder(db: Session, c: Contract, who: customers.Profile) -> HaulCustomerGroup:
    """The customer group that holds the record; a sender without one gets a plain one."""
    if who.group_id:
        return db.get(HaulCustomerGroup, who.group_id)
    group = customers.create_group(db)
    customers.link(db, group, who.kind, who.entity_id, who.name)
    return group


def record_run(db: Session, run: dict, fuel_isk: float, s: pricing.Settings | None = None) -> list[HaulCreditEntry]:
    """Note the pairing on a run that was just booked with `fuel_isk` of fuel. One entry per
    customer with two or more couriers on it; a run already noted is not noted twice."""
    s = s or pricing.load_settings(db)
    plan_fuel = sum(run["job_fuel"].values()) or 0.0
    if plan_fuel <= 0:
        return []
    scale = fuel_isk / plan_fuel
    by_customer: dict[tuple, list[tuple[Contract, customers.Profile, float]]] = {}
    for ref, share in run["job_fuel"].items():
        what, _, ident = ref.partition(":")
        c = db.get(Contract, int(ident)) if what == "courier" and ident.isdigit() else None
        if c is None or not (c.start_location and c.end_location):
            continue
        who = customers.profile_of(db, c)
        by_customer.setdefault(who.key, []).append((c, who, share))
    out = []
    saved = competitors.saved_map(db)
    for rows in by_customer.values():
        if len(rows) < 2:
            continue
        ref = "couriers:" + "+".join(str(i) for i in sorted(c.contract_id for c, _w, _s in rows))
        group = _holder(db, rows[0][0], rows[0][1])
        if db.scalar(select(HaulCreditEntry.id).where(HaulCreditEntry.group_id == group.id,
                                                      HaulCreditEntry.job_ref == ref)):
            continue
        try:
            planner, _stand_in = quoting.planner_for(db, s)
            jobs = [Courier(f"courier:{c.contract_id}", c.start_location.system_id, c.end_location.system_id,
                            c.volume_m3 or 0.0) for c, _w, _s in rows]
            alone = sum(planner.standalone(j).isk for j in jobs)
            together = planner.couriers(jobs, from_home=True)
        except PlanError:
            continue
        paired = 0.0
        for (c, who, _share), job in zip(rows, jobs):
            route = pricing.route_between(db, c.start_location.system_name, c.end_location.system_name, s)
            if route is None:
                continue
            paired += pricing.courier_quote(route, c.volume_m3 or 0.0, together.job_fuel.get(job.ref, 0.0),
                                            collateral=c.collateral_isk or 0.0, tier=who.tier, discount=who.discount,
                                            saved=saved, s=s).total
        entry = HaulCreditEntry(group_id=group.id, job_ref=ref, kind=RECORDED, amount=0.0,
                                paid=sum(c.reward_isk or 0.0 for c, _w, _s in rows),
                                fuel_flown=sum(share for _c, _w, share in rows) * scale,
                                fuel_saved=max(0.0, alone - together.isk), paired_quote=paired,
                                note=f"{len(rows)} couriers flown together")
        db.add(entry)
        out.append(entry)
    db.flush()
    return out


def refund(db: Session, group_id: int, amount: float, note: str = "") -> HaulCreditEntry | None:
    """A payout made in ISK instead of credit."""
    if db.get(HaulCustomerGroup, group_id) is None or amount <= 0:
        return None
    entry = HaulCreditEntry(group_id=group_id, kind=REFUNDED, amount=amount, note=note.strip()[:200] or None)
    db.add(entry)
    db.flush()
    return entry


def summary(db: Session) -> list[dict]:
    """Per customer: runs noted, what pairing saved, what was paid back by hand."""
    rows: dict[int, dict] = {}
    for e in db.scalars(select(HaulCreditEntry)):
        r = rows.setdefault(e.group_id, {"group_id": e.group_id, "runs": 0, "saved": 0.0, "refunded": 0.0, "paid": 0.0})
        if e.kind == RECORDED:
            r["runs"] += 1
            r["saved"] += e.fuel_saved or 0.0
            r["paid"] += e.paid or 0.0
        elif e.kind == REFUNDED:
            r["refunded"] += e.amount or 0.0
    for r in rows.values():
        group = db.get(HaulCustomerGroup, r["group_id"])
        r["who"] = group.display_name if group else f"Customer {r['group_id']}"
    return sorted(rows.values(), key=lambda r: -r["saved"])
