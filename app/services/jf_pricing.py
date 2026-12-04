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

    # The competitor's route fee (longest loaded journey) less the undercut. Not applied to
    # approved bulk clients, whose price is the discounted rate and the cost floor.
    anchor = 0.0
    if COMPETITOR_ANCHOR_ENABLED and not discount_on:
        anchor = (1 - UNDERCUT) * max(competitor_route_fee(p.loaded_ly, p.loaded_jumps) for p in pickups)

    pre_floor = volume_charge + collateral_fee
    final = max(pre_floor, applicable_floor, cost_floor, anchor)
    flags: list[str] = []
    if final > pre_floor + 1e-6:
        top = max(((anchor, "anchor"), (cost_floor, "cost"), (applicable_floor, "min")), key=lambda t: t[0])[1]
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
    needed = max(applicable_floor, cost_floor, anchor)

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
        "estimatedNetProfitIsk": _money(final - trip_cost),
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


def quote_bulk_job(db, hauls: list[tuple], destination, *, contract_type: str = "bulk",
                   collateral_isk: float = 0.0, client: str | None = None,
                   is_approved_bulk: bool | None = None, bill_return_home: bool = True) -> dict | None:
    """Several hauls (pickup, m3), in flying order, all delivered to one destination.

    Haul 1 starts at HOME_SYSTEM; the JFs then sit at the destination, so every later haul is
    priced with the destination as its base (out to the pickup, loaded back). After the last
    haul the JFs fly home once (nothing to add when the destination is home). With
    bill_return_home that flight is in the job's cost floor; without it, it's your own cost
    and only shows up in the profit. A minimum contract applies to the job, not to each haul."""
    if not ENABLE_JF_PRICING_ENGINE:
        return None
    dest, home = _find(db, destination), _find(db, HOME_SYSTEM)
    if dest is None or home is None:
        return {"error": "Unknown destination." if dest is None else "Unknown home system."}
    if not hauls:
        return {"error": "No hauls."}
    quotes = []
    for i, (pickup, m3) in enumerate(hauls):
        q = quote_job(db, pickup, dest.system_id, m3, contract_type=contract_type, client=client,
                      is_approved_bulk=is_approved_bulk, home=(home if i == 0 else dest).system_id,
                      return_home=False, apply_minimum=False)
        if q is None or "error" in q:
            return q
        quotes.append(q)
    volume = sum(q["totalVolumeM3"] for q in quotes)
    subtotal = sum(q["finalQuoteIsk"] for q in quotes)
    legs_cost = sum(q["totalTripCostIsk"] for q in quotes)
    fuel = sum(q["totalActualFuelCost"] for q in quotes)
    ret_ly = ret_cost = 0.0
    if dest.system_id != home.system_id:
        hulls = (quotes[-1].get("standardTrip") and quotes[-1]["standardTrip"]["waves"][-1]) or 1
        r = _reference_route(db, dest, home)
        if r.error:
            return {"error": f"{dest.name} -> {home.name}: {r.error}"}
        back = [Leg(lg.frm.name, lg.to.name, lg.ly, False, hulls, fuel_isotopes=lg.fuel * hulls) for lg in r.legs]
        ret_ly, ret_cost = sum(l.ly for l in back), sum(_cost(l) for l in back)
        fuel += sum(_fuel_isk(l) for l in back)
    real = [q for q in quotes if q["contractType"] != "local"]
    fee = max(0.0, collateral_isk - COLLATERAL_FREE_ISK) * COLLATERAL_FEE_RATE if contract_type == "courier" else 0.0
    cost_basis = legs_cost + (ret_cost if bill_return_home else 0.0)
    floor = max(MIN_CONTRACT_TRUNK_ISK, cost_basis * (1 + PROFIT_MARGIN)) if real else 0.0
    final = max(subtotal + fee, floor)
    lift = max(0.0, final - subtotal - fee)
    flags = [FLAG_RETURN_HOME] if lift > 0.005 and bill_return_home and ret_cost else []
    total_cost = legs_cost + ret_cost
    return {
        "contractType": contract_type, "destination": dest.name, "totalVolumeM3": volume,
        "hauls": [{"pickup": q["standardTrip"]["pickup"] if "standardTrip" in q else q.get("system"),
                   "base": q["standardTrip"]["base"] if "standardTrip" in q else q.get("system"),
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
        "flags": flags,
    }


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
