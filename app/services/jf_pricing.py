"""JF pricing sidecar: the rate is the price, and floors protect the margin.

Read-only: it prices a haul plan (`haul_plan.plan` / `plan_tour` / `plan_multi` output, or
plain legs) and returns a `pricingQuote` next to it. Nothing in the planner or fuel
calculator changes. ENABLE_JF_PRICING_ENGINE = False turns it off.

The customer pays the advertised rate on their volume: 160 ISK/m3 when the loaded journey
is one jump (<= MAX_JUMP_LY), 260 ISK/m3 beyond that. Empty legs (getting to the pickup,
getting home) are NOT billed as a line item. Instead the whole trip is costed, every leg
flown by every hull, and the quote never drops under that cost plus PROFIT_MARGIN:

    quote = max(volume x rate + collateral fee,
                minimum contract / multi-jump floor,
                trip cost x (1 + PROFIT_MARGIN))

so a big haul pays exactly the rate, and a small, far or multi-jump one is lifted by a
floor. Client-billed volume is anchored to ceil(m3 / HULL_CAPACITY_M3) hulls, so flying
extra hulls raises the quote only when their fuel pushes the cost floor up.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

# ---------------------------------------------------------------- configuration
ENABLE_JF_PRICING_ENGINE = True
HOME_SYSTEM = "AC2E-3"
HUB_SYSTEM = "C-N4OD"
ISOTOPE_PRICE_ISK = 600.0                 # used only when no price comes from the fuel calculator
MAX_JUMP_LY = 10.0                        # one JF jump; beyond this is multi-jump / outer pocket
HULL_CAPACITY_M3 = 340_000                # usable per hull per trip
BASE_RATE_1J = 160.0                      # ISK/m3, loaded journey <= MAX_JUMP_LY
BASE_RATE_2J = 260.0                      # ISK/m3, loaded journey > MAX_JUMP_LY
# A cyno burns liquid ozone once per light (one per fleet jump, whatever the hull count):
# 800 units for an industrial cyno, about 85 ISK each, so roughly 68k ISK a jump.
LIQUID_OZONE_PRICE_ISK = 85.0
CYNO_LIQUID_OZONE_UNITS = 800
CYNO_COST_PER_JUMP_ISK = CYNO_LIQUID_OZONE_UNITS * LIQUID_OZONE_PRICE_ISK
OPERATING_OVERHEAD_ISK_PER_LY = 0.0       # optional: wear, risk or time you want costed per LY flown
JUMP_TIME_COST_ISK = 0.0                  # optional per-jump cost for time / fatigue waits
PROFIT_MARGIN = 0.25                      # quote >= trip cost x 1.25
MAX_HULLS = 3                             # JFs you can fly at once; more volume = another wave
LOCAL_RATE_ISK_PER_M3 = 5.0               # moving stock between structures inside HOME_SYSTEM
# Competitor-anchored route fee: they charge max(160 x m3, a fee that depends on the route and
# not on the volume). Observed quotes to C-N4OD as (loaded one-way LY, jumps, ISK); the fee fits
# jumps x A + LY x B to within about 1%. Add points as you see more quotes (a quote to a
# destination other than C-N4OD would show whether the destination matters).
COMPETITOR_ANCHOR_ENABLED = True
COMPETITOR_POINTS: list[tuple[float, int, float]] = [
    (1.2, 1, 30_000_000.0),        # B32-14 -> C-N4OD, 55k m3
    (3.0, 1, 35_017_600.0),        # K8L-X7 -> C-N4OD
    (3.6, 1, 37_124_000.0),        # 3WE-KY -> C-N4OD
    (5.661, 1, 43_888_800.0),      # AC2E-3 -> C-N4OD, same from 5k to 230k m3
    (12.571, 2, 91_916_800.0)]     # Y-2ANO -> C-N4OD, 100k m3
UNDERCUT = 0.10                           # price this far under the competitor's route fee
# Display only: show the price as a list price with this much off. What the customer pays is
# unchanged. (Because the anchor sits UNDERCUT under the competitor's fee, the list price comes
# out at about the competitor's own price.)
DISPLAY_DISCOUNT = 0.10
COLLATERAL_FREE_ISK = 5_000_000_000
COLLATERAL_FEE_RATE = 0.005               # on the part above COLLATERAL_FREE_ISK (courier only)
MULTI_JUMP_FLOOR_ISK = 0.0                # flat floor for >10 LY runs; 0 = off, the trip-cost floor decides
MIN_CONTRACT_TRUNK_ISK = 15_000_000       # run touches HOME_SYSTEM / HUB_SYSTEM
MIN_CONTRACT_OFFROUTE_ISK = 25_000_000
BULK_DISCOUNT = 0.10                      # approved bulk clients, on the volume charge only
APPROVED_BULK_ENTITIES: set[str] = set()  # names allowed to claim the bulk discount
HULL_FUEL_PER_LY = {"Nomad": 2460.0, "Anshar": 2820.0}   # isotopes/LY at 0.30; fallback only
DEFAULT_HULL = "Nomad"

FLAG_MULTI_JF = "MULTI_JF_FUEL_FLOOR_TRIGGERED"
FLAG_PROFIT = "PROFIT_FLOOR_TRIGGERED"
FLAG_MULTI_JUMP = "MULTI_JUMP_FLOOR_TRIGGERED"
FLAG_MIN_TRUNK = "MIN_CONTRACT_TRUNK_TRIGGERED"
FLAG_MIN_OFF = "MIN_CONTRACT_OFFROUTE_TRIGGERED"
FLAG_LOCAL = "LOCAL_TRANSFER"
FLAG_ANCHOR = "COMPETITOR_ANCHOR_APPLIED"
FLAG_RETURN_HOME = "RETURN_HOME_ADDED_TO_JOB"


# ---------------------------------------------------------------- normalized inputs
@dataclass
class Leg:
    frm: str
    to: str
    ly: float
    loaded: bool
    hulls: int = 1
    fuel_isotopes: float | None = None     # total over all hulls on this leg
    fuel_isk: float | None = None          # total over all hulls (from the fuel calculator)
    hull: str = DEFAULT_HULL
    jumps: int = 1


@dataclass
class Pickup:
    system: str
    m3: float
    loaded_ly: float                       # loaded LY this cargo rides before it's delivered
    loaded_jumps: int | None = None        # jumps that takes (estimated from the LY when unknown)


def rate_for(loaded_ly: float) -> float:
    return BASE_RATE_1J if loaded_ly <= MAX_JUMP_LY + 1e-9 else BASE_RATE_2J


def required_trips(volume_m3: float) -> int:
    return max(1, math.ceil(volume_m3 / HULL_CAPACITY_M3))


# ---------------------------------------------------------------- read-only adapter
def from_plan(data: dict, fuel_prices: dict[int, float] | None = None
              ) -> tuple[list[Leg], list[Pickup], int]:
    """Normalize a haul-planner result into (legs, pickups, hull_trips) without touching it.

    Reads trips[].steps[]: `jump` (ly, loaded, fuel{pilot: isotopes}, fuel_types{pilot: type}),
    `load` (at, m3) and `unload`. The planner's own empty legs (out to the pickup, home) come
    through as empty legs. A pickup's loaded journey is the loaded LY from its load step to
    the next unload in the same trip. `fuel_prices` is {isotope type id: ISK} from the
    existing fuel calculator; without it ISOTOPE_PRICE_ISK applies.
    """
    legs: list[Leg] = []
    pickups: list[Pickup] = []
    hull_trips = 0
    for tr in (data or {}).get("trips", []):
        trip_hulls = max((len(s.get("fuel") or {}) for s in tr.get("steps", []) if s["kind"] == "jump"),
                         default=len(tr.get("jfs") or []) or 1)
        if tr.get("kind") == "haul":
            hull_trips += trip_hulls
        open_pickups: list[Pickup] = []
        for st in tr.get("steps", []):
            if st["kind"] == "load":
                p = Pickup(st.get("at") or "?", float(st.get("m3") or 0), 0.0)
                open_pickups.append(p)
                pickups.append(p)
            elif st["kind"] == "unload":
                open_pickups = []
            elif st["kind"] == "jump":
                fuel = st.get("fuel") or {}
                types = st.get("fuel_types") or {}
                iso = float(sum(fuel.values())) if fuel else None
                isk = None
                if fuel and fuel_prices and all(types.get(c) in fuel_prices for c in fuel):
                    isk = sum(v * fuel_prices[types[c]] for c, v in fuel.items())
                loaded = bool(st.get("loaded"))
                ly = float(st.get("ly") or 0)
                legs.append(Leg(st.get("frm") or "?", st.get("to") or "?", ly, loaded,
                                max(1, len(fuel)), iso, isk))
                if loaded:
                    for p in open_pickups:
                        p.loaded_ly += ly
                        p.loaded_jumps = (p.loaded_jumps or 0) + 1
    return legs, pickups, hull_trips


# ---------------------------------------------------------------- the engine
def _fuel_isk(leg: Leg) -> float:
    if leg.fuel_isk is not None:
        return leg.fuel_isk
    iso = leg.fuel_isotopes
    if iso is None:
        iso = leg.ly * HULL_FUEL_PER_LY.get(leg.hull, HULL_FUEL_PER_LY[DEFAULT_HULL]) * leg.hulls
    return iso * ISOTOPE_PRICE_ISK


def _cost(leg: Leg) -> float:
    return (_fuel_isk(leg) + leg.ly * OPERATING_OVERHEAD_ISK_PER_LY
            + leg.jumps * (CYNO_COST_PER_JUMP_ISK + JUMP_TIME_COST_ISK))


def competitor_route_fee(loaded_ly: float, jumps: int | None = None) -> float:
    """The competitor's route fee for a loaded journey: least squares of A x jumps + B x LY
    through COMPETITOR_POINTS (0 when there are fewer than two points or no loaded journey)."""
    pts = COMPETITOR_POINTS
    if len(pts) < 2 or loaded_ly <= 0:
        return 0.0
    s11 = sum(j * j for _, j, _ in pts)
    s12 = sum(j * ly for ly, j, _ in pts)
    s22 = sum(ly * ly for ly, _, _ in pts)
    t1 = sum(j * y for _, j, y in pts)
    t2 = sum(ly * y for ly, _, y in pts)
    det = s11 * s22 - s12 * s12
    if abs(det) < 1e-9:
        return 0.0
    per_jump, per_ly = (t1 * s22 - t2 * s12) / det, (s11 * t2 - s12 * t1) / det
    n = jumps if jumps else max(1, math.ceil(loaded_ly / MAX_JUMP_LY - 1e-9))
    return max(0.0, per_jump * n + per_ly * loaded_ly)


def _display(final: float, volume: float) -> dict | None:
    d = DISPLAY_DISCOUNT
    if not d or not volume or final <= 0:
        return None
    lst = final / (1 - d)
    return {"listPriceIsk": _money(lst), "listIskPerM3": round(lst / volume, 2), "discountPct": round(d * 100, 1),
            "youPayIsk": _money(final), "youPayIskPerM3": round(final / volume, 2), "youSaveIsk": _money(lst - final)}


def _money(x: float) -> float:
    return round(x, 2)


def price_quote(legs: list[Leg], pickups: list[Pickup] | None = None, *,
                volume_m3: float | None = None, collateral_isk: float = 0.0,
                contract_type: str = "courier", client: str | None = None,
                is_approved_bulk: bool | None = None, hull_trips: int | None = None,
                apply_minimum: bool = True) -> dict:
    """Price one job. `legs` are every leg flown, all hulls: out to the pickup, loaded, home."""
    if contract_type not in ("courier", "bulk"):
        raise ValueError("contract_type must be 'courier' or 'bulk'")
    if not pickups:
        pickups = [Pickup(HUB_SYSTEM, float(volume_m3 or 0), sum(l.ly for l in legs if l.loaded))]
    volume = float(sum(p.m3 for p in pickups))
    if volume_m3 is not None and abs(volume_m3 - volume) > 1:
        raise ValueError("volume_m3 doesn't match the pickups' volumes")
    trips = required_trips(volume)
    active_hulls = max((l.hulls for l in legs), default=1)
    flown = hull_trips if hull_trips else active_hulls

    approved = bool(is_approved_bulk) if is_approved_bulk is not None else \
        (client is not None and client in APPROVED_BULK_ENTITIES)
    discount_on = contract_type == "bulk" and approved

    gross_volume = sum(p.m3 * rate_for(p.loaded_ly) for p in pickups)
    discount = gross_volume * BULK_DISCOUNT if discount_on else 0.0
    volume_charge = gross_volume - discount
    adv_rate = (gross_volume / volume if volume else BASE_RATE_1J) * ((1 - BULK_DISCOUNT) if discount_on else 1.0)
    collateral_fee = max(0.0, collateral_isk - COLLATERAL_FREE_ISK) * COLLATERAL_FEE_RATE \
        if contract_type == "courier" else 0.0

    total_fuel = sum(_fuel_isk(l) for l in legs)
    trip_cost = sum(_cost(l) for l in legs)
    cost_floor = trip_cost * (1 + PROFIT_MARGIN)
    touches_trunk = any(s in (HOME_SYSTEM, HUB_SYSTEM) for l in legs for s in (l.frm, l.to)) or \
        any(p.system in (HOME_SYSTEM, HUB_SYSTEM) for p in pickups)
    min_floor = (MIN_CONTRACT_TRUNK_ISK if touches_trunk else MIN_CONTRACT_OFFROUTE_ISK) if apply_minimum else 0.0
    multi_jump = any(p.loaded_ly > MAX_JUMP_LY + 1e-9 for p in pickups)
    applicable_floor = max(min_floor, MULTI_JUMP_FLOOR_ISK if multi_jump else 0.0)

    # The competitor charges per contract, so each pickup is priced at the higher of our rate
    # and its own route fee less the undercut; the pickups add up. Not applied to approved
    # bulk clients, whose price is the discounted rate and the cost floor.
    anchor = 0.0
    core = volume_charge
    if COMPETITOR_ANCHOR_ENABLED and not discount_on:
        fees = [(1 - UNDERCUT) * competitor_route_fee(p.loaded_ly, p.loaded_jumps) for p in pickups]
        anchor = sum(fees)
        core = sum(max(p.m3 * rate_for(p.loaded_ly), f) for p, f in zip(pickups, fees))

    pre_floor = volume_charge + collateral_fee
    final = max(core + collateral_fee, applicable_floor, cost_floor)
    flags: list[str] = []
    if final > pre_floor + 1e-6:
        anchor_total = core + collateral_fee if core > volume_charge + 1e-6 else 0.0
        top = max(((anchor_total, "anchor"), (cost_floor, "cost"), (applicable_floor, "min")), key=lambda t: t[0])[1]
        if top == "anchor":
            flags.append(FLAG_ANCHOR)
        elif top == "cost":
            flags.append(FLAG_MULTI_JF if flown > trips else FLAG_PROFIT)
        elif multi_jump and applicable_floor == MULTI_JUMP_FLOOR_ISK:
            flags.append(FLAG_MULTI_JUMP)
        else:
            flags.append(FLAG_MIN_TRUNK if touches_trunk else FLAG_MIN_OFF)
    floor_topup = max(0.0, final - pre_floor)

    # Collateral is its own advertised fee, so the rate comparison leaves it out.
    effective = (final - collateral_fee) / volume if volume else 0.0
    needed = max(applicable_floor, cost_floor, core)

    loaded_total = sum(l.ly for l in legs if l.loaded)
    ledger = [{"step": i, "route": f"{l.frm} -> {l.to}", "type": "loaded" if l.loaded else "empty",
               "ly": round(l.ly, 3), "hulls": l.hulls,
               "chargeIsk": _money(volume_charge * l.ly / loaded_total) if l.loaded and loaded_total else 0.0,
               "costIsk": _money(_cost(l))} for i, l in enumerate(legs, 1)]

    return {
        "contractType": contract_type, "totalVolumeM3": volume, "requiredTrips": trips,
        "activeHullCount": active_hulls, "hullTripsFlown": flown, "ledger": ledger,
        "volumeChargeIsk": _money(gross_volume), "discountAppliedIsk": _money(discount),
        "collateralFeeIsk": _money(collateral_fee),
        "floors": {"minimumContractIsk": min_floor, "multiJumpFloorApplies": multi_jump,
                   "applicableMinimumFloorIsk": applicable_floor,
                   "tripCostFloorIsk": _money(cost_floor), "competitorAnchorIsk": _money(anchor),
                   "floorTopUpIsk": _money(floor_topup)},
        "flags": flags, "preFloorIsk": _money(pre_floor),
        "finalQuoteIsk": _money(final),
        "effectiveIskPerM3": round(final / volume, 2) if volume else 0.0,
        "totalActualFuelCost": _money(total_fuel), "totalTripCostIsk": _money(trip_cost),
        "estimatedNetProfitIsk": _money(final - trip_cost), "display": _display(final, volume),
        "advertisedRateCheck": {
            "advertisedIskPerM3": round(adv_rate, 2),
            "effectiveIskPerM3ExCollateral": round(effective, 2),
            "floorLiftedAboveRate": floor_topup > 0.005,
            "volumeAtWhichAdvertisedRateHoldsM3": math.ceil(needed / adv_rate) if adv_rate else None,
        },
    }


def quote_plan(data: dict, *, collateral_isk: float = 0.0, contract_type: str = "courier",
               client: str | None = None, is_approved_bulk: bool | None = None,
               fuel_prices: dict[int, float] | None = None) -> dict | None:
    """Price a haul-planner result. Returns the pricingQuote, or None when the engine is off
    or the plan has nothing to price. The plan itself is never modified."""
    if not ENABLE_JF_PRICING_ENGINE:
        return None
    legs, pickups, hull_trips = from_plan(data, fuel_prices)
    if not legs or not pickups or not sum(p.m3 for p in pickups):
        return None
    return price_quote(legs, pickups, collateral_isk=collateral_isk, contract_type=contract_type,
                       client=client, is_approved_bulk=is_approved_bulk, hull_trips=hull_trips)


def with_quote(data: dict, **kw) -> dict:
    """The route output next to its quote: a new dict, the original untouched."""
    q = quote_plan(data, **kw)
    return data if q is None else {**data, "pricingQuote": q}


# ---------------------------------------------------------------- quote any pickup -> destination
def local_quote(volume_m3: float, system: str = HOME_SYSTEM) -> dict:
    """Moving stock between structures inside the home system: a flat rate, no jumps."""
    final = volume_m3 * LOCAL_RATE_ISK_PER_M3
    return {"contractType": "local", "totalVolumeM3": float(volume_m3), "requiredTrips": 0, "ledger": [],
            "volumeChargeIsk": _money(final), "discountAppliedIsk": 0.0, "collateralFeeIsk": 0.0,
            "floors": {}, "flags": [FLAG_LOCAL], "preFloorIsk": _money(final), "finalQuoteIsk": _money(final),
            "effectiveIskPerM3": LOCAL_RATE_ISK_PER_M3, "totalActualFuelCost": 0.0, "totalTripCostIsk": 0.0,
            "estimatedNetProfitIsk": _money(final),
            "advertisedRateCheck": {"advertisedIskPerM3": LOCAL_RATE_ISK_PER_M3,
                                    "effectiveIskPerM3ExCollateral": LOCAL_RATE_ISK_PER_M3,
                                    "floorLiftedAboveRate": False, "volumeAtWhichAdvertisedRateHoldsM3": 0},
            "system": system}


def _find(db, x):
    from app.models import MapSystem
    from app.services import jump as jsvc
    return db.get(MapSystem, x) if isinstance(x, int) else jsvc.find_system(db, str(x))


def _reference_route(db, a, b):
    """Fewest-jump route between two systems for a reference JF (10 LY range, Nomad burn)."""
    from app.services import jump as jsvc
    ref = jsvc.Profile(0, "Quote reference", range_ly=MAX_JUMP_LY, fuel_per_ly=HULL_FUEL_PER_LY[DEFAULT_HULL])
    return jsvc.plan_route(db, a.system_id, b.system_id, ref)


def quote_job(db, pickup, destination, volume_m3: float, *, collateral_isk: float = 0.0,
              contract_type: str = "courier", client: str | None = None,
              is_approved_bulk: bool | None = None, home=None, return_home: bool = True,
              apply_minimum: bool = True) -> dict | None:
    """Quote a job between any two systems (name or id) from the app's own star map.

    The standard trip: `home` (default HOME_SYSTEM) -> pickup (empty), pickup -> destination
    (loaded), destination -> `home` (empty; skipped with return_home=False), each by the
    fewest-jump route a reference JF can fly. One hull per 340k m3, up to MAX_HULLS at once,
    then another wave. How many JFs you actually fly doesn't change the quote. Returns None
    when the engine is off, or {"error": ...} when a system or route can't be found."""
    if not ENABLE_JF_PRICING_ENGINE:
        return None
    trunk = _find(db, HOME_SYSTEM)
    base, a, b = _find(db, home if home is not None else HOME_SYSTEM), _find(db, pickup), _find(db, destination)
    for what, sysm in (("home system", base), ("pickup", a), ("destination", b)):
        if sysm is None:
            return {"error": f"Unknown {what}."}
    if trunk is not None and a.system_id == b.system_id == trunk.system_id:
        return local_quote(volume_m3, trunk.name)
    trips = required_trips(volume_m3)
    waves, left = [], trips
    while left > 0:
        waves.append(min(MAX_HULLS, left))
        left -= waves[-1]
    steps = [(base, a, False), (a, b, True)] + ([(b, base, False)] if return_home else [])
    legs: list[Leg] = []
    loaded_ly, loaded_jumps = 0.0, 0
    for wi, hulls in enumerate(waves):
        for x, y, loaded in steps:
            r = _reference_route(db, x, y)
            if r.error:
                return {"error": f"{x.name} -> {y.name}: {r.error}"}
            for lg in r.legs:
                legs.append(Leg(lg.frm.name, lg.to.name, lg.ly, loaded, hulls, fuel_isotopes=lg.fuel * hulls))
            if loaded and wi == 0:
                loaded_ly, loaded_jumps = sum(lg.ly for lg in r.legs), len(r.legs)
    q = price_quote(legs, [Pickup(a.name, float(volume_m3), loaded_ly, loaded_jumps or None)],
                    collateral_isk=collateral_isk, contract_type=contract_type, client=client,
                    is_approved_bulk=is_approved_bulk, hull_trips=trips, apply_minimum=apply_minimum)
    q["standardTrip"] = {"base": base.name, "pickup": a.name, "destination": b.name, "waves": waves,
                         "loadedLy": round(loaded_ly, 3), "totalLy": round(sum(l.ly for l in legs), 3)}
    return q


