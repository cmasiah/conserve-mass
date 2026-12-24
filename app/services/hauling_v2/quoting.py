"""Hauling v2 quoting: a route and a volume in, a price out. This is the one door the
site, the simulator and the Discord bot all use, so they can never disagree.

It joins the parts: the fleet (who can fly, what they burn), the planner (the fuel for the
real trip), the competitor quotes on file and the pricing rules.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.services import jump
from app.services.hauling_v2 import competitors, fleet, pricing
from app.services.hauling_v2.planner import Courier, Plan, PlanError, Planner, Stop


NOMAD_FUEL_PER_LY = 2460.0        # isotopes per LY at 0.30, before economizers


def reference_pilot(s: pricing.Settings = pricing.DEFAULTS) -> fleet.Pilot:
    """A stand-in Nomad with Prototype economizers, for quoting before any pilot is linked
    (or when hull data hasn't loaded): 2,460 isotopes per LY, 10 LY, the reference holds."""
    p = jump.Profile(0, "Reference Nomad", ship_name="Nomad", hull_fuel=NOMAD_FUEL_PER_LY,
                     range_ly=10.0, fuel_per_ly=NOMAD_FUEL_PER_LY,
                     bonus=dict(jump.BONUS_DEFAULTS), fuel_type=17889)
    return fleet.Pilot(p, econ_saving=0.10, limits=tuple(s.load_limits))


def planner_for(db: Session, s: pricing.Settings | None = None, avoid=None) -> tuple[Planner, bool]:
    """(a planner over the real fleet, staged at home and rested, or over the reference
    Nomad when nobody is ready; whether the stand-in was used)."""
    s = s or pricing.load_settings(db)
    pilots = fleet.detect(db, s)
    # A quote is priced from a standing start at home, so it is the same whenever it is asked for.
    return Planner(db, _at_home(pilots) if pilots else [reference_pilot(s)], s, avoid=avoid), not pilots


class Blocked(PlanError):
    """A pickup or drop in a system nothing can be hauled to right now: an incursion or a cyno
    jammer. Nobody lands next door and gates in for it, so it isn't quoted anywhere."""

    def __init__(self, system: str, why: str):
        self.system, self.why = system, why
        super().__init__(f"No pickups or drops in {system} right now ({why}).")


def blocked_end(db: Session, *names: str) -> tuple[str, str] | None:
    """(system, why) for the first of these systems no cyno can be lit in (an incursion or a
    cyno jammer), else None. The one check every quote uses: the bot, Quote & Simulate, bulk."""
    bad = jump.jammed(db)
    for name in names:
        ms = jump.find_system(db, name or "")
        if ms is not None and ms.system_id in bad:
            return ms.name, bad[ms.system_id]
    return None


def courier(db: Session, frm: str, to: str, m3: float, *, collateral: float = 0.0,
            tier: str = pricing.TIER_INITIATIVE, discount: float = 0.0,
            s: pricing.Settings | None = None, avoid=None, live: bool = True) -> tuple[pricing.Quote, Plan | None]:
    """Price one courier between two systems by name. The plan is the standalone round
    trip from home the floor was built on (None when the quote was refused). `live` refuses a
    pickup or drop that can't be reached today (incursion, cyno jammer); the ledger turns it
    off to price contracts already flown."""
    s = s or pricing.load_settings(db)
    route = pricing.route_between(db, frm, to, s)
    if route is None:
        raise PlanError(f"Unknown system: {frm if jump.find_system(db, frm) is None else to}")
    if live and (stuck := blocked_end(db, route.frm, route.to)):
        raise Blocked(*stuck)
    if route.frm.strip().lower() == route.to.strip().lower() and not pricing.home_to_home(route, s):
        raise PlanError(f"Pickup and drop are both {route.frm}: that's a move inside one system, not a courier.")
    saved = competitors.saved_map(db)
    if m3 > s.courier_max_m3 or collateral > s.courier_max_collateral or pricing.home_to_home(route, s) \
            or m3 < s.small_max_m3 - 1e-6:
        # refused, in the home system, or small enough for a blockade runner: no fuel to plan
        return pricing.courier_quote(route, m3, 0.0, collateral=collateral, tier=tier, saved=saved, s=s), None
    planner, _stand_in = planner_for(db, s, avoid)
    plan = planner.standalone(Courier("quote", planner.system_id(route.frm), planner.system_id(route.to), m3))
    quote = pricing.courier_quote(route, m3, plan.isk, collateral=collateral, tier=tier,
                                  discount=discount, saved=saved, s=s)
    return quote, plan


def bulk(db: Session, pickups: list[tuple[str, float]], hub: str, *, discount: float = 0.0,
         hulls: int | str = "auto", s: pricing.Settings | None = None, avoid=None,
         tier: str = pricing.TIER_INITIATIVE) -> tuple[pricing.Quote, Plan]:
    """Price a bulk job: [(pickup system, m3)] to one hub, on the real re-based plan.

    A pickup in the hub's own system is freighter work (structure to structure, no jumps), at
    the single-system rate, as a real job's is: every pickup there gives a freighter quote and
    no jump plan (None); some there adds their m³ at that rate to the jump job's price."""
    s = s or pricing.load_settings(db)
    hub_sys = jump.find_system(db, hub)
    if hub_sys is None:
        raise PlanError(f"Unknown system: {hub}")
    local_m3, remote = 0.0, []
    for name, m3 in pickups:
        ms = jump.find_system(db, name)
        if ms is None:
            raise PlanError(f"Unknown system: {name}")
        if ms.system_id == hub_sys.system_id:
            local_m3 += m3
        else:
            remote.append((name, m3))
    if not remote:
        return pricing.local_bulk_quote(local_m3, s=s), None
    planner, _stand_in = planner_for(db, s, avoid)
    hub_id = planner.system_id(hub)
    stops, priced = [], []
    if stuck := blocked_end(db, hub, *(n for n, _m3 in remote)):
        raise Blocked(*stuck)
    for name, m3 in remote:
        route = pricing.route_between(db, name, hub, s)
        if route is None:
            raise PlanError(f"Unknown system: {name}")
        stops.append(Stop(planner.system_id(route.frm), m3, ((route.frm, m3),)))
        priced.append(pricing.Pickup(route, m3))
    plan = planner.bulk(stops, hub_id, hulls=hulls)
    quote = pricing.bulk_quote(priced, plan.isk, discount=discount, saved=competitors.saved_map(db), tier=tier, s=s)
    _add_local(quote, local_m3, s)                 # the in-system part, by freighter
    return quote, plan


# ------------------------------------------------------------------ old jobs, re-priced

def _at_home(pilots: list[fleet.Pilot]) -> list[fleet.Pilot]:
    """The fleet as if staged at home and rested: an old job is priced on its own merits,
    not on where the hulls happen to be tonight."""
    from dataclasses import replace
    return [replace(p, system_id=None, system=None, fatigue_min=0.0) for p in pilots]


def reprice_job(db: Session, job, *, hulls: int | str = "auto", s: pricing.Settings | None = None) -> dict:
    """Run a bulk job that already happened through the engine: what it would be quoted
    today, next to what was actually charged. Uses the job's own pickups and destination,
    the customer's current discount, today's isotope prices and the competitor quotes now
    on file, so it answers "what should this have been under the new rules?", not "what
    was the market that day?".

    Returns the quote and plan (None with an `error` when it can't be planned), what was
    charged, the difference (positive = you charged more than the quote) and the fuel you
    booked when you flew it."""
    from app.models import MapSystem
    from app.services import bulk as bulk_svc
    from app.services.hauling_v2 import customers
    s = s or pricing.load_settings(db)
    out = {"job_id": job.id, "code": job.code, "requester": job.requester, "m3": job.m3,
           "issued": job.first_issued_at, "status": job.status, "quote": None, "plan": None,
           "error": None, "skipped_m3": 0.0}
    out["charged"] = float(job.upfront_isk if job.price_mode == "upfront" else (job.agreed_reward_isk or 0.0))
    out["upfront"] = job.price_mode == "upfront"
    out["booked_fuel"] = float(sum(c.fuel_isk or 0.0 for c in job.costs))
    from app.services import hauls
    hub = db.get(MapSystem, job.dest_system_id) if job.dest_system_id else bulk_svc.nearest_hub(db, job)
    by_hand = hauls.job_route(job)
    if by_hand is not None:                             # a route set by hand: its stops, coming in to its hub
        hub = db.get(MapSystem, by_hand[0])             # (goods going out from the hub price the same)
    if hub is None:
        out["error"] = "No destination is set for this job."
        return out
    out["hub"] = hub.name
    out["by_hand"] = by_hand is not None
    # Each contract goes from its pickup system to its own drop-off (set per station), else
    # the job's: one lane per (pickup, drop-off). A lane inside one system is freighter work.
    lanes: dict[tuple[int, int], float] = {}
    for r in by_hand[1] if by_hand is not None else ():
        lanes[(r["s"], hub.system_id)] = lanes.get((r["s"], hub.system_id), 0.0) + r["m3"]
    for c in () if by_hand is not None else job.live:
        pick = c.start_location.system_id if c.start_location else None
        drop = c.drop_system_id or hub.system_id
        if not pick:
            out["skipped_m3"] += c.volume_m3 or 0.0    # a pickup whose system was never resolved
            continue
        lanes[(pick, drop)] = lanes.get((pick, drop), 0.0) + (c.volume_m3 or 0.0)
    names = dict(db.execute(select(MapSystem.system_id, MapSystem.name)
                            .where(MapSystem.system_id.in_({x for lane in lanes for x in lane}))).all())
    local_m3 = sum(m3 for (a, b), m3 in lanes.items() if a == b and m3 > 0)
    remote = {lane: m3 for lane, m3 in lanes.items() if lane[0] != lane[1] and m3 > 0}
    out["hubs"] = sorted({names.get(b, str(b)) for _a, b in lanes})
    out["local_m3"] = local_m3
    who = customers.profile_of(db, job.live[0]) if job.live else None
    tier = who.tier if who else pricing.TIER_INITIATIVE
    discount = who.discount if who else 0.0
    if not remote and local_m3 > 0:
        # Every pickup is in its drop-off's system: a freighter job at the single-system rate.
        from app.services.hauling_v2 import freighters
        fr = freighters.plans(db, local_m3)
        quote = pricing.local_bulk_quote(local_m3, s=s)
        pricing.one_time(quote, job.discount)
        out["pickups"] = [(hub.name, local_m3)]
        out.update(quote=quote, plan=None, freighters=fr, local=True, should=quote.price,
                   difference=out["charged"] - quote.price,
                   difference_share=(out["charged"] / quote.price - 1) if quote.price else None)
        return out
    if not remote:
        out["error"] = "Nothing in this job needs hauling to its destination."
        return out
    pilots = fleet.detect(db, s)
    stand_in = not pilots
    route = {lane: pricing.route_between(db, names.get(lane[0], ""), names.get(lane[1], ""), s) for lane in remote}
    if any(r is None for r in route.values()):
        out["error"] = "A pickup or drop-off system isn't on the map."
        return out
    priced = [pricing.Pickup(route[lane], m3) for lane, m3 in remote.items()]
    out["pickups"] = [(pk.route.frm, pk.m3) for pk in priced] + ([(hub.name, local_m3)] if local_m3 else [])
    ref = f"job:{job.id}"
    by_hub: dict[int, dict[int, dict]] = {}
    for (a, b), m3 in remote.items():
        by_hub.setdefault(b, {})[a] = {ref: m3}

    def quote_of(lanes_: dict, fuel: float) -> pricing.Quote:
        return pricing.bulk_quote([pricing.Pickup(route[lane], m3) for lane, m3 in lanes_.items()], fuel,
                                  discount=discount, tier=tier, saved=competitors.saved_map(db), s=s)
    try:
        planner = Planner(db, _at_home(pilots) if pilots else [reference_pilot(s)], s)
        alone = {b: planner.bulk([Stop(a, m3[ref], ((ref, m3[ref]),)) for a, m3 in stops.items()], b, hulls=hulls)
                 for b, stops in by_hub.items()}
        from app.services.hauling_v2 import board                    # (lazy: board imports this module)
        pair = board._shuttle_pair(by_hub) if len(by_hub) == 2 else None
        if pair is not None:                                         # opposite ways: one shuttle
            a, b = pair
            plan = board._plan_shuttle(planner, (a, b), (by_hub[b][a], by_hub[a][b]), hulls, True)
            fuel = plan.isk
        else:
            plan = max(alone.values(), key=lambda p: p.isk)          # the biggest leg, for the manifest
            fuel = sum(p.isk for p in alone.values())
    except PlanError as e:
        out["error"] = str(e)
        return out
    quote = quote_of(remote, fuel)
    _add_local(quote, local_m3, s)
    if job.reprocess:                                                # what the loot became, moved in-system
        from app.services.hauling_v2 import reprocess
        rp = reprocess.plan(db, job, s)
        out["reprocess"] = rp
        if rp and rp["move"] and not quote.refusal:                 # by freighter, at the in-system rate
            extra = rp["m3"] * s.local_rate
            quote.price += extra
            quote.target += extra
            if quote.list_price:
                quote.list_price += extra
            quote.terms["reprocess_m3"], quote.terms["reprocess_isk"] = rp["m3"], extra
        if rp and not quote.refusal:                                 # the reprocessing tax, back to the ISK
            paid = reprocess.tax_total(db, job)
            tax = paid or reprocess.tax_estimate(db, rp["expected"], s)
            if tax:
                quote.price += tax
                quote.target += tax
                if quote.list_price:
                    quote.list_price += tax
                quote.terms["reprocess_tax"], quote.terms["reprocess_tax_paid"] = tax, bool(paid)
    if len(by_hub) > 1:                                              # each drop-off as a job of its own
        apart = [quote_of({lane: m3 for lane, m3 in remote.items() if lane[1] == b}, alone[b].isk) for b in by_hub]
        out["apart"] = {"price": sum(q.price for q in apart) + local_m3 * s.local_rate,
                        "fuel": sum(p.isk for p in alone.values()), "jobs": len(apart)}
        out["together"] = {"price": quote.price, "fuel": fuel, "shuttle": pair is not None}
        # Never more than the customer would pay sending each drop-off as its own job (a
        # Cherry hub lane's fixed price stands alone, but one floor over the whole job
        # would take it in): the cheaper of the two is the quote.
        cheaper = out["apart"]["price"] - quote.price
        if cheaper < -0.5 and not quote.refusal:
            quote.price += cheaper
            quote.target += cheaper
            if quote.list_price:
                quote.list_price += cheaper
            quote.terms["priced_apart"] = True
            out["together"]["priced_apart"] = True
    pricing.one_time(quote, job.discount)                            # yours, on this job only
    # What each contract would cost on its own: its lane, its share of that drop-off's fuel.
    per: dict[int, dict] = {}
    hub_m3 = {b: sum(m3 for (_a, bb), m3 in remote.items() if bb == b) for b in by_hub}
    for c in () if by_hand is not None else job.live:
        pick = c.start_location.system_id if c.start_location else None
        drop = c.drop_system_id or hub.system_id
        m3 = c.volume_m3 or 0.0
        if not pick or m3 <= 0:
            continue
        lane = f"{names.get(pick, '?')} → {names.get(drop, '?')}"
        if pick == drop:
            per[c.contract_id] = {"lane": lane, "price": m3 * s.local_rate}
        elif drop in alone:
            share = alone[drop].isk * m3 / hub_m3[drop] if hub_m3.get(drop) else 0.0
            per[c.contract_id] = {"lane": lane, "price": quote_of({(pick, drop): m3}, share).price}
    out["per_contract"] = per
    out["legs"] = lane_costs(quote, [plan] if pair is not None or len(alone) == 1 else list(alone.values()))
    if by_hand is not None and by_hand[2]:                           # out from the hub: shown the way the goods go
        for leg in out["legs"]:
            if leg["frm"]:
                leg["frm"], leg["to"] = leg["to"], leg["frm"]
    out.update(quote=quote, plan=plan, stand_in_fleet=stand_in, should=quote.price,
               difference=out["charged"] - quote.price,
               difference_share=(out["charged"] / quote.price - 1) if quote.price else None)
    return out


def lane_costs(quote: pricing.Quote, plans: list) -> list[dict]:
    """What each lane (pickup → drop-off) of a bulk quote costs and earns: its loads, jumps and
    fuel as the plan flies them, and its part of the price. Adds up to the quote's jump price
    and fuel; jumps after the last delivery are the trip home."""
    rows: dict[tuple[str, str], dict] = {}

    def row(a, b):
        return rows.setdefault((a, b), {"frm": a, "to": b, "ly": 0.0, "m3": 0.0, "loads": 0, "jumps": 0, "fuel": 0.0,
                                        "price": 0.0, "competitor": 0.0, "rate_card": 0.0})
    raw: dict[tuple[str, str], float] = {}
    handling = 1 + (quote.terms or {}).get("handling", 0.0)
    for ld in quote.loads:
        k = (ld["from"], ld["to"])
        r = row(*k)
        r["ly"] = ld["ly"]
        r["m3"] += ld["m3"]
        r["competitor"] += ld["competitor"]
        r["rate_card"] += ld["rate_card"]
        raw[k] = raw.get(k, 0.0) + ld["price"] * (1 if ld["hub"] else handling)
    t = quote.terms or {}
    extras = (((t.get("local_m3") or 0.0) * (t.get("local_rate") or 0.0) + (t.get("reprocess_isk") or 0.0))
              * (1 - (t.get("job_discount") or 0.0)) + (t.get("reprocess_tax") or 0.0))
    total = sum(raw.values())
    for k, v in raw.items():
        rows[k]["price"] = (quote.price - extras) * v / total if total else 0.0
    for plan in plans:
        jumps, pickup = [], None                       # since the last delivery
        for st in plan.steps:
            if st["kind"] == "jump":
                jumps.append(st["isk"])
            elif st["kind"] == "load":
                pickup = st["system"]
                loads = len(st["m3"])
            elif pickup is not None:
                r = row(pickup, st["system"])
                r["jumps"] += len(jumps)
                r["fuel"] += sum(jumps)
                r["loads"] += loads
                jumps, pickup = [], None
        if jumps:
            r = row("", "Home")
            r["jumps"] += len(jumps)
            r["fuel"] += sum(jumps)
    for r in rows.values():
        r["profit"] = r["price"] - r["fuel"]
    return sorted(rows.values(), key=lambda r: (not r["frm"], -r["m3"]))


def _add_local(quote: pricing.Quote, local_m3: float, s: pricing.Settings) -> None:
    """A bulk job's in-system part (pickup and drop-off in one system), by freighter at the
    single-system rate, on top of its jump price."""
    if local_m3 <= 0 or quote.refusal:
        return
    extra = local_m3 * s.local_rate
    quote.price += extra
    quote.target += extra
    if quote.list_price:
        quote.list_price += extra
    quote.m3 += local_m3
    quote.terms["local_m3"], quote.terms["local_rate"] = local_m3, s.local_rate


def reprice_jobs(db: Session, jobs, **kw) -> dict:
    """Several old jobs at once, with totals: what you charged, what the engine would
    have, and how far apart they are. Jobs that can't be planned are listed, not counted."""
    rows = [reprice_job(db, j, **kw) for j in jobs]
    ok = [r for r in rows if r["quote"] is not None and r["charged"] > 0]
    charged, should = sum(r["charged"] for r in ok), sum(r["should"] for r in ok)
    return {"rows": rows, "counted": len(ok), "unpriced": sum(1 for r in rows if r["quote"] is not None and r["charged"] <= 0),
            "failed": sum(1 for r in rows if r["quote"] is None), "charged": charged, "should": should,
            "difference": charged - should, "difference_share": (charged / should - 1) if should else None,
            "under": sum(1 for r in ok if r["difference"] < 0), "over": sum(1 for r in ok if r["difference"] > 0)}
