"""Haul pricing (hauls redesign, phase 4): what a bulk job has cost so far, what the rest
should cost, and what to charge.

- Each trip you mark done in the haul planner is recorded against the jobs it carried
  (BulkCost): fuel at Jita buy, your ISK per JF jump and the risk share of the cargo
  value, split between jobs by the m3 each had aboard (risk by each job's own value).
- The rest of a job is estimated by planning its uncleared pickups from home.
- Quote = spent + rest, with the markup ladder. Paid-upfront jobs show profit instead.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import BulkCost, BulkJob, Contract
from app.services.bulk_plan import LADDER, price_breakdown


def _job_shares(db: Session, stops: list[tuple[int, float]], job_ids: list[int],
                courier_ids: list[int] | None = None, custom: dict | None = None) -> dict[tuple, dict]:
    """{("job", id) | ("courier", contract id) | ("custom", 0): {m3, value}} moved on a
    trip: per pickup, the m3 loaded there split by the contracts at that structure."""
    from app.services.haul_plan import stops_for
    by_key = {s.key: s for s in stops_for(db, job_ids, courier_ids, custom)}
    out: dict[tuple, dict] = {}
    for key, m3 in stops:
        s = by_key.get(key)
        if s is None:
            continue
        if s.custom:
            r = out.setdefault(("custom", 0), {"m3": 0.0, "value": 0.0})
            r["m3"] += m3
            r["value"] += s.value
            continue
        if s.m3 <= 0:
            continue
        frac = min(1.0, m3 / s.m3)
        for cid in s.contracts:
            c = db.get(Contract, cid)
            if c is None:
                continue
            if c.job_id is not None:
                k, val = ("job", c.job_id), c.value_isk or 0
            else:
                k, val = ("courier", cid), c.collateral_isk or 0
            r = out.setdefault(k, {"m3": 0.0, "value": 0.0})
            r["m3"] += (c.volume_m3 or 0) * frac
            r["value"] += val * frac
    return out


def record_trip(db: Session, kind: str, fuel_by_type: dict[str, int], jumps: int,
                stops: list[tuple[int, float]], job_ids: list[int], note: str | None = None,
                courier_ids: list[int] | None = None, custom: dict | None = None) -> list[BulkCost]:
    """Book a flown trip's cost against what it carried: bulk jobs, couriers (a row per
    contract) or a one-off run (no contract). A trip home (no cargo) is split between the
    session's jobs and couriers by their size."""
    p = price_breakdown(db, {"fuel_by_type": fuel_by_type, "jumps": jumps}, 0, 0)
    shares = _job_shares(db, stops, job_ids, courier_ids, custom)
    if not shares:                                  # the leg home: by size
        for j in (db.get(BulkJob, i) for i in job_ids):
            if j is not None and j.m3:
                shares[("job", j.id)] = {"m3": j.m3, "value": 0.0}
        for c in (db.get(Contract, i) for i in (courier_ids or [])):
            if c is not None and c.volume_m3:
                shares[("courier", c.contract_id)] = {"m3": c.volume_m3, "value": 0.0}
        if custom and custom.get("sys") and float(custom.get("m3") or 0):
            shares[("custom", 0)] = {"m3": float(custom["m3"]), "value": 0.0}
        if not shares and custom and custom.get("sys"):
            shares[("custom", 0)] = {"m3": 1.0, "value": 0.0}
    total_m3 = sum(r["m3"] for r in shares.values()) or 1
    rows = []
    for (what, ident), r in shares.items():
        f = r["m3"] / total_m3
        row = BulkCost(job_id=ident if what == "job" else None,
                       contract_id=ident if what == "courier" else None,
                       at=utcnow(), kind=kind, m3=r["m3"] if kind == "trip" else 0.0,
                       value=r["value"], jumps=round(jumps * f),
                       fuel_isk=p["fuel_isk"] * f, time_isk=p["time_isk"] * f,
                       risk_isk=p["risk_pct"] / 100 * r["value"], note=note)
        db.add(row)
        rows.append(row)
    db.flush()
    return rows


def spent(job: BulkJob) -> dict:
    rows = job.costs
    return {"rows": rows, "total": sum(r.total for r in rows),
            "fuel": sum(r.fuel_isk for r in rows), "time": sum(r.time_isk for r in rows),
            "risk": sum(r.risk_isk for r in rows), "m3": sum(r.m3 for r in rows),
            "jumps": sum(r.jumps for r in rows)}


def estimate_rest(db: Session, job: BulkJob) -> dict | None:
    """Plan this job's uncleared pickups from home (AC2E-3) to its destination with every
    ready JF, and price it. None when nothing is left or it can't be planned."""
    from app.services import bulk
    from app.services import haul_plan as hp
    from app.services import jump as jsvc
    stops = [s for s in hp.stops_for(db, [job.id]) if s.m3 > 0]
    hubs = bulk.hub_systems(db)
    pilots = [p for p in jsvc.profiles(db, enabled_only=True) if p.ready]
    dest = job.dest_system_id or (hubs[1].system_id if len(hubs) > 1 else None)
    if not stops or not pilots or not dest or not hubs:
        return None
    data = hp.plan(db, hp.Options(stops=stops, dest_id=dest, pilots=pilots,
                                  start={p.character_id: hubs[0].system_id for p in pilots}))
    if not data.get("trips"):
        return None
    m3 = sum(s.m3 for s in stops)
    out = price_breakdown(db, data["totals"], sum(s.value for s in stops), m3)
    out["trips"] = data["totals"]["trips"]
    out["unreachable"] = data["unreachable"]
    return out


def quote(db: Session, job: BulkJob) -> dict:
    """Spent + rest, the ladder on that, and for paid-upfront jobs the profit."""
    s = spent(job)
    rest = estimate_rest(db, job)
    cost = s["total"] + (rest["total"] if rest else 0)
    m3 = job.m3 or 1
    reward = job.upfront_isk if job.price_mode == "upfront" else (job.agreed_reward_isk or 0)
    return {"spent": s, "rest": rest, "cost": cost,
            "ladder": [{"pct": pct, "charge": cost * (1 + pct / 100),
                        "per_m3": cost * (1 + pct / 100) / m3} for pct in LADDER],
            "reward": reward, "profit": reward - cost if reward else None,
            "upfront": job.price_mode == "upfront" or job.price_type == "upfront"}