def _route_legs(db, a, b, loaded: bool, hulls: int):
    """Legs flown from a to b by `hulls` JFs (none when already there), or an error string."""
    if a.system_id == b.system_id:
        return []
    r = _reference_route(db, a, b)
    if r.error:
        return f"{a.name} -> {b.name}: {r.error}"
    return [Leg(lg.frm.name, lg.to.name, lg.ly, loaded, hulls, fuel_isotopes=lg.fuel * hulls) for lg in r.legs]


def quote_chain(db, jobs: list[tuple], *, contract_type: str = "bulk", collateral_isk: float = 0.0,
                client: str | None = None, is_approved_bulk: bool | None = None,
                bill_return_home: bool = True, fleet_together: bool = False) -> dict | None:
    """Price a run of jobs flown back to back. jobs = [(pickup, destination, m3), ...] in flying order.

    The JFs start at HOME_SYSTEM and, after each delivery, are at that destination, so each job
    is priced from where the fleet already is: out to the pickup (nothing when it's the same
    system), loaded to the destination. After the last job they fly home once. This covers a
    single courier, bulk hauls into one destination, and triangles (AC2 -> R3W, R3W -> C-N, ...).

    Each pickup sends only the JFs it needs: one for up to 340k m3, up to MAX_HULLS for more,
    and beyond that repeat trips. When the next job needs fewer JFs than are out, the spare
    ones fly home from where they are; when it needs more, the extra ones come out from home.
    Whoever is left flies home at the end. (fleet_together=True instead flies the biggest fleet
    any job needs on every leg, a worst case.) Each job is priced like a courier (rate, cost
    floor, competitor anchor); the minimum contract applies once to the run; and with
    bill_return_home the trips home are in the run's cost floor, otherwise they're your own cost."""
    if not ENABLE_JF_PRICING_ENGINE:
        return None
    home = _find(db, HOME_SYSTEM)
    if home is None:
        return {"error": "Unknown home system."}
    if not jobs:
        return {"error": "No hauls."}
    resolved = []
    for pickup, dest, m3 in jobs:
        a, b = _find(db, pickup), _find(db, dest)
        for what, sysm, name in (("pickup", a, pickup), ("destination", b, dest)):
            if sysm is None:
                return {"error": f"Unknown {what} {name}."}
        resolved.append((a, b, float(m3)))
    needs = [min(MAX_HULLS, required_trips(m3)) for _, _, m3 in resolved]
    fleet = max(needs)
    pos, prev = home, None                     # where the fleet is, and how many JFs are out
    quotes = []
    ret_ly = ret_cost = fuel_back = 0.0
    for (a, b, m3), need in zip(resolved, needs):
        if a.system_id == b.system_id == home.system_id:
            quotes.append(local_quote(m3, home.name))
            continue
        h = fleet if fleet_together else need
        if prev is None:
            prev = h                           # the fleet leaves home together
        if h < prev:                           # spare JFs go home from where they are
            spare = _route_legs(db, pos, home, False, prev - h)
            if isinstance(spare, str):
                return {"error": spare}
            ret_ly += sum(l.ly for l in spare)
            ret_cost += sum(_cost(l) for l in spare)
            fuel_back += sum(_fuel_isk(l) for l in spare)
        trips, waves, left = required_trips(m3), [], required_trips(m3)
        while left > 0:
            waves.append(h if fleet_together else min(h, left))
            left -= min(h, left)
        legs: list[Leg] = []
        loaded_ly, loaded_jumps = 0.0, 0
        for wi, hulls in enumerate(waves):
            if wi == 0:
                with_fleet = min(prev, hulls)
                legs_out = _route_legs(db, pos, a, False, with_fleet) if with_fleet else []
                joiners = _route_legs(db, home, a, False, hulls - with_fleet) if hulls > with_fleet else []
                got_list = [legs_out, joiners]
            else:
                got_list = [_route_legs(db, b, a, False, hulls)]
            got_list.append(_route_legs(db, a, b, True, hulls))
            for gi, got in enumerate(got_list):
                if isinstance(got, str):
                    return {"error": got}
                legs += got
            if wi == 0:
                loaded_ly, loaded_jumps = sum(l.ly for l in got_list[-1]), len(got_list[-1])
        q = price_quote(legs, [Pickup(a.name, m3, loaded_ly, loaded_jumps or None)], contract_type=contract_type,
                        client=client, is_approved_bulk=is_approved_bulk, hull_trips=sum(waves), apply_minimum=False)
        q["standardTrip"] = {"base": pos.name, "pickup": a.name, "destination": b.name, "waves": waves,
                             "loadedLy": round(loaded_ly, 3), "totalLy": round(sum(l.ly for l in legs), 3)}
        quotes.append(q)
        pos, prev = b, h
    volume = sum(q["totalVolumeM3"] for q in quotes)
    subtotal = sum(q["finalQuoteIsk"] for q in quotes)
    legs_cost = sum(q["totalTripCostIsk"] for q in quotes)
    fuel = sum(q["totalActualFuelCost"] for q in quotes) + fuel_back
    if pos.system_id != home.system_id and prev:
        back = _route_legs(db, pos, home, False, prev)
        if isinstance(back, str):
            return {"error": back}
        ret_ly += sum(l.ly for l in back)
        ret_cost += sum(_cost(l) for l in back)
        fuel += sum(_fuel_isk(l) for l in back)
    real = [q for q in quotes if q["contractType"] != "local"]
    fee = max(0.0, collateral_isk - COLLATERAL_FREE_ISK) * COLLATERAL_FEE_RATE if contract_type == "courier" else 0.0
    cost_basis = legs_cost + (ret_cost if bill_return_home else 0.0)
    floor = max(MIN_CONTRACT_TRUNK_ISK, cost_basis * (1 + PROFIT_MARGIN)) if real else 0.0
    final = max(subtotal + fee, floor)
    lift = max(0.0, final - subtotal - fee)
    total_cost = legs_cost + ret_cost
    return {
        "contractType": contract_type, "totalVolumeM3": volume, "fleetHulls": fleet if fleet_together else None,
        "hauls": [{"pickup": q["standardTrip"]["pickup"] if "standardTrip" in q else q["system"],
                   "destination": q["standardTrip"]["destination"] if "standardTrip" in q else q["system"],
                   "base": q["standardTrip"]["base"] if "standardTrip" in q else q["system"],
                   "m3": q["totalVolumeM3"], "priceIsk": q["finalQuoteIsk"],
                   "allocatedIsk": _money(q["finalQuoteIsk"] + (lift * q["totalVolumeM3"] / volume if volume else 0)),
                   "tripCostIsk": q["totalTripCostIsk"], "flags": q["flags"]} for q in quotes],
        "returnHome": {"ly": round(ret_ly, 3), "costIsk": _money(ret_cost), "billed": bool(bill_return_home)},
        "haulsSubtotalIsk": _money(subtotal), "collateralFeeIsk": _money(fee),
        "returnHomeSurchargeIsk": _money(lift), "finalQuoteIsk": _money(final),
        "effectiveIskPerM3": round(final / volume, 2) if volume else 0.0,
        "totalActualFuelCost": _money(fuel), "totalTripCostIsk": _money(total_cost),
        "estimatedNetProfitIsk": _money(final - total_cost),
        "marginOverCost": round((final - total_cost) / total_cost, 4) if total_cost else None,
        "flags": [FLAG_RETURN_HOME] if lift > 0.005 and bill_return_home and ret_cost else [],
        "display": _display(final, volume),
    }


