"""Hauling v2 Command Center: the Board, the plan for what is ticked on it, the simulator
and the map.

The Board is one list of everything, grouped by what it needs from the owner:

    NEEDS YOU   purchases that arrived, untrusted or outside senders, couriers over a cap
    READY       jobs to fly (and simulations pinned as expected work)
    IN FLIGHT   what is being hauled now
    DELIVERED   done, awaiting payment or a return contract

Ticking cards builds one run: bulk jobs hub by hub, then the couriers, then home.
"""
from __future__ import annotations

import itertools
import json
from dataclasses import replace
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import BulkCost, BulkJob, Contract, HaulPriceSnapshot, MapGate, MapSystem, SdeType
from app.services import bulk as bulk_svc
from app.services import corps, hauls, jump
from app.services.hauling_v2 import customers, fleet, fuel, intake, packing, pricing, quoting, snapshots, triage
from app.services.hauling_v2.planner import (
    BADGE_ORE, KICKOUT_KEY, TETHER_KEY, Courier, Plan, PlanError, Planner, Stop, marked_systems, settle_refits,
)

LANES = (("needs", "Needs you"), ("ready", "Ready"), ("flight", "In flight"),
         ("back", "Contract back"), ("delivered", "Delivered"))
DELIVERED_DAYS = 3
MAP_REACH_LY = 12.0             # systems shown around home, the hubs and the plan
MAP_MAX = 900
PAIR_MAX = 6                    # couriers tried together for the pairing suggestion
PILL_EXPECTED = "EXPECTED"
PILL_OWN = "OWN STOCK"
PILL_REPACKAGE = "REPACKAGE"


# ------------------------------------------------------------------ the Board

def _route_name(c: Contract) -> str:
    a = c.start_location.system_name if c.start_location else None
    b = c.end_location.system_name if c.end_location else None
    return f"{a or '?'} → {b or '?'}"


def _isk(v: float | None) -> str:
    from app.utils import fmt_isk
    return f"{fmt_isk(v)} ISK" if v else "—"


def _when(d) -> str:
    return d.strftime("%Y-%m-%d %H:%M") if d else "—"


def _contract_tip(c: Contract, who: customers.Profile) -> list[list[str]]:
    """The hover card's rows for a contract tile: route, load, money, dates, who."""
    rows = [["Route", _route_name(c), ""]] if c.type == "courier" else []
    rows += [["Volume", f"{c.volume_m3 or 0:,.0f} m³", ""],
             ["Reward" if c.type == "courier" else "Price", _isk(c.reward_isk if c.type == "courier" else c.price_isk), ""]]
    if c.type == "courier":
        rows.append(["Collateral", _isk(c.collateral_isk), ""])
    rows += [["Status", (c.status or "").replace("_", " "), ""], ["Issued", _when(c.date_issued), ""]]
    if getattr(c, "date_expired", None):
        rows.append(["Expires", _when(c.date_expired), ""])
    rows.append(["From", c.from_name, getattr(who, "tier", "") or ""])
    return rows


def _flyable(c: Contract) -> bool:
    return bool(c.start_location and c.end_location and c.start_location.system_id
                and c.end_location.system_id and c.status in ("outstanding", "in_progress"))


def _courier_card(c: Contract, who: customers.Profile, t: triage.Triage) -> dict:
    return {"key": f"courier:{c.contract_id}", "kind": "courier", "title": who.name, "sub": _route_name(c),
            "m3": c.volume_m3 or 0.0, "isk": c.reward_isk or 0.0, "pills": list(t.pills),
            "selectable": _flyable(c), "id": c.contract_id, "tip": _contract_tip(c, who)}


def _contract_card(c: Contract, who: customers.Profile, t: triage.Triage) -> dict:
    """An item exchange waiting on the owner (a purchase, or a haul from someone untrusted)."""
    isk = (c.price_isk or 0.0) if t.kind == triage.KIND_PURCHASE else (c.reward_isk or 0.0)
    where = c.start_location.system_name if c.start_location else None
    return {"key": f"contract:{c.contract_id}", "kind": t.kind, "title": who.name,
            "sub": (c.title or "").strip()[:48] or (where or "Item exchange"), "m3": c.volume_m3 or 0.0,
            "isk": isk, "pills": list(t.pills), "selectable": False, "id": c.contract_id, "tip": _contract_tip(c, who)}


def _job_card(db: Session, job: BulkJob) -> tuple[str, dict]:
    """(lane, card) for a bulk job. Goods at the drop-off aren't the customer's yet: the job
    waits in "Contract back" until all of it is in return contracts, and only then is Delivered."""
    s = hauls.summary(db, job)
    stage = s["stage"]
    moving = s["places_done"] or s["pct"] > 0 or job.status == "hauling"     # some of it is on its way
    # Contracts still to accept keep it in Ready, whatever part of it is already hauled.
    lane = ("ready" if stage == "waiting" or (stage == "collecting" and (s["awaiting"] or not moving))
            else "flight" if stage == "collecting" else "back" if stage == "hauled" else "delivered")
    pills = []
    if lane == "ready" and bulk_svc.destination_why(db, job) == bulk_svc.DEST_NEAREST:
        pills.append("NEAREST HUB")           # nobody said where: the app's guess, worth a look before you fly it
    if job.price_mode == "upfront":
        pills.append(triage.PILL_UPFRONT)
    if s["incursion"] or s["dest_incursion"]:
        pills.append("INCURSION")
    if s["awaiting"]:
        pills.append(f"{s['awaiting']} TO ACCEPT")
    if lane in ("ready", "flight") and s["contracts"] > 1 and s["accepted"]:
        gone = sum(1 for m3 in _contract_left(db, job).values() if m3 < 1)
        if gone:
            pills.append(f"{gone}/{s['contracts']} HAULED")
    n = s["systems"]
    hub, lanes_, _places = _job_lanes(db, job)
    stops = {sid: m3 for st in lanes_.values() for sid, m3 in st.items()}
    local = is_local(job, hub) and s["m3_left"] > 0 and lane != "delivered"
    if local:
        pills.append("IN-SYSTEM")             # freighter work in one system: no jump run to plan
    by_hand = hauls.job_route(job)
    if by_hand is not None and not local:     # a route set by hand: out from its hub, or in to it
        at = hub.name if hub else "?"
        sub = f"{at} → {n} stop{'s' if n != 1 else ''}" if by_hand[2] else f"{n} pickup{'s' if n != 1 else ''} → {at}"
    else:
        sub = f"in {s['dest']} · freighter" if local else f"{n} pickup{'s' if n != 1 else ''} → {_drops(db, lanes_, s['dest'])}"
    card = {"key": f"job:{job.id}", "kind": "bulk", "title": job.requester, "sub": sub,
            "m3": s["m3"] if lane in ("back", "delivered") else s["m3_left"],
            "isk": job.upfront_isk or (job.agreed_reward_isk or 0.0), "pills": pills,
            "selectable": lane != "delivered" and s["m3_left"] > 0 and not local and bool(stops), "id": job.id,
            "pct": round((s["returned_pct"] if lane == "back" else s["pct"]) * 100),   # the step it's on
            "tip": [["Job", job.code or str(job.id), ""], ["To", s["dest"] or "?", ""],
                    ["Pickups", str(n), f"{s.get('places_done', 0)} collected" if s.get("places_done") else ""],
                    ["Volume", f"{s['m3']:,.0f} m³", f"{s['m3_left']:,.0f} left" if s["m3_left"] else "all collected"],
                    ["Price", _isk(job.upfront_isk or job.agreed_reward_isk), "upfront" if job.price_mode == "upfront" else ""],
                    ["Hauled", f"{round(s['pct'] * 100)}%", ""], ["Contracted back", f"{round(s['returned_pct'] * 100)}%", ""],
                    ["Last contract", _when(job.last_issued_at), ""]]}
    return lane, card


def _sim_of(row: HaulPriceSnapshot) -> dict | None:
    try:
        data = json.loads(row.data or "{}")
    except ValueError:
        return None
    return data.get("sim") if data.get("pinned") else None


def sims_of(db: Session, ids) -> list[dict]:
    return [sim for sim in (_sim_of(r) for r in (db.get(HaulPriceSnapshot, i) for i in ids) if r is not None) if sim]


def pinned(db: Session) -> list[tuple[HaulPriceSnapshot, dict]]:
    """Simulations kept on the Board as expected work, newest first."""
    rows = db.scalars(select(HaulPriceSnapshot).where(HaulPriceSnapshot.source == "quote",
                                                      HaulPriceSnapshot.data.like('%"pinned": true%'))
                      .order_by(HaulPriceSnapshot.created_at.desc()))
    return [(r, sim) for r, sim in ((r, _sim_of(r)) for r in rows) if sim]


def _customer_choices(db: Session) -> list[tuple[int, str]]:
    """Customer records to count a hand-done haul for, by name."""
    from app.services.hauling_v2 import setup
    return sorted(((g.id, g.display_name) for g in setup.groups(db)), key=lambda x: x[1].casefold())


def _sim_local(sim: dict) -> bool:
    """A saved bulk simulation with every pickup in its destination's system (freighters)."""
    if sim.get("kind") != "bulk":
        return False
    names = [n for n, _v in sim.get("pickups") or []]
    return bool(sim.get("local")) or (bool(names) and all(n == sim.get("to") for n in names))


def _sim_card(row: HaulPriceSnapshot, sim: dict) -> dict:
    local = _sim_local(sim)
    return {"key": f"sim:{row.id}", "kind": sim.get("kind", "courier"), "title": sim.get("name") or "Simulation",
            "sub": f"in {sim.get('to')} · freighter" if local else row.label[:48],
            "m3": float(sim.get("m3") or 0.0), "isk": row.price,
            "pills": [PILL_EXPECTED] + (["IN-SYSTEM"] if local else []), "selectable": not local, "id": row.id,
            "tip": [["Quoted", _isk(row.price), ""], ["Fuel", _isk(row.fuel), ""], ["Profit", _isk(row.price - row.fuel), ""],
                    ["Volume", f"{float(sim.get('m3') or 0):,.0f} m³", ""], ["Saved", _when(row.created_at), ""]]}


