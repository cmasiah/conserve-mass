"""Haul pricing (hauls redesign, phase 4): what a bulk job has cost so far, what the rest
should cost, and what to charge.

- Each trip you mark done in the haul planner is recorded against the jobs it carried
  (BulkCost): fuel at Jita buy, your ISK per JF jump and the risk share of the cargo
  value, split between jobs by the m3 each had aboard (risk by each job's own value).
- The rest of a job is estimated by planning its uncleared pickups from home.
- Quote = spent + rest, with the markup ladder. Paid-upfront jobs show profit instead.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import BulkCost, BulkJob, Contract
from app.services.bulk_plan import LADDER, price_breakdown


def _job_shares(db: Session, stops: list[tuple[int, float]], job_ids: list[int],
                courier_ids: list[int] | None = None, custom: dict | None = None) -> dict[tuple, dict]:
    """{("job", id) | ("courier", contract id) | ("custom", 0): {m3, value}} moved on a
    trip: per pickup, the m3 loaded there split by the contracts at that structure."""
    from app.services.haul_plan import stops_for
    by_key = {s.key: s for s in stops_for(db, job_ids, courier_ids, custom, any_status=True)}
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
    # A booked trip replaces the automatic estimate made when the courier completed.
    for cid in {ident for (what, ident) in shares if what == "courier"}:
        for old in db.scalars(select(BulkCost).where(BulkCost.contract_id == cid, BulkCost.kind == "auto")):
            db.delete(old)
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


def route_line(data: dict) -> list[dict]:
    """The plan as a short list of legs for the job page: where the fleet loads, where it
    drops, how much."""
    out = []
    for tr in data.get("trips", []):
        loads = [s for s in tr["steps"] if s["kind"] == "load"]
        unl = next((s for s in tr["steps"] if s["kind"] == "unload"), None)
        jumps = [s for s in tr["steps"] if s["kind"] == "jump"]
        if tr["kind"] == "home":
            out.append({"what": "Home", "to": jumps[-1]["to"] if jumps else None, "m3": 0, "jumps": len(jumps)})
            continue
        frm = loads[0]["at"] if loads else (jumps[0]["frm"] if jumps else None)
        out.append({"what": "Haul", "frm": frm, "to": tr.get("dest") or (unl or {}).get("at"),
                    "m3": tr["m3"], "jfs": len([j for j in tr["jfs"] if j["m3"] > 0]) or 1,
                    "jumps": len(jumps)})
    return out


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
    # The same plan the Haul planner opens with: each pickup to its own drop-off, from
    # home and back, so the job's cost here matches what the planner shows.
    data = hp.plan_multi(db, hp.Options(stops=stops, dest_id=dest, end_id=hubs[0].system_id, pilots=pilots,
                                        start={p.character_id: hubs[0].system_id for p in pilots}))
    if not data.get("trips"):
        return None
    m3 = sum(s.m3 for s in stops)
    out = price_breakdown(db, data["totals"], sum(s.value for s in stops), m3)
    out["trips"] = data["totals"]["trips"]
    out["pilots"] = list(dict.fromkeys(j["pilot"] for tr in data["trips"] for j in tr["jfs"]))
    out["route"] = route_line(data)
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


def auto_estimate_couriers(db: Session, limit: int = 5, days: int = 60) -> int:
    """Couriers that finished without a booked trip get an estimated cost: you jump from
    home to the pickup, deliver, and jump home, with the first ready JF. Booked as kind
    "auto"; pressing Trip done in the haul planner replaces it. Returns how many it made."""
    from app.models.couriers import FINISHED_EX  # noqa: F401  (statuses: see customers.FINISHED)
    from app.services import bulk, jump as jsvc
    from app.services import haul_plan as hp
    from app.services.customers import FINISHED
    hubs = bulk.hub_systems(db)
    pilots = [p for p in jsvc.profiles(db, enabled_only=True) if p.ready][:1]
    if not hubs or not pilots:
        return 0
    home = hubs[0].system_id
    have = set(db.scalars(select(BulkCost.contract_id).where(BulkCost.contract_id.is_not(None))))
    since = utcnow() - timedelta(days=days)
    todo = [c for c in db.scalars(select(Contract).where(
        Contract.type == "courier", Contract.status.in_(FINISHED), Contract.date_completed >= since)
        .order_by(Contract.date_completed)) if c.contract_id not in have]
    # Couriers between the same two systems, finished within a day of each other, were one
    # run: one jump out and back for all of them, the cost split by m³.
    groups: list[list[Contract]] = []
    for c in todo:
        key = (c.start_location.system_id if c.start_location else None,
               c.end_location.system_id if c.end_location else None)
        for g in groups:
            g0 = g[-1]
            if key == (g0.start_location.system_id if g0.start_location else None,
                       g0.end_location.system_id if g0.end_location else None) \
                    and c.date_completed - g0.date_completed <= timedelta(hours=24):
                g.append(c)
                break
        else:
            groups.append([c])
    made = 0
    for g in groups[:limit]:
        end = g[0].end_location.system_id if g[0].end_location else None
        stops = hp.stops_for(db, [], [c.contract_id for c in g], any_status=True)
        data = None
        if end and stops:
            try:
                data = hp.plan(db, hp.Options(stops=stops, dest_id=end, end_id=home,
                                              start={pilots[0].character_id: home}, pilots=pilots))
            except Exception:  # noqa: BLE001 — an estimate must never break the sync
                continue
        if not data or not data.get("trips"):
            for c in g:
                db.add(BulkCost(contract_id=c.contract_id, at=c.date_completed, kind="auto", note="no route to estimate"))
            continue
        m3 = sum(c.volume_m3 or 0 for c in g)
        p = price_breakdown(db, data["totals"], 0, m3)
        if not p["fuel_priced"]:
            continue                                # no isotope price yet: try again next sync
        for c in g:
            f = (c.volume_m3 or 0) / m3 if m3 else 1 / len(g)
            db.add(BulkCost(contract_id=c.contract_id, at=c.date_completed, kind="auto", m3=c.volume_m3 or 0,
                            value=c.collateral_isk or 0, jumps=round(p["jumps"] * f), fuel_isk=p["fuel_isk"] * f,
                            time_isk=p["time_isk"] * f, risk_isk=p["risk_pct"] / 100 * (c.collateral_isk or 0),
                            note=("estimate: from home, there and back" + (f" (one run for {len(g)} couriers)" if len(g) > 1 else ""))))
            made += 1
    db.flush()
    return made