def fuel_prices_for(db, data: dict) -> dict[int, float]:
    """Jita buy for every isotope the plan burns, from the existing fuel calculator's prices."""
    types = {t for tr in (data or {}).get("trips", []) for st in tr.get("steps", [])
             if st.get("kind") == "jump" for t in (st.get("fuel_types") or {}).values() if t}
    if not types:
        return {}
    from app.services import prices
    return prices.jita_buy(db, types)


def reference_pilots(n: int = MAX_HULLS) -> list:
    """Stand-in JFs (Nomad, 10 LY, three ORE expanders) for quoting when none are set up."""
    from app.services.jump import BONUS_DEFAULTS, Profile
    out = []
    for i in range(n):
        p = Profile(-(i + 1), f"Reference JF {i + 1}", ship_name=DEFAULT_HULL, hull_cargo=354_203.7 / 1.29 ** 3,
                    hull_fuel=HULL_FUEL_PER_LY[DEFAULT_HULL], range_ly=MAX_JUMP_LY,
                    fuel_per_ly=HULL_FUEL_PER_LY[DEFAULT_HULL], ore=3, bonus=dict(BONUS_DEFAULTS))
        p.fuel_type = 16274
        out.append(p)
    return out


def quote_jobs(db, jobs: list[tuple], *, pilots: list | None = None, contract_type: str = "courier",
               collateral_isk: float = 0.0, client: str | None = None, is_approved_bulk: bool | None = None,
               home=None, return_home: bool = True, jfs_at: dict | None = None,
               apply_minimum: bool = True) -> dict | None:
    """Quote and plan one or several jobs `(pickup, destination, m3)` with the haul planner itself.

    The plan returned is the plan that gets flown: same hulls, same jumps, same home leg, and
    the price is read off that very plan, so the two cannot disagree. Jobs between home and
    home are the flat local rate and never planned. Returns None when the engine is off,
    or {"error": ...}."""
    if not ENABLE_JF_PRICING_ENGINE:
        return None
    from dataclasses import replace
    from app.services import haul_plan as hp
    base = _find(db, home if home is not None else HOME_SYSTEM)
    if base is None:
        return {"error": "Unknown home system."}
    stops, local_isk, local_m3 = [], 0.0, 0.0
    for i, (a_, b_, m3) in enumerate(jobs):
        a, b = _find(db, a_), _find(db, b_)
        for what, sysm in (("pickup", a), ("destination", b)):
            if sysm is None:
                return {"error": f"Unknown {what}: {a_ if sysm is a else b_}."}
        if a.system_id == b.system_id == base.system_id:
            local_isk += local_quote(float(m3), base.name)["finalQuoteIsk"]
            local_m3 += float(m3)
            continue
        st = hp.Stop(-(i + 1), a.system_id, a.name, "One-off run", a.security, None, None, m3=float(m3),
                     custom=True)
        st.drop = b.system_id
        stops.append(st)
    out: dict = {"localIsk": local_isk, "localM3": local_m3}
    if not stops:
        out["quote"] = local_quote(local_m3, base.name) if local_m3 else None
        out["plan"] = None
        return out
    crew = pilots or reference_pilots()
    opts = hp.Options(stops=stops, dest_id=stops[0].drop, end_id=base.system_id if return_home else None,
                      start={p.character_id: base.system_id for p in crew}, pilots=crew,
                      jfs_at=jfs_at or {})
    data = hp.plan_multi(db, opts)
    if data.get("unreachable") or not data.get("trips"):
        why = ", ".join(data.get("unreachable") or []) or "no route"
        return {"error": f"Can't plan that: {why}."}
    q = quote_plan(data, collateral_isk=collateral_isk, contract_type=contract_type, client=client,
                   is_approved_bulk=is_approved_bulk, fuel_prices=fuel_prices_for(db, data))
    if q is None:
        return {"error": "Nothing to price."}
    if apply_minimum is False:
        q = {**q}
    if local_isk:
        q = {**q, "finalQuoteIsk": _money(q["finalQuoteIsk"] + local_isk),
             "localTransfersIsk": _money(local_isk)}
    out.update(quote=q, plan=data, timeline=hp.timeline(data))
    return out