def pairing(db: Session, ready: list[dict], s: pricing.Settings) -> dict | None:
    """Flying the ready couriers as one run instead of one by one: what it saves. None when
    there is nothing to pair or nothing to gain."""
    ids = [c["id"] for c in ready if c["kind"] == "courier" and c["key"].startswith("courier:")
           and c["selectable"]][:PAIR_MAX]
    if len(ids) < 2:
        return None
    try:
        run = plan_selection(db, [], ids, s=s)
    except PlanError:
        return None
    saving = sum(p.saving or 0.0 for p in run["plans"])
    if run["errors"] or saving < 1_000_000:
        return None
    return {"ids": ids, "saving": saving, "count": len(ids)}


def restock_moves(db: Session, ids=None) -> list[dict]:
    """Your own stockpile moves (services/restock.py): a watched place under its minimum that
    another of your places can fill. Worked out from the stock each time, so one that was hauled
    or bought on the spot is simply no longer here. `ids`: only these."""
    from app.services import restock
    trips = restock.moves(db)
    return trips if ids is None else [t for t in trips if t["id"] in set(ids)]


def restock_sims(db: Session, ids) -> list[dict]:
    """The ticked moves between systems, as the courier trips the run planner and map read."""
    return [{"kind": "courier", "frm": t["frm_system"], "to": t["to_system"], "m3": t["m3"], "ref": f"restock:{t['id']}"}
            for t in (restock_moves(db, ids) if ids else []) if not t["local"] and t["frm_system"] and t["to_system"]]


def _restock_card(t: dict) -> dict:
    more = len(t["items"]) - 6
    return {"key": f"restock:{t['id']}", "kind": "courier", "title": f"Restock · {t['to']}",
            "sub": f"in {t['to_system']} · freighter" if t["local"] else f"{t['frm_system']} → {t['to_system']}",
            "m3": t["m3"], "isk": 0.0, "pills": [PILL_OWN] + (["IN-SYSTEM"] if t["local"] else []),
            "selectable": not t["local"], "id": t["id"],
            "tip": [["From", t["frm"], ""]] + [[i["name"], f"{i['qty']:,}", f"{i['m3']:,.0f} m³"] for i in t["items"][:6]]
                   + ([["And", f"{more} more", ""]] if more > 0 else [])}


def board(db: Session, s: pricing.Settings | None = None) -> dict:
    """{lane key: [cards]} with the counts for the strip."""
    s = s or pricing.load_settings(db)
    lanes: dict[str, list[dict]] = {key: [] for key, _label in LANES}
    for c, who, t in intake.sweep(db, s):
        if t.kind == triage.KIND_COURIER:
            if t.needs_owner:
                lanes["needs"].append(_courier_card(c, who, t))
            elif c.status == "outstanding":
                lanes["ready"].append(_courier_card(c, who, t))
            elif c.status == "in_progress":
                lanes["flight"].append(_courier_card(c, who, t))
            # a finished courier is done: it leaves the Board and is in the Ledger (Delivered is for
            # bulk jobs, which still have something to look at after the goods are back)
        elif t.needs_owner and c.job_id is None:
            lanes["needs"].append(_contract_card(c, who, t))
    for job in db.scalars(select(BulkJob).where(BulkJob.status.in_(hauls.OPEN))
                          .order_by(BulkJob.last_issued_at.desc())):
        if job.live:
            lane, card = _job_card(db, job)
            lanes[lane].append(card)
    lanes["ready"] += [_sim_card(row, sim) for row, sim in pinned(db)]
    lanes["ready"] += [_restock_card(t) for t in restock_moves(db)]
    held = intake.exposure(db)
    return {"lanes": lanes, "counts": {k: len(v) for k, v in lanes.items()},
            "m3_ready": sum(c["m3"] for c in lanes["ready"]),
            "exposure": held, "exposure_cap": s.exposure_cap,
            "exposure_pct": min(100, round(held / s.exposure_cap * 100)) if s.exposure_cap else 0,
            "pair": pairing(db, lanes["ready"], s)}


# ------------------------------------------------------------------ the fleet strip

def crew(db: Session, s: pricing.Settings) -> tuple[list[fleet.Pilot], bool]:
    """(the pilots to plan with, whether they are the stand-in Nomad because nobody is ready)."""
    pilots = fleet.detect(db, s)
    return (pilots or [quoting.reference_pilot(s)]), not pilots


def fleet_strip(pilots: list[fleet.Pilot], stand_in: bool, home: str, fuel_rows: list[dict] | None = None) -> list[dict]:
    """One pill per pilot: hull, where it is, what is fitted, fuel aboard, fatigue."""
    out = []
    tanks = {r["id"]: r for r in fuel_rows or []}
    for p in pilots:
        fit = (f"{p.profile.economizers} ECON" if p.profile.economizers
               else f"{p.profile.ore} ORE" if p.profile.ore else "FIT UNKNOWN")
        out.append({"name": "NO PILOT LINKED" if stand_in else p.name, "hull": p.hull.upper(),
                    "system": p.system or home, "fit": "REFERENCE" if stand_in else fit,
                    "fatigue": p.fatigue_min, "fatigue_known": p.fatigue_known,
                    "rested": p.fatigue_min <= 10.0,
                    "fuel": None if stand_in else tanks.get(p.id, {}).get("units"),
                    "fuel_low": bool(tanks.get(p.id, {}).get("low"))})
    return out


# ------------------------------------------------------------------ the run for a selection

def _shuttle_pair(by_hub: dict[int, dict[int, dict]]) -> tuple[int, int] | None:
    """Two destinations each picking up only at the other: (A, B) where what is picked up at A
    goes to B and what is picked up at B goes to A. None otherwise."""
    for a, stops_a in by_hub.items():
        for b, stops_b in by_hub.items():
            if a < b and set(stops_a) == {b} and set(stops_b) == {a}:
                return a, b
    return None


def _plan_shuttle(planner: Planner, ends: tuple[int, int], payload: tuple[dict, dict], hulls, return_home: bool):
    """The two directions as one shuttle. The bigger direction is the job being flown anyway;
    the other rides its return legs and carries only the fuel it adds: the shuttle's fuel less
    what the bigger direction alone would burn (never below nothing). `separate_isk` is the
    two flown one after the other, so the manifest shows what pairing saves."""
    a, b = ends
    to_b, to_a = payload                                      # picked up at A for B; picked up at B for A
    out = Stop(a, sum(to_b.values()), tuple(to_b.items()))
    back = Stop(b, sum(to_a.values()), tuple(to_a.items()))
    big, small, big_hub, small_hub = (out, back, b, a) if out.m3 >= back.m3 else (back, out, a, b)
    plan = planner.shuttle(a, out, b, back, hulls=hulls, return_home=return_home)
    alone_big = planner.bulk([big], big_hub, hulls=hulls, return_home=True)
    alone_small = planner.bulk([small], small_hub, hulls=hulls, return_home=True)
    total, base = plan.isk, min(plan.isk, alone_big.isk)
    plan.job_fuel = {}
    for stop, burnt in ((big, base), (small, total - base)):
        shares = stop.shares()
        whole = sum(shares.values()) or 1.0
        for ref, m3 in shares.items():
            plan.job_fuel[ref] = plan.job_fuel.get(ref, 0.0) + burnt * m3 / whole
    plan.separate_isk = alone_big.isk + alone_small.isk
    plan.pair = {"big": [r for r, _m in big.shares().items()], "small": [r for r, _m in small.shares().items()],
                 "big_to": planner.name(big_hub), "small_to": planner.name(small_hub),
                 "big_from": planner.name(small_hub), "small_from": planner.name(big_hub),
                 "alone_big": alone_big.isk, "alone_small": alone_small.isk, "isk": plan.isk,
                 "big_loads": alone_big.loads, "small_loads": alone_small.loads}
    return plan


def tracking_link(db: Session, key: str) -> str | None:
    """The customer's link to follow this job on the hauling site (it opens the site on the
    order, after an EVE sign-in): a courier by its contract, anything in a bulk job by the job.
    None when the site isn't set up or the card isn't a customer's haul."""
    from app.config import get_settings
    s = get_settings()
    if not s.link_ready:
        return None
    kind, _, raw = key.partition(":")
    if not raw.isdigit():
        return None
    if kind == "job":
        return f"{s.link_root}/order/b{int(raw)}"
    if kind in ("contract", "courier"):               # (a courier's card goes by "courier:<contract>")
        c = db.get(Contract, int(raw))
        if c is None:
            return None
        if c.job_id:
            return f"{s.link_root}/order/b{c.job_id}"
        if c.type == "courier":
            return f"{s.link_root}/order/c{c.contract_id}"
    return None


def _new_run(pilots: list[fleet.Pilot], stand_in: bool, avoid=()) -> dict:
    return {"plans": [], "steps": [], "job_fuel": {}, "errors": [], "stand_in": stand_in, "pilots": pilots,
            "isk": 0.0, "ly": 0.0, "cyno_lights": 0, "loads": 0, "isotopes": {}, "fatigue": {}, "done_in": 0.0,
            "price_estimated": False, "avoid": [], "avoid_ids": sorted(set(avoid)), "saving": 0.0, "pair": None}


def _absorb(run: dict, plan: Plan) -> None:
    base_isk, base_ly = run["isk"], run["ly"]
    for st in plan.steps:
        st = dict(st)
        st["total_isk"] = base_isk + st.get("total_isk", 0.0)
        st["total_ly"] = round(base_ly + st.get("total_ly", 0.0), 3)
        st["n"] = len(run["steps"]) + 1
        if st["kind"] == "jump":                     # jumps numbered on their own across the run
            st["jn"] = sum(1 for x in run["steps"] if x["kind"] == "jump") + 1
        run["steps"].append(st)
    run["plans"].append(plan)
    for ref, isk in plan.job_fuel.items():
        run["job_fuel"][ref] = run["job_fuel"].get(ref, 0.0) + isk
    for t, n in plan.isotopes.items():
        run["isotopes"][t] = run["isotopes"].get(t, 0) + n
    run["isk"] += plan.isk
    run["ly"] += plan.ly
    run["cyno_lights"] += plan.cyno_lights
    run["loads"] += plan.loads
    run["saving"] += plan.saving or 0.0
    if plan.pair is not None:
        run["pair"] = plan.pair
    run["price_estimated"] = run["price_estimated"] or plan.price_estimated
    run["fatigue"].update(plan.fatigue)
    run["done_in"] = run.get("done_in", 0.0) + plan.fleet_finish


def _finish_run(db: Session, run: dict) -> dict:
    run["fuel_lines"] = [{"name": jump.ISOTOPES.get(t, "Isotopes"), "units": n}
                         for t, n in sorted(run["isotopes"].items())]
    run["avoid"] = [(i, m.name) for i, m in ((i, db.get(MapSystem, i)) for i in run["avoid_ids"]) if m]
    run["jumps"] = sum(1 for st in run["steps"] if st["kind"] == "jump")
    run["cyno_systems"] = len({st["to_id"] for st in run["steps"] if st["kind"] == "jump"})
    # what each hull burns on this run, next to what it has aboard
    run["fuel_need"] = fuel.needs(run, {} if run["stand_in"] else fuel.aboard(db, run["pilots"]))
    return run


def _volumes(db: Session) -> dict[int, float]:
    from app.services.bulk_plan import VOLUMES_KEY
    return {int(k): v for k, v in (jump._get_json(db, VOLUMES_KEY, {}) or {}).items()}


def _left(db: Session, job: BulkJob) -> dict[int, dict[int, int]]:
    """{contract id: {type id: units still at its pickup}}. What's already at a drop-off (in the
    Hauling division, or contracted back there) is taken off the accepted contracts going there:
    first what your own couriers delivered, off the very contract they flew; then the emptied
    stations whose amounts add up to exactly what's there; then the legs already settled and the pickups you ticked; then the stations the goods are gone from, the emptiest
    first and no more than has left (with the same item at every pickup, only that tells which one
    was hauled, and one half lifted may still have it in the air); the rest off the oldest. A contract you haven't accepted is all still there."""
    from app.services import own_couriers
    there = {(leg["drop_id"], r["type_id"]): r["at_dest"] for leg in hauls.legs(db, job) for r in leg["rows"]}
    done, flown, here = hauls.cleared(job), own_couriers.delivered(db, job), hauls.still_at_pickups(db, job)
    left: dict[int, dict[int, int]] = {}
    for c in job.live:
        row = left.setdefault(c.contract_id, {})
        for it in c.items:
            if it.is_included:
                row[it.type_id] = row.get(it.type_id, 0) + it.quantity
    order = sorted((c for c in job.live if c.status in hauls.FINISHED_EX),
                   key=lambda c: (c.start_location_id not in done,
                                  c.date_issued or c.date_accepted or job.created_at, c.contract_id))
    asked = {c.contract_id: dict(left[c.contract_id]) for c in order}

    def take(limit, first=None) -> None:
        """Hand out what's there, up to limit(contract, type) units gone from each in all."""
        for c in sorted(order, key=first) if first else order:
            row, drop = left[c.contract_id], c.drop_system_id or job.dest_system_id
            for t, rest in row.items():
                k = (drop, t)
                gone = max(min(there.get(k, 0), rest, limit(c, t) - (asked[c.contract_id][t] - rest)), 0)
                there[k] = there.get(k, 0) - gone
                row[t] = rest - gone
    def moved(c, t):                          # units its station no longer has
        seen = here.get(c.contract_id)
        return asked[c.contract_id][t] - seen.get(t, 0) if seen is not None else 0
    take(lambda c, t: round(asked[c.contract_id][t] * flown.get(c.contract_id, 0)))
    exact = _exact_legs(order, left, there, here, job.dest_system_id)
    take(lambda c, t: asked[c.contract_id][t] if (c.contract_id, t) in exact else 0)
    settled = hauls.settled(db)
    take(lambda c, t: asked[c.contract_id][t] if c.contract_id in settled else 0)
    take(lambda c, t: asked[c.contract_id][t] if c.start_location_id in done else 0)
    take(moved, first=lambda c: -_emptied(c, here))
    take(lambda c, t: asked[c.contract_id][t])
    return left


def _exact_legs(order, left, there, here, dest) -> set[tuple[int, int]]:
    """{(contract id, type)} whose goods are what's at the drop-off, told by the amounts alone.
    Several stations of one item emptied, and some loads still in the air: when only one set of
    those contracts adds up to what has landed, it is that set. None when several would, or
    none does (a leg landed in part)."""
    out: set[tuple[int, int]] = set()
    for (drop, t), amount in there.items():
        legs = [(c.contract_id, left[c.contract_id].get(t, 0)) for c in order
                if (c.drop_system_id or dest) == drop and _emptied(c, here) >= 0.999]
        legs = [x for x in legs if x[1] > 0]
        if amount <= 0 or not 1 < len(legs) <= 14 or sum(n for _i, n in legs) <= amount:
            continue
        near, fits = max(1, amount * 0.0001), []
        for size in range(1, len(legs)):
            fits += [x for x in itertools.combinations(legs, size) if abs(sum(n for _i, n in x) - amount) <= near]
            if len(fits) > 1:
                break
        if len(fits) == 1:
            out |= {(i, t) for i, _n in fits[0]}
    return out


def _emptied(c, here: dict[int, dict[int, int]]) -> float:
    """How much of an accepted contract's goods (0 to 1, by units) are no longer at its station;
    0 when the assets are older than the contract."""
    seen = here.get(c.contract_id)
    want = sum(it.quantity for it in c.items if it.is_included)
    if seen is None or not want:
        return 0.0
    return sum(max(it.quantity - seen.get(it.type_id, 0), 0) for it in c.items if it.is_included) / want


def arrived(db: Session, job: BulkJob) -> dict[int, float]:
    """{contract id: share of its m³ that has reached the drop-off}, ticks left out."""
    left, vols = _left(db, job), _volumes(db)
    return {c.contract_id: 1 - _share_left(c, left.get(c.contract_id, {}), vols) for c in job.live}


def _contract_left(db: Session, job: BulkJob) -> dict[int, float]:
    """{contract id: m³ still at its pickup}: nothing once you ticked the pickup."""
    done, left, vols = hauls.cleared(job), _left(db, job), _volumes(db)
    return {c.contract_id: 0.0 if c.start_location_id in done and c.status in hauls.FINISHED_EX
            else (c.volume_m3 or 0.0) * _share_left(c, left.get(c.contract_id, {}), vols) for c in job.live}


def map_stops(db: Session, job_ids=(), courier_ids=(), sims=()) -> list[dict]:
    """What each pickup system holds for the work under review, for the owner's map: its m³, how
    much is still there, how much isn't accepted yet, and where it goes. `sims`: simulations
    ({"kind", "to", "pickups": [(name, m³)]} or {"frm", "to", "m3"})."""
    out: dict[tuple[int, int], dict] = {}

    def add(sid, to, m3, left, wait):
        if sid and to:
            r = out.setdefault((sid, to), {"id": sid, "to": to, "m3": 0.0, "left": 0.0, "wait": 0.0})
            r["m3"] += m3
            r["left"] += left
            r["wait"] += wait
    for jid in job_ids:
        job = db.get(BulkJob, jid)
        if job is None:
            continue
        by_hand = hauls.job_route(job)
        if by_hand is not None:               # a route set by hand: its stops, done or not
            waits = not any(c.status in hauls.FINISHED_EX for c in job.live)
            for r in by_hand[1]:
                add(r["s"], by_hand[0], r["m3"], 0.0 if r["done"] else r["m3"], r["m3"] if waits else 0.0)
            continue
        hub = db.get(MapSystem, job.dest_system_id) if job.dest_system_id else bulk_svc.nearest_hub(db, job)
        left = _contract_left(db, job)
        for c in job.live:
            add(c.start_location.system_id if c.start_location else None, c.drop_system_id or (hub.system_id if hub else None),
                c.volume_m3 or 0.0, left[c.contract_id], 0.0 if c.status in hauls.FINISHED_EX else c.volume_m3 or 0.0)
    for cid in courier_ids:
        c = db.get(Contract, cid)
        if c is not None and c.start_location and c.end_location:
            m3 = c.volume_m3 or 0.0
            add(c.start_location.system_id, c.end_location.system_id, m3, 0.0 if c.status in hauls.FINISHED_EX else m3,
                m3 if c.status == "outstanding" else 0.0)
    for sim in sims:
        if not sim:
            continue
        rows = sim.get("pickups") or [] if sim.get("kind") == "bulk" else [(sim.get("frm"), sim.get("m3"))]
        to = jump.find_system(db, sim.get("to") or "")
        for name, m3 in rows:
            frm = jump.find_system(db, name or "")
            if frm is not None and to is not None:
                add(frm.system_id, to.system_id, float(m3 or 0), float(m3 or 0), 0.0)
    return [{**r, **{k: round(r[k]) for k in ("m3", "left", "wait")}} for r in out.values()]


def _share_left(c, left: dict[int, int], vols: dict[int, float]) -> float:
    """How much of a contract is still at its pickup, by m³ (by units when volumes are unknown)."""
    items = [it for it in c.items if it.is_included]
    if not items:
        return 1.0
    unit = {it.type_id: it.unit_m3 or vols.get(it.type_id) or 0.0 for it in items}
    if all(unit.values()):
        tot = sum(it.quantity * unit[it.type_id] for it in items)
        return sum(n * unit.get(t, 0.0) for t, n in left.items()) / tot if tot else 1.0
    tot = sum(it.quantity for it in items)
    return sum(left.values()) / tot if tot else 1.0


def _job_lanes(db: Session, job: BulkJob, whole: bool = False) -> tuple[MapSystem | None, dict[int, dict[int, float]], set[int]]:
    """(the job's destination, {drop-off system: {pickup system: m3 still to haul}}, the pickup
    locations behind them). Each contract goes to its own drop-off when one is set on its
    station, else the job's. A pickup in its drop-off's own system is freighter work, not
    this run. Pickups already ticked as collected are left out, unless `whole` (the run as
    a whole, for the customer's map)."""
    by_hand = hauls.job_route(job)
    if by_hand is not None:                   # a route set by hand: its stops, flown as pickups to its hub
        hub = db.get(MapSystem, by_hand[0])
        stops = {r["s"]: r["m3"] for r in by_hand[1] if r["s"] != by_hand[0] and (whole or not r["done"])}
        return hub, ({by_hand[0]: stops} if stops and hub is not None else {}), set()
    hub = db.get(MapSystem, job.dest_system_id) if job.dest_system_id else bulk_svc.nearest_hub(db, job)
    done = set() if whole else hauls.cleared(job)
    left = {} if whole else _left(db, job)
    vols = {} if whole else _volumes(db)
    out: dict[int, dict[int, float]] = {}
    places: set[int] = set()
    for c in job.live:
        loc = c.start_location
        if loc is None or not loc.system_id or c.start_location_id in done:
            continue
        drop = c.drop_system_id or (hub.system_id if hub is not None else None)
        if drop is None or loc.system_id == drop:
            continue
        share = 1.0 if whole else _share_left(c, left.get(c.contract_id, {}), vols)
        lane = out.setdefault(drop, {})
        lane[loc.system_id] = lane.get(loc.system_id, 0.0) + (c.volume_m3 or 0.0) * share
        places.add(c.start_location_id)
    lanes = {d: {sid: m3 for sid, m3 in st.items() if m3 > 0} for d, st in out.items()}
    return hub, {d: st for d, st in lanes.items() if st}, places