def quote_bulk_job(db, hauls: list[tuple], destination, **kw) -> dict | None:
    """Several hauls (pickup, m3), in flying order, all delivered to one destination."""
    return quote_chain(db, [(p, destination, m3) for p, m3 in hauls], **kw)


def advertised_rate_card() -> dict:
    """What to publish. `rateAppliesFromM3` is where the fixed minimum stops mattering; a
    long or multi-stop trip needs more, which `advertisedRateCheck` gives for each quote."""
    def be(floor: float, rate: float) -> int:
        return math.ceil(floor / rate)
    return {
        "oneJump": {"rateIskPerM3": BASE_RATE_1J, "maxLy": MAX_JUMP_LY, "minimumIsk": MIN_CONTRACT_TRUNK_ISK,
                    "rateAppliesFromM3": be(MIN_CONTRACT_TRUNK_ISK, BASE_RATE_1J)},
        "multiJump": {"rateIskPerM3": BASE_RATE_2J, "minimumIsk": MULTI_JUMP_FLOOR_ISK,
                      "rateAppliesFromM3": be(MULTI_JUMP_FLOOR_ISK, BASE_RATE_2J)},
        "localTransfer": {"system": HOME_SYSTEM, "rateIskPerM3": LOCAL_RATE_ISK_PER_M3},
        "offRouteMinimumIsk": MIN_CONTRACT_OFFROUTE_ISK,
        "collateral": {"freeUpToIsk": COLLATERAL_FREE_ISK, "feeAbove": COLLATERAL_FEE_RATE, "courierOnly": True},
        "approvedBulkDiscount": BULK_DISCOUNT, "profitMargin": PROFIT_MARGIN,
    }