def _drops(db: Session, lanes: dict, dest: str | None) -> str:
    """Every drop-off a job's contracts go to, for its card."""
    if len(lanes) < 2:
        return dest or "?"
    names = dict(db.execute(select(MapSystem.system_id, MapSystem.name).where(MapSystem.system_id.in_(list(lanes)))).all())
    return " · ".join(sorted(names.get(d, "?") for d in lanes))


def _job_stops(db: Session, job: BulkJob, whole: bool = False) -> tuple[MapSystem | None, dict[int, float], set[int]]:
    """(hub, {pickup system id: m3 still to haul}, the pickup locations behind them): every
    drop-off's pickups together (see _job_lanes for them per drop-off)."""
    hub, lanes, places = _job_lanes(db, job, whole)
    out: dict[int, float] = {}
    for st in lanes.values():
        for sid, m3 in st.items():
            out[sid] = out.get(sid, 0.0) + m3
    return hub, out, places


def is_local(job: BulkJob, hub: MapSystem | None) -> bool:
    """Every pickup of the job is in its destination's system: freighter work, no jumps.
    Judged by where the goods were, collected or not: a jump job whose pickups are all
    ticked off is still a jump job (its holds are jump freighter holds)."""
    by_hand = hauls.job_route(job)
    if by_hand is not None:                   # a route set by hand: local only if every stop is in that one system
        return all(r["s"] == by_hand[0] for r in by_hand[1])
    if hub is None:
        return False
    systems = {c.start_location.system_id for c in job.live if c.start_location and c.start_location.system_id}
    return bool(systems) and systems == {hub.system_id}


def local_jobs(db: Session) -> list[dict]:
    """Open bulk jobs that stay inside one system (structure to structure): for the map,
    which circles that system instead of drawing a run."""
    out = []
    for job in db.scalars(select(BulkJob).where(BulkJob.status.in_(hauls.OPEN))):
        if not job.live:
            continue
        hub, _stops, _places = _job_stops(db, job)
        if not is_local(job, hub):
            continue
        s = hauls.summary(db, job)
        if s["m3_left"] <= 0:
            continue
        out.append({"system_id": hub.system_id, "code": job.code, "title": job.title or job.requester,
                    "m3": s["m3_left"]})
    return out


def unit_volumes(db: Session) -> dict[int, float]:
    """Packaged m³ per unit, as read from CCP's game data when the items were stored."""
    from app.services.bulk_plan import VOLUMES_KEY
    return {int(k): v for k, v in (jump._get_json(db, VOLUMES_KEY, {}) or {}).items()}


def hull_loads(db: Session, job: BulkJob, s: pricing.Settings | None = None, plan: Plan | None = None) -> dict:
    """The job's goods packed into hulls, to plan ahead: every hold in order with the whole
    units it takes (ships and other big things) and its loose filler. Jump freighters for a
    job between systems (the biggest hold in the fleet, else a fully expanded Nomad), the
    corp's freighters for a job inside one system.

    A jump job of small items only has nothing to pack: its loads are the ones the planner
    flies (`plan`, the job's own), so this reads the same as the Flight Manifest: the same
    split between hulls and the same ORE refit."""
    from app.services.assets import type_names
    from app.services.hauling_v2 import freighters
    s = s or pricing.load_settings(db)
    vols = unit_volumes(db)
    rows, unknown = [], 0
    for c in job.live:
        for it in c.items:
            if not it.is_included:
                continue
            unit = it.unit_m3 or vols.get(it.type_id) or 0.0
            if unit <= 0:
                unknown += 1
            rows.append((it.type_id, unit, it.quantity))
    if not rows:
        return {"holds": [], "hull": "", "capacity": 0.0, "unknown": unknown, "left": 0.0}
    hub, stops, _places = _job_stops(db, job)
    local = is_local(job, hub)
    if local:
        fl = freighters.owned(db) + freighters.planned(db)
        caps = [f.hold for f in sorted(fl, key=lambda f: -f.hold)] or [freighters.hold_m3(db, "Obelisk", 4, 3)]
        hull = "freighter"
    else:
        pilots, _stand_in = crew(db, s)
        caps = [max((p.hold for p in pilots), default=s.load_limits[-1])]
        hull = "jump freighter"

    def cycle():
        while True:
            yield from caps
    whole, loose = packing.lumps(rows)
    if not local and not whole and plan is not None:
        flown = _plan_loads(plan, pilots)
        if flown:
            return {"holds": flown, "hull": hull, "capacity": max(caps), "unknown": unknown, "left": 0.0,
                    "whole": False, "m3": sum(h["m3"] for h in flown), "as_flown": True}
    holds, left = packing.pack(whole, loose, cycle())
    names = type_names(db, {t for t, _u, _q in rows})
    out = [{"n": i + 1, "m3": h.m3, "capacity": h.capacity, "filler": h.filler,
            "lines": [(names.get(t, f"Type {t}"), n) for t, n in sorted(h.lumps.items(), key=lambda kv: (-kv[1], kv[0]))]}
           for i, h in enumerate(holds)]
    return {"holds": out, "hull": hull, "capacity": max(caps), "unknown": unknown, "left": left,
            "whole": bool(whole), "m3": sum(h["m3"] for h in out)}


def _plan_loads(plan: Plan, pilots: list[fleet.Pilot]) -> list[dict]:
    """The plan's load steps as holds, in the order flown: what each hull takes, how many ORE
    expanders it fits for it, and the hold that fit gives."""
    by = {p.name: p for p in pilots}
    out = []
    for st in plan.steps:
        if st["kind"] != "load":
            continue
        for name, m3 in st["m3"].items():
            if m3 <= 1e-6:
                continue
            p, k = by.get(name), int((st.get("expanders") or {}).get(name, 0))
            cap = p.limits[k] if p is not None and len(p.limits) > k else (p.hold if p is not None else m3)
            out.append({"n": len(out) + 1, "m3": m3, "capacity": cap, "filler": m3, "lines": [], "ore": k,
                        "econ": jump.LOW_SLOTS - k, "trip": st.get("system")})
    return out


def _stop_items(db: Session, job: BulkJob, systems: set[int], drop: int | None = None) -> dict[int, list[tuple[int, float, int]]]:
    """A job's goods still to collect, per pickup system: [(type id, unit m³, units)]. A pickup
    with any item of unknown volume is left out (planned by volume alone)."""
    from app.services.bulk_plan import VOLUMES_KEY
    if hauls.job_route(job) is not None:
        return {}                             # a route set by hand: which items go to which stop isn't known
    vols = {int(k): v for k, v in (jump._get_json(db, VOLUMES_KEY, {}) or {}).items()}
    done = hauls.cleared(job)
    left = _left(db, job)
    out: dict[int, list] = {}
    unknown: set[int] = set()
    for c in job.live:
        loc = c.start_location
        if loc is None or loc.system_id not in systems or c.start_location_id in done:
            continue
        if drop is not None and (c.drop_system_id or job.dest_system_id) != drop:
            continue                          # goes to another drop-off
        rest = dict(left.get(c.contract_id, {}))
        for it in c.items:
            if not it.is_included:
                continue
            n = min(it.quantity, rest.get(it.type_id, it.quantity))
            rest[it.type_id] = rest.get(it.type_id, it.quantity) - n
            if n <= 0:
                continue                      # already at the drop-off
            unit = it.unit_m3 or vols.get(it.type_id) or 0.0
            if unit <= 0:
                unknown.add(loc.system_id)
            out.setdefault(loc.system_id, []).append((it.type_id, unit, n))
    return {sid: rows for sid, rows in out.items() if sid not in unknown}


def _pack_loads(db: Session, plan: Plan, goods: dict[int, list], pilots: list[fleet.Pilot], run: dict,
                *, bare: bool = False) -> None:
    """Put the real items into the plan's load steps: each hull's volume becomes what it can
    really take (whole ships don't split), with the units to load when there are any, and
    its ORE refit follows that volume."""
    from app.services.assets import type_names
    by_name = {p.name: p for p in pilots}
    for sid, rows in goods.items():
        whole, loose = packing.lumps(rows)
        if not whole:
            continue                                          # all small stuff: the volume split stands
        slots = [(st, name, (by_name[name].bare_hold if bare else by_name[name].hold) if name in by_name else m3)
                 for st in plan.steps if st["kind"] == "load" and st.get("system_id") == sid
                 for name, m3 in list(st["m3"].items())]
        left = packing.checklist(slots, whole, loose, type_names(db, {t for t, _u, _q in whole}))
        if left > 1:
            run["errors"].append(f"{planner_name(db, sid)}: {left:,.0f} m³ of whole items doesn't fit these loads; "
                                 "allow another hull or plan a second trip")
        for st in {id(st): st for st, _n, _c in slots}.values():
            exp = {}
            for name, m3 in st["m3"].items():
                p = by_name.get(name)
                k = (jump.LOW_SLOTS if bare else jump.LOW_SLOTS - p.economizers_for(m3)) if p else 0
                if k:
                    exp[name] = k
            st["expanders"] = st["fit_need"] = exp
            st["badges"] = [b for b in st.get("badges", []) if b != BADGE_ORE] + ([BADGE_ORE] if exp and not bare else [])


def planner_name(db: Session, sid: int) -> str:
    m = db.get(MapSystem, sid)
    return m.name if m else str(sid)


def plan_selection(db: Session, job_ids: list[int], courier_ids: list[int], sim_ids: list[int] | None = None,
                   *, restock_ids: list[int] | None = None, hulls: int | str = "auto", avoid=(), s: pricing.Settings | None = None, whole: bool = False) -> dict:
    """One run for everything ticked: bulk jobs hub by hub (the hulls re-base at each hub),
    then the couriers chained, then home. Returns the steps as one list, the fuel each job
    carries and anything that could not be planned."""
    s = s or pricing.load_settings(db)
    pilots, stand_in = crew(db, s)
    pilots = [replace(p) for p in pilots]
    run = _new_run(pilots, stand_in, avoid)
    try:
        planner = Planner(db, pilots, s, avoid=avoid)
    except PlanError as e:
        run["errors"].append(str(e))
        return _finish_run(db, run)
    by_hub: dict[int, dict[int, dict]] = {}
    goods: dict[int, dict[int, list]] = {}                   # hub -> pickup -> [(type, unit m³, units)]
    couriers: list[Courier] = []
    cap = max((p.hold for p in pilots), default=0.0)
    for jid in job_ids:
        job = db.get(BulkJob, jid)
        if job is None:
            continue
        hub, lanes, _places = _job_lanes(db, job, whole)
        if hub is None and not lanes:
            run["errors"].append(f"{job.requester}: no destination set")
            continue
        for drop, stops in lanes.items():                     # each contract to its own drop-off
            items = _stop_items(db, job, set(stops), drop)
            for sid, m3 in stops.items():
                rows = items.get(sid)
                if rows and cap:
                    lump, loose = packing.lumps(rows)
                    if lump:                                  # whole units: plan as many loads as they pack into
                        m3 = max(m3, packing.planned_m3(lump, loose, cap))
                    goods.setdefault(drop, {}).setdefault(sid, []).extend(rows)
                by_hub.setdefault(drop, {}).setdefault(sid, {})[f"job:{jid}"] = m3
    for cid in courier_ids:
        c = db.get(Contract, cid)
        if c is not None and c.type == "courier" and _flyable(c) \
                and c.start_location.system_id != c.end_location.system_id:
            couriers.append(Courier(f"courier:{cid}", c.start_location.system_id, c.end_location.system_id,
                                    c.volume_m3 or 0.0))
    for sid_ in sim_ids or []:
        row = db.get(HaulPriceSnapshot, sid_)
        sim = _sim_of(row) if row is not None else None
        if not sim:
            continue
        try:
            if sim.get("kind") == "bulk":
                hub_id = planner.system_id(sim["to"])
                for name, m3 in sim.get("pickups") or []:
                    if planner.system_id(name) == hub_id:     # in the hub's own system: freighters, not this run
                        continue
                    by_hub.setdefault(hub_id, {}).setdefault(planner.system_id(name), {})[f"sim:{row.id}"] = float(m3)
            else:
                couriers.append(Courier(f"sim:{row.id}", planner.system_id(sim["frm"]),
                                        planner.system_id(sim["to"]), float(sim.get("m3") or 0.0)))
        except (PlanError, KeyError) as e:
            run["errors"].append(str(e))
    for sim in restock_sims(db, restock_ids):                  # your own stock, flown like a courier
        try:
            couriers.append(Courier(sim["ref"], planner.system_id(sim["frm"]), planner.system_id(sim["to"]), sim["m3"]))
        except PlanError as e:
            run["errors"].append(str(e))
    sections = [("bulk", hub_id, stops) for hub_id, stops in by_hub.items()]
    pair = _shuttle_pair(by_hub)
    if pair is not None:                                      # opposite ways between two systems: one shuttle
        a, b = pair
        sections = [("shuttle", (a, b), (by_hub[b][a], by_hub[a][b]))] + \
                   [sec for sec in sections if sec[1] not in (a, b)]
    if couriers:
        sections.append(("couriers", None, couriers))
    start = [replace(p) for p in pilots]

    def fly(leave: dict[int, set]) -> tuple[dict, dict[int, set]]:
        """The sections flown in order. `leave`: {section: hulls nothing after it needs}, sent
        home from it. Returns the run and the hulls it left out there, by the section that
        last flew them; those are then flown home at the end of the run."""
        crew_ = [replace(p) for p in start]
        planner = Planner(db, crew_, s, avoid=avoid)
        out = _new_run(crew_, stand_in, avoid)
        out["errors"] = list(run["errors"])
        last: dict[int, tuple[int, str]] = {}                 # hull -> (section, purpose of its last leg)
        for i, (kind, hub_id, payload) in enumerate(sections):
            end = i == len(sections) - 1
            try:
                if kind == "shuttle":
                    plan = _plan_shuttle(planner, hub_id, payload, hulls, end)
                elif kind == "bulk":
                    stops = [Stop(sid, sum(jobs.values()), tuple(jobs.items())) for sid, jobs in payload.items()]
                    plan = planner.bulk(stops, hub_id, hulls=hulls, return_home=end, leave=frozenset(leave.get(i, ())))
                else:
                    plan = planner.couriers(payload, return_home=True)
            except PlanError as e:
                out["errors"].append(str(e))
                continue
            if kind == "bulk":
                _pack_loads(db, plan, goods.get(hub_id, {}), crew_, out)
            elif kind == "shuttle":                            # whole ships packed both ways, then the refits settled
                _pack_loads(db, plan, {**goods.get(hub_id[1], {}), **goods.get(hub_id[0], {})}, crew_, out, bare=plan.bare)
                settle_refits(plan)
            _absorb(out, plan)
            ends = {leg.pilot_id: leg for leg in plan.legs}    # the last leg of each hull wins
            for p in crew_:                                    # where this section left the hulls
                if p.id in ends:
                    p.system_id, p.system = ends[p.id].to_id, planner.name(ends[p.id].to_id)
                    p.fatigue_min = plan.fatigue.get(p.name, {}).get("end", p.fatigue_min)
                    last[p.id] = (i, ends[p.id].purpose)
        away = [p for p in crew_ if p.id in last and last[p.id][1] != "home" and planner.where(p) != planner.home_id]
        left: dict[int, set] = {}
        for p in away:
            left.setdefault(last[p.id][0], set()).add(p.id)
        if away:
            ids, jobs = {p.id for p in away}, {}
            for plan in out["plans"]:
                for leg in plan.legs:
                    if leg.pilot_id in ids:
                        for ref, m3 in leg.jobs.items():
                            jobs[ref] = jobs.get(ref, 0.0) + m3
            try:
                _absorb(out, planner.homecoming(away, jobs))
                for p in away:
                    p.system_id, p.system = planner.home_id, planner.name(planner.home_id)
            except PlanError as e:
                out["errors"].append(str(e))
        if len(out["plans"]) > 1:                              # timers run on from one section to the next
            for p, was in zip(crew_, start):
                p.fatigue_min = was.fatigue_min
            whole_run = planner.retime([leg for plan in out["plans"] for leg in plan.legs], out["steps"])
            out["fatigue"], out["done_in"] = whole_run.fatigue, whole_run.fleet_finish
            for p in crew_:
                p.fatigue_min = whole_run.fatigue.get(p.name, {}).get("end", p.fatigue_min)
        return out, left

    best, left = fly({})
    if left:                                                  # or home from where each was last needed
        other, _ = fly(left)
        best = min(best, other, key=lambda r: (len(r["errors"]), r["cyno_lights"], round(r["isk"], 2), r["done_in"]))
    return _finish_run(db, best)


def book(db: Session, run: dict, fuel_isk: float, *, collected: bool = True) -> int:
    """The run was flown: book the fuel actually burnt to the jobs on it, split the way the
    plan split it, and tick the bulk pickups it covered as collected. Returns the rows."""
    shares = {ref: isk for ref, isk in run["job_fuel"].items() if isk > 0 and not ref.startswith(("sim:", "restock:"))}
    total = sum(run["job_fuel"].values()) or 1.0
    rows = 0
    for ref, isk in shares.items():
        what, ident = ref.split(":")
        f = isk / total
        if what == "courier":
            for old in db.scalars(select(BulkCost).where(BulkCost.contract_id == int(ident), BulkCost.kind == "auto")):
                db.delete(old)                 # a booked trip replaces the automatic estimate
            c = db.get(Contract, int(ident))
            db.add(BulkCost(contract_id=int(ident), kind="trip", m3=(c.volume_m3 or 0.0) if c else 0.0,
                            jumps=round(run["jumps"] * f), fuel_isk=fuel_isk * f, note="Command Center"))
        else:
            job = db.get(BulkJob, int(ident))
            if job is None:
                continue
            _hub, stops, places = _job_stops(db, job)
            db.add(BulkCost(job_id=job.id, kind="trip", m3=sum(stops.values()),
                            jumps=round(run["jumps"] * f), fuel_isk=fuel_isk * f, note="Command Center"))
            if collected:
                for loc in places:
                    hauls.set_cleared(db, job, loc, True)
                if hauls.job_route(job) is not None:
                    hauls.tick_route(job, None, True)          # the run covered every stop still open
        rows += 1
    db.flush()
    return rows


# ------------------------------------------------------------------ what a card is worth

def _strip(quote: pricing.Quote, paid: float | None = None) -> dict:
    """YOU · COMPETITOR · gap · RATE CARD · gap, with fuel and profit."""
    return {"you": quote.total, "competitor": quote.competitor, "competitor_source": quote.competitor_source,
            "vs_competitor": quote.vs_competitor, "rate_card": quote.rate_card,
            "vs_rate_card": quote.vs_rate_card, "fuel": quote.fuel, "floor": quote.floor,
            "profit": (paid if paid else quote.total) - quote.fuel, "rule": quote.rule,
            "paid": paid, "vs_quote": (paid / quote.total - 1) if paid and quote.total else None,
            "flags": list(quote.flags), "refusal": pricing.refusal_text(quote.refusal) if quote.refusal else "", "loads": len(quote.loads) or 1,
            "load_class": quote.load_class, "m3": quote.m3, "collateral_fee": quote.collateral_fee,
            "collateral_note": quote.collateral_note, "collateral_steps": quote.collateral_steps, "cherry_rate": quote.cherry_rate,
            "you_m3": _per_m3(quote.total, quote.m3), "competitor_m3": _per_m3(quote.competitor, quote.m3),
            "paid_m3": _per_m3(paid, quote.m3), "rate_card_m3": _per_m3(quote.rate_card, quote.m3),
            "fuel_m3": _per_m3(quote.fuel, quote.m3), "why": pricing.explain(quote),
            "min_profit": (quote.terms or {}).get("min_profit", 0.0),
            "reprocess_m3": (quote.terms or {}).get("reprocess_m3", 0.0),
            "reprocess_isk": (quote.terms or {}).get("reprocess_isk", 0.0),
            "reprocess_tax": (quote.terms or {}).get("reprocess_tax", 0.0),
            "reprocess_tax_paid": (quote.terms or {}).get("reprocess_tax_paid", False),
            "base": (quote.terms or {}).get("job_base", quote.price), "job_discount": (quote.terms or {}).get("job_discount", 0.0)}


def _per_m3(isk: float | None, m3: float) -> float | None:
    return isk / m3 if isk and m3 else None


def rate_segments(steps: list[dict], price: float) -> None:
    """isk/m³ for every loaded jump. The price is shared out over the loaded jumps in
    proportion to what each one burns (the engine's own measure of how hard a jump is), so a
    long jump with a big hold shows more per m³ than a short one, and the shares add back
    up to the price. `fuel_m3` is what that jump's fuel alone costs per m³."""
    loaded = [st for st in steps if st["kind"] == "jump" and st.get("loaded") and sum(st["m3"].values()) > 0]
    weight = [st["isk"] or st["ly"] for st in loaded]
    total = sum(weight)
    if not loaded or not total or price <= 0:
        return
    for st, w in zip(loaded, weight):
        m3 = sum(st["m3"].values())
        st["m3_on"] = m3
        st["rate"] = price * w / total / m3
        st["fuel_m3"] = st["isk"] / m3


def _items(db: Session, contracts: list[Contract], limit: int = 12) -> dict:
    """What is being hauled: the biggest lines by volume, and assembled ships to repackage."""
    vols = unit_volumes(db)
    lines: dict[int, dict] = {}
    for c in contracts:
        for it in c.items:
            if not it.is_included:
                continue
            row = lines.setdefault(it.type_id, {"type_id": it.type_id, "qty": 0, "m3": 0.0})
            row["qty"] += it.quantity
            row["m3"] += (it.unit_m3 or vols.get(it.type_id) or 0.0) * it.quantity
    names = {t.type_id: t.name for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(lines)))} if lines else {}
    ships = {t.type_id for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(lines), SdeType.category_id == 6))} \
        if lines else set()
    for row in lines.values():
        row["name"] = names.get(row["type_id"], f"Type {row['type_id']}")
    every = [it for c in contracts for it in c.items if it.is_included]
    rows = sorted(lines.values(), key=lambda r: -r["m3"])
    return {"rows": rows[:limit], "more": max(0, len(rows) - limit), "count": len(rows),
            "repackage": len(triage.needs_repackaging(every, lambda tid: tid in ships))}


def _handed_back_minerals(db: Session, job: BulkJob, led: list[dict]) -> dict:
    """A reprocessing job's returns against the minerals its loot was expected to give."""
    from app.services import hauls
    lines = hauls.verify(db, job, led)["lines"]
    want = sum(ln["received"] for ln in lines)
    got: dict[int, int] = {}
    for ret in job.returns:
        if ret.status in hauls.FINISHED_EX:
            for it in ret.items:
                got[it.type_id] = got.get(it.type_id, 0) + it.quantity
    back = sum(min(ln["received"], ln["at_drop"] + ln["elsewhere"] + ln["unplaced"]) for ln in lines)
    took = sum(min(ln["received"], got.get(ln["type_id"], 0)) for ln in lines)
    missing = [{"name": ln["name"], "qty": ln["short"]} for ln in lines if ln["short"]]
    extra = [{"name": ln["name"], "qty": ln["extra"]} for ln in lines if ln["extra"]]
    return {"pct": back / want if want else 0.0, "accepted": took / want if want else 0.0, "returns": len(job.returns),
            "missing": missing[:8], "missing_more": max(0, len(missing) - 8), "missing_count": len(missing),
            "extra": extra[:8]}


def _handed_back(db: Session, job: BulkJob) -> dict | None:
    """How much of what the job took in has been contracted back (by m³), and what is still
    owed or was sent on top. Returns are linked by the job's code in the contract title."""
    from app.services import hauls
    led = hauls.ledger(db, job)
    if not any(ln["received"] for ln in led):
        return None
    if job.reprocess:                    # it gives back what its loot became: the minerals
        return _handed_back_minerals(db, job, led)
    sde = {t.type_id: t.name for t in db.scalars(select(SdeType).where(SdeType.type_id.in_([ln["type_id"] for ln in led])))}
    for ln in led:
        ln["name"] = sde.get(ln["type_id"], ln["name"])
    missing = [{"name": ln["name"], "qty": ln["received"] - ln["returned"]} for ln in led if ln["received"] > ln["returned"]]
    extra = [{"name": ln["name"], "qty": ln["extra"]} for ln in led if ln["extra"]]
    return {"pct": hauls._returned_share(led), "accepted": hauls._returned_share(led, "back"), "returns": len(job.returns),
            "missing": missing[:8], "missing_more": max(0, len(missing) - 8), "missing_count": len(missing), "extra": extra[:8]}


def card(db: Session, key: str, s: pricing.Settings | None = None) -> dict | None:
    """Everything the drawer shows for one card: who, what, the three prices, cost, profit."""
    s = s or pricing.load_settings(db)
    what, _, ident = key.partition(":")
    if not ident.isdigit():
        return None
    ident = int(ident)
    allowed = bulk_svc._allowed(db)
    if what == "job":
        job = db.get(BulkJob, ident)
        if job is None:
            return None
        who = customers.profile_of(db, job.live[0], allowed) if job.live else None
        r = quoting.reprice_job(db, job, s=s)
        paid = r["charged"] or None
        out = {"key": key, "job_id": job.id, "kind": "bulk", "title": job.requester, "code": job.code, "who": who,
               "sub": f"{len(job.live)} contract{'s' if len(job.live) != 1 else ''} → {r.get('hub') or '?'}",
               "m3": sum(c.volume_m3 or 0.0 for c in job.live), "cargo": _items(db, job.live),
               "strip": _strip(r["quote"], paid) if r["quote"] else None, "error": r["error"],
               "booked": r["booked_fuel"], "old": f"/contracts/bulk/{job.id}", "pills": [],
               "pickups": r.get("pickups") or [], "check": None, "freighters": r.get("freighters"),
               "hulls": hull_loads(db, job, s, plan=r.get("plan")),
               "apart": r.get("apart"), "together": r.get("together"), "local_m3": r.get("local_m3") or 0.0,
               "per_contract": r.get("per_contract") or {}, "legs": r.get("legs") or []}
        if r.get("local"):
            out["pills"].append("IN-SYSTEM")
            out["sub"] = f"in {r.get('hub')} · structure to structure"
        by_hand = hauls.job_route(job)
        if by_hand is not None:                   # a route set by hand: as the board's card names it
            n = len(by_hand[1])
            out["sub"] = (f"{r.get('hub') or '?'} → {n} stop{'s' if n != 1 else ''}" if by_hand[2]
                          else f"{n} pickup{'s' if n != 1 else ''} → {r.get('hub') or '?'}")
        out["back"] = _handed_back(db, job)
        if out["cargo"]["repackage"]:
            out["pills"].append(PILL_REPACKAGE)
        if job.price_mode == "upfront" and r["quote"]:
            out["pills"].append(triage.PILL_UPFRONT)
            out["check"] = pricing.upfront_check(job.upfront_isk, r["quote"].price, r["quote"].fuel,
                                                 tolerant=bool(who and who.upfront_tolerant), s=s)
        return out
    if what in ("courier", "contract"):
        c = db.get(Contract, ident)
        if c is None:
            return None
        who = customers.profile_of(db, c, allowed)
        home = corps.home_corp(db)
        t = triage.triage(c, who, home_corp_id=home.corporation_id if home else None,
                          exposure_isk=intake.exposure(db), s=s)
        out = {"key": key, "kind": t.kind, "title": who.name, "code": None, "who": who, "sub": _route_name(c),
               "m3": c.volume_m3 or 0.0, "cargo": _items(db, [c]), "strip": None, "error": None,
               "booked": float(sum(r.fuel_isk or 0.0 for r in db.scalars(
                   select(BulkCost).where(BulkCost.contract_id == c.contract_id)))),
               "old": f"/contracts/{c.contract_id}", "pills": list(t.pills), "pickups": [], "check": None,
               "contract_id": c.contract_id, "collateral": c.collateral_isk or 0.0,
               "can_trust": triage.PILL_UNTRUSTED in t.pills or triage.PILL_OUTSIDE in t.pills,
               "can_take": what == "contract" and t.kind in (triage.KIND_BULK, triage.KIND_UPFRONT),
               "price": c.price_isk or 0.0}
        if c.type == "courier" and c.start_location and c.end_location \
                and c.start_location.system_name and c.end_location.system_name:
            try:
                quote, _plan = quoting.courier(db, c.start_location.system_name, c.end_location.system_name,
                                               c.volume_m3 or 0.0, collateral=c.collateral_isk or 0.0,
                                               tier=who.tier, discount=who.discount, s=s)
                out["strip"] = _strip(quote, c.reward_isk or None)
            except PlanError as e:
                out["error"] = str(e)
        return out
    if what == "restock":
        t = next(iter(restock_moves(db, [ident])), None)
        if t is None:
            return None
        from app.services.hauling_v2 import freighters
        rows = [{"name": i["name"], "qty": i["qty"], "m3": i["m3"]} for i in t["items"]]
        return {"key": key, "kind": "courier", "title": f"Restock · {t['to']}", "code": None, "who": None,
                "sub": f"{t['frm']} → {t['to']}", "m3": t["m3"],
                "cargo": {"rows": rows[:40], "more": max(0, len(rows) - 40), "count": len(rows), "repackage": 0},
                "strip": None, "error": None, "booked": 0.0, "old": None,
                "pills": [PILL_OWN] + (["IN-SYSTEM"] if t["local"] else []), "pickups": [], "check": None,
                "freighters": freighters.plans(db, t["m3"]) if t["local"] else None, "restock": t}
    if what == "sim":
        row = db.get(HaulPriceSnapshot, ident)
        sim = _sim_of(row) if row is not None else None
        if not sim:
            return None
        st = snapshots.strip(row)
        m3 = float(sim.get("m3") or 0.0)
        st.update(paid=None, vs_quote=None, flags=[], refusal=None, floor=None, loads=1, load_class=None,
                  m3=m3, you_m3=_per_m3(row.price, m3), competitor_m3=_per_m3(row.competitor, m3), paid_m3=None)
        local = _sim_local(sim)
        from app.services.hauling_v2 import freighters
        return {"key": key, "kind": sim.get("kind", "courier"), "title": sim.get("name") or "Simulation",
                "code": None, "who": None, "sub": f"in {sim.get('to')} · structure to structure" if local else row.label,
                "m3": m3, "cargo": {"rows": [], "more": 0, "count": 0, "repackage": 0}, "strip": st, "error": None,
                "booked": 0.0, "old": None, "pills": [PILL_EXPECTED] + (["IN-SYSTEM"] if local else []),
                "pickups": sim.get("pickups") or [], "check": None, "sim_id": row.id,
                "freighters": freighters.plans(db, m3) if local else None,
                "customers": _customer_choices(db), "price": row.price}
    return None


# ------------------------------------------------------------------ the simulator


def _pickup_parts(raw: str) -> list[str]:
    """A pasted pickup line as words: tabs or spaces between them (a spreadsheet's columns), a
    trailing m3 / m³ and a colon after the system dropped."""
    parts = raw.replace("\t", " ").split()
    if len(parts) > 1 and parts[-1].lower() in ("m3", "m³"):
        parts = parts[:-1]
    if len(parts) > 1 and parts[-2].endswith(":"):
        parts[-2] = parts[-2][:-1]
    return [p for p in parts if p]


def read_pickups(text: str) -> tuple[list[tuple[str, float]], list[str]]:
    """'B-DBYQ 120k' per line (or separated by ';') -> [(system, m3)], and what didn't read."""
    out, bad = [], []
    for raw in (text or "").replace(";", "\n").splitlines():
        parts = _pickup_parts(raw)
        if not parts:
            continue
        m3 = pricing.parse_cargo(parts[-1]) if len(parts) > 1 else None
        if m3 is None or m3 <= 0:
            bad.append(raw.strip())
        else:
            out.append((" ".join(parts[:-1]), m3))
    return out, bad


def pickup_rows(text: str) -> list[tuple[str, str]]:
    """The pickups as the form shows them: [(system, "320k" or a Janice link)], one per line."""
    rows = []
    for raw in (text or "").replace(";", "\n").splitlines():
        parts = _pickup_parts(raw)
        if not parts:
            continue
        if len(parts) == 1:
            rows.append((parts[0], ""))
        else:
            rows.append((" ".join(parts[:-1]), parts[-1]))
    return rows


def pickups_text(systems: list[str], amounts: list[str]) -> str:
    """The form's pickup rows (system, m³ or Janice link) as "system amount" lines."""
    lines = []
    for i, name in enumerate(systems):
        name, amount = " ".join((name or "").split()), "".join((amounts[i] if i < len(amounts) else "").split())
        if name or amount:
            lines.append(f"{name} {amount}".strip())
    return "\n".join(lines)


_JANICE_SEEN: dict[str, tuple[float, dict]] = {}       # {appraisal code: (when read, totals)}
JANICE_KEEP = 3600.0                                    # an appraisal never changes: a reload doesn't spend the key again


def tally_link(db: Session, link: str, may_janice=None) -> dict:
    """{m3, value, lines} for a Janice link, read once an hour at most. `may_janice()` is asked
    before a link is fetched (each fetch spends a call on the Janice key); False refuses it."""
    import time

    from app.services.hauling_v2 import discord_quotes, janice
    code = janice.code_of(link) if "janice" in (link or "").lower() else None
    if code is None:
        raise janice.JaniceError("that isn't a Janice link")
    now = time.monotonic()
    hit = _JANICE_SEEN.get(code)
    if hit is not None and now - hit[0] < JANICE_KEEP:
        return hit[1]
    if may_janice is not None and not may_janice():
        raise janice.JaniceError("too many Janice links for now, give the volume in m³")
    got = discord_quotes.tally_items(db, link)
    if len(_JANICE_SEEN) > 500:
        _JANICE_SEEN.clear()
    _JANICE_SEEN[code] = (now, got)
    return got


def resolve_pickups(db: Session, text: str, may_janice=None) -> tuple[list[tuple[str, float]], list[str], list[dict]]:
    """Pickup lines where the amount is m³ or a Janice link -> ([(system, m³)], what didn't
    read, [{system, m3, value, lines}] for each link read)."""
    from app.services.hauling_v2 import janice
    out, bad, facts = [], [], []
    for name, amount in pickup_rows(text):
        m3 = pricing.parse_cargo(amount) if amount else None
        if m3 is not None and m3 > 0:
            out.append((name, m3))
            continue
        if not amount or "janice" not in amount.lower():
            bad.append(f"{name} {amount}".strip())
            continue
        try:
            got = tally_link(db, amount, may_janice)
        except janice.JaniceError as e:
            bad.append(f"{name} · {e}")
            continue
        out.append((name, got["m3"]))
        facts.append({"system": name, "m3": got["m3"], "value": got["value"], "lines": got["lines"]})
    return out, bad, facts


def volume_or_link(form: dict) -> None:
    """The courier Volume box takes m³ or a Janice link. A link typed there is the form's
    `janice`; an older address that carried `janice` apart shows it in the box."""
    if "janice" in (form.get("m3") or "").lower():
        form["janice"] = form["m3"]
    elif form.get("janice") and not form.get("m3"):
        form["m3"] = form["janice"]


def janice_facts(db: Session, link: str, may_janice=None) -> dict:
    """One Janice link for a courier: {m3, value, lines} or {error}."""
    from app.services.hauling_v2 import janice
    try:
        got = tally_link(db, link, may_janice)
    except janice.JaniceError as e:
        return {"error": f"Janice · {e}"}
    return {"m3": got["m3"], "value": got["value"], "lines": got["lines"], "janice": True}


MAX_QUOTE_M3 = 20_000_000    # about 59 full jump freighter loads: bigger jobs are turned away
MAX_LOCAL_M3 = 100_000_000   # in one system, by freighter (~1M m³ a load): only a typo is bigger


def _all_in(db: Session, names: list[str], to: str) -> bool:
    """Every pickup is in the destination's own system: freighter work, no jumps."""
    hub = jump.find_system(db, to or "")
    if hub is None or not names:
        return False
    return all((ms := jump.find_system(db, n or "")) is not None and ms.system_id == hub.system_id for n in names)


def simulate(db: Session, *, kind: str, frm: str = "", to: str = "", m3: float = 0.0,
             pickups: list[tuple[str, float]] | None = None, collateral: float = 0.0,
             tier: str = pricing.TIER_INITIATIVE, discount: float = 0.0, hulls: int | str = "auto",
             avoid=(), s: pricing.Settings | None = None) -> dict:
    """A route and a volume in; the quote, the run and the Discord line out. Nothing is
    stored. `error` is set (and the rest empty) when it can't be priced."""
    s = s or pricing.load_settings(db)
    pilots, stand_in = crew(db, s)
    run = _new_run(pilots, stand_in, avoid)
    out = {"kind": kind, "quote": None, "strip": None, "run": run, "error": None, "label": "", "sim": None}
    try:
        asked = sum(v for _n, v in pickups or ()) if kind == "bulk" else m3
        local = kind == "bulk" and bool(pickups) and _all_in(db, [n for n, _v in pickups], to)
        cap = MAX_LOCAL_M3 if local else MAX_QUOTE_M3   # freighters, no jumps: a far higher ceiling
        if asked > cap:                                  # an ISK value in the m³ box, most likely
            raise PlanError(f"{asked:,.0f} m³ is more than a quote covers (up to {cap:,} m³) · check the m³")
        if kind == "bulk":
            if not pickups or not to:
                raise PlanError("Pickups and a hub expected")
            quote, plan = quoting.bulk(db, pickups, to, discount=discount, hulls=hulls, s=s, avoid=avoid, tier=tier)
            total = sum(v for _n, v in pickups)
            hub = jump.find_system(db, to)
            names = [pricing.route_between(db, n, to, s).frm for n, _v in pickups]
            out["label"] = f"{' + '.join(dict.fromkeys(names))} → {hub.name} · {total:,.0f} m³"
            out["sim"] = {"kind": "bulk", "to": hub.name, "pickups": [[n, v] for n, v in zip(names, (v for _n, v in pickups))],
                          "m3": total, "discount": discount}
            if local:                                    # structure to structure in one system: freighters
                from app.services.hauling_v2 import freighters
                out["local"], out["freighters"] = True, freighters.plans(db, total)
                out["sim"]["local"] = True
        else:
            if not frm or not to or m3 <= 0:
                raise PlanError("From, to and m³ expected")
            quote, plan = quoting.courier(db, frm, to, m3, collateral=collateral, tier=tier,
                                          discount=discount, s=s, avoid=avoid)
            route = pricing.route_between(db, frm, to, s)
            if plan is not None:               # the same round trip from home, with its steps to read
                planner, _stand_in = quoting.planner_for(db, s, avoid)
                plan = planner.couriers([Courier("quote", planner.system_id(route.frm),
                                                 planner.system_id(route.to), m3)], from_home=True)
            out["label"] = f"{route.frm} → {route.to} · {m3:,.0f} m³"
            out["sim"] = {"kind": "courier", "frm": route.frm, "to": route.to, "m3": m3,
                          "collateral": collateral, "tier": tier, "discount": discount}
    except PlanError as e:
        out["error"] = str(e)
        _finish_run(db, run)
        return out
    if plan is not None:
        _absorb(run, plan)
    _finish_run(db, run)
    if not quote.refusal:
        rate_segments(run["steps"], quote.total)
    out.update(quote=quote, strip=_strip(quote), discord=discord_line(out["label"], quote))
    return out


def discord_line(label: str, quote: pricing.Quote) -> str:
    """The quote as one message to paste to a customer: the route, the price, nothing private."""
    if quote.refusal:
        return f"{label}: {pricing.refusal_text(quote.refusal)}"
    line = f"**{label}**" + (" · 🍒 CDSY flat rate" if quote.cherry_rate else "") + f"\nPrice: **{quote.price:,.0f} ISK**"
    if quote.collateral_fee:
        line += f" + {quote.collateral_fee:,.0f} ISK collateral fee ({quote.collateral_note}) = **{quote.total:,.0f} ISK**"
    return line


def save_simulation(db: Session, sim: dict, *, pin: bool = False, name: str = "",
                    s: pricing.Settings | None = None) -> HaulPriceSnapshot | None:
    """Keep a simulation: priced again now and frozen in the Ledger; pinned, it also sits on
    the Board as expected work until removed."""
    r = simulate(db, kind=sim.get("kind", "courier"), frm=sim.get("frm", ""), to=sim.get("to", ""),
                 m3=float(sim.get("m3") or 0.0), pickups=[(n, float(v)) for n, v in sim.get("pickups") or []],
                 collateral=float(sim.get("collateral") or 0.0), tier=sim.get("tier") or pricing.TIER_INITIATIVE,
                 discount=float(sim.get("discount") or 0.0), s=s)
    if r["quote"] is None or r["quote"].refusal:
        return None
    row = snapshots.record(db, r["quote"], label=r["label"], source="quote")
    data = json.loads(row.data)
    data.update(sim={**r["sim"], "name": name.strip()[:60]}, pinned=bool(pin))
    row.data = json.dumps(data)
    db.flush()
    return row


def count_for(db: Session, snapshot_id: int, group_id: int | None, paid: float = 0.0,
              at: datetime | None = None) -> bool:
    """A saved simulation flown for a customer outside a contract (done by hand): counted as a
    finished haul of theirs, with what they paid, so it shows in their history and totals.
    It leaves the Board. group_id None undoes it (back on the Board)."""
    row = db.get(HaulPriceSnapshot, snapshot_id)
    if row is None:
        return False
    data = json.loads(row.data or "{}")
    if not data.get("sim"):
        return False
    if group_id is None:
        data.pop("counted", None)
        data["pinned"] = True
    else:
        data["counted"] = {"gid": int(group_id), "paid": float(paid or 0.0),
                           "at": (at or utcnow()).isoformat()}
        data["pinned"] = False
    row.data = json.dumps(data)
    db.flush()
    return True


def unpin(db: Session, snapshot_id: int) -> bool:
    row = db.get(HaulPriceSnapshot, snapshot_id)
    if row is None or not _sim_of(row):
        return False
    data = json.loads(row.data)
    data["pinned"] = False
    row.data = json.dumps(data)
    db.flush()
    return True


def old_jobs(db: Session, limit: int = 12) -> list[BulkJob]:
    """Bulk jobs that already happened, newest first, for re-pricing."""
    return list(db.scalars(select(BulkJob).where(BulkJob.status.in_(("delivered", "closed")))
                           .order_by(BulkJob.last_issued_at.desc()).limit(limit)))


def reprice(db: Session, job: BulkJob, *, hulls: int | str = "auto", s: pricing.Settings | None = None) -> dict:
    """An old bulk job through today's engine, shaped like a simulation."""
    s = s or pricing.load_settings(db)
    r = quoting.reprice_job(db, job, hulls=hulls, s=s)
    pilots, stand_in = crew(db, s)
    run = _new_run(pilots, stand_in)
    if r["plan"] is not None:
        _absorb(run, r["plan"])
    _finish_run(db, run)
    if r["quote"] and not r["quote"].refusal:
        rate_segments(run["steps"], r["quote"].total)
    label = f"{job.requester} · {job.code or job.id}"
    out = {"kind": "bulk", "quote": r["quote"], "run": run, "error": r["error"], "label": label, "sim": None,
           "strip": _strip(r["quote"], r["charged"] or None) if r["quote"] else None, "job": job,
           "charged": r["charged"], "booked": r["booked_fuel"], "difference": r.get("difference"),
           "difference_share": r.get("difference_share"), "skipped_m3": r["skipped_m3"]}
    if r["quote"]:
        out["discord"] = discord_line(label, r["quote"])
    return out


# ------------------------------------------------------------------ the map

def map_payload(db: Session, steps: list[dict], pilots: list[fleet.Pilot], stand_in: bool = False,
                s: pricing.Settings | None = None, local: list[dict] | None = None,
                stops: list[dict] | None = None) -> dict | None:
    """Plain data for the map: the systems around home, the hubs and the plan (true
    positions and the in-game 2D layout), their gates, the layers (hubs, tether, jammed,
    incursion, kick-out, where each pilot is) and the plan's jumps in step order."""
    s = s or pricing.load_settings(db)
    home = jump.find_system(db, s.home)
    if home is None:
        return None
    on_plan: set[int] = set()
    for st in steps:
        if st["kind"] == "jump":
            on_plan |= {st["from_id"], st["to_id"]}
    on_plan |= {i for r in stops or [] for i in (r["id"], r["to"])}     # a pickup already hauled still shows
    hubs = {h.system_id: h for h in (jump.find_system(db, n) for n in s.hubs) if h is not None}
    anchors = {a.system_id: a for a in [home, *hubs.values(),
                                        *(m for m in (db.get(MapSystem, i) for i in on_plan | {
                                            j["system_id"] for j in local or []}) if m is not None)]}
    xs, zs = [a.x for a in anchors.values()], [a.z for a in anchors.values()]
    pad = MAP_REACH_LY * jump.LY_M
    rows = [m for m in db.scalars(select(MapSystem).where(
        MapSystem.x >= min(xs) - pad, MapSystem.x <= max(xs) + pad,
        MapSystem.z >= min(zs) - pad, MapSystem.z <= max(zs) + pad)) if m.system_id < 31_000_000]
    if len(rows) > MAP_MAX:                      # too many to draw: keep the nearest to an anchor
        rows = sorted(rows, key=lambda m: min(jump.ly(a, m) for a in anchors.values()))[:MAP_MAX]
    systems = {m.system_id: m for m in rows} | anchors
    ids = list(systems)
    idx = {sid: i for i, sid in enumerate(ids)}
    tether, kick = marked_systems(db, TETHER_KEY), marked_systems(db, KICKOUT_KEY)
    jam, inc = jump.jammed(db), jump.incursions(db)
    schematic = all(m.sx is not None and m.sy is not None for m in systems.values())
    nodes = []
    for sid, m in systems.items():
        node = {"id": sid, "n": m.name, "s": round(m.security or 0.0, 1), "x": round(m.x / jump.LY_M, 3),
                "y": round(-m.z / jump.LY_M, 3)}
        if schematic:
            node["sx"], node["sy"] = round(m.sx / jump.LY_M, 3), round(-m.sy / jump.LY_M, 3)
        flags = ("o" if sid == home.system_id else "") + ("h" if sid in hubs else "") + \
                ("t" if sid in tether else "") + ("k" if sid in kick else "") + \
                ("i" if sid in inc else "j" if sid in jam else "")
        if flags:
            node["f"] = flags
        nodes.append(node)
    gates = [[idx[a], idx[b]] for a, b in db.execute(select(MapGate.from_id, MapGate.to_id).where(
        MapGate.from_id.in_(ids), MapGate.to_id.in_(ids))) if a < b]
    jumps = [{"n": st["n"], "jn": st.get("jn", st["n"]), "a": idx[st["from_id"]], "b": idx[st["to_id"]], "ly": st["ly"],
              "loaded": st["loaded"], "pilots": st["pilots"]}
             for st in steps if st["kind"] == "jump" and st["from_id"] in idx and st["to_id"] in idx]
    where = [] if stand_in else [{"name": p.name, "hull": p.hull,
                                  "at": idx.get(p.system_id or home.system_id, idx[home.system_id])} for p in pilots]
    for w in where:                                  # light-years from this hull to every system shown
        here = systems[ids[w["at"]]]
        w["ly"] = [round(jump.ly(here, systems[sid]), 1) for sid in ids]
    here = {}                                    # in-system jobs, one ring per system
    for j in local or []:
        if j["system_id"] in idx:
            here.setdefault(idx[j["system_id"]], []).append(j["code"] or j["title"])
    return {"local": [{"at": i, "codes": c} for i, c in here.items()],
            "stops": [{"at": idx[r["id"]], "to": idx[r["to"]], "m3": r["m3"], "left": r["left"], "wait": r["wait"]}
                      for r in stops or [] if r["id"] in idx and r["to"] in idx],
            "nodes": nodes, "gates": gates, "jumps": jumps, "pilots": where, "schematic": schematic,
            "range": round(max((p.range_ly for p in pilots), default=10.0), 2), "home": idx[home.system_id]}


def pair_quote(db: Session, run: dict | None, s: pricing.Settings | None = None) -> dict | None:
    """One price for two jobs flown as one shuttle (ticked together, running opposite ways):
    each job's own engine price, the total, the shuttle's fuel and the profit, beside what
    flying them one after the other would burn. The smaller direction is the return load, the
    one a discount would go on. None when the run isn't a two-way pair of jobs."""
    pair = (run or {}).get("pair")
    if not pair:
        return None
    s = s or pricing.load_settings(db)
    sides = []
    for side in ("big", "small"):
        jobs = []
        for ref in pair[side]:
            what, _, ident = ref.partition(":")
            if what != "job" or not ident.isdigit():
                return None                       # a simulation or courier in the pair: no single price
            job = db.get(BulkJob, int(ident))
            r = quoting.reprice_job(db, job, s=s) if job is not None else None
            if r is None or r["quote"] is None:
                return None
            jobs.append({"id": job.id, "code": job.code or str(job.id), "who": job.requester, "price": r["quote"].price,
                         "charged": r["charged"] or None, "m3": job.m3 or 0.0})
        sides.append({"from": pair[f"{side}_from"], "to": pair[f"{side}_to"], "jobs": jobs, "loads": pair[f"{side}_loads"],
                      "price": sum(j["price"] for j in jobs), "m3": sum(j["m3"] for j in jobs),
                      "alone": pair[f"alone_{side}"]})
    big, small = sides
    price = big["price"] + small["price"]
    separate = pair["alone_big"] + pair["alone_small"]
    return {"out": big, "back": small, "price": price, "fuel": pair["isk"], "profit": price - pair["isk"],
            "separate": separate, "separate_profit": price - separate, "saving": separate - pair["isk"],
            "back_fuel": max(0.0, pair["isk"] - pair["alone_big"]),      # what the return load adds
            "loads": big["loads"] + small["loads"]}


def save_pair_link(db: Session, out_job: int, back_job: int, discount: float, s: pricing.Settings | None = None):
    """The combined link for two jobs running opposite ways: their prices as quoted now and the
    return discount, kept so the customer's page shows exactly what they were offered. The same
    two jobs again update the one link. None when they aren't such a pair."""
    from app.models import HaulPairLink
    run = plan_selection(db, [out_job, back_job], [], s=s)
    q = pair_quote(db, run, s)
    if q is None or len(q["out"]["jobs"]) != 1 or len(q["back"]["jobs"]) != 1:
        return None
    o, b = q["out"]["jobs"][0], q["back"]["jobs"][0]
    row = db.scalar(select(HaulPairLink).where(HaulPairLink.out_job_id == o["id"], HaulPairLink.back_job_id == b["id"]))
    if row is None:
        row = HaulPairLink(out_job_id=o["id"], back_job_id=b["id"])
        db.add(row)
    row.out_price, row.back_price = o["price"], b["price"]
    row.discount = min(1.0, max(0.0, discount))
    db.flush()
    return row
