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
    dest: str | None = None                # where it is unloaded, when known (for a saved competitor quote)


def rate_for(loaded_ly: float) -> float:
    return BASE_RATE_1J if loaded_ly <= MAX_JUMP_LY + 1e-9 else BASE_RATE_2J


def required_trips(volume_m3: float) -> int:
    return max(1, math.ceil(volume_m3 / HULL_CAPACITY_M3 - 1e-9))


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
                for p in open_pickups:
                    p.dest = p.dest or st.get("at")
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


# Competitor quotes seen for a specific pickup/destination. Their fee isn't a function of distance
# alone (two 4.3 LY routes quoted 49.9M and 52.0M), so a route we have a quote for uses it as is;
# every other route uses the distance model below. Same price either direction is assumed.
COMPETITOR_ROUTES: list[tuple[str, str, float]] = [
    ("AC2E-3", "C-N4OD", 43_888_800), ("B32-14", "C-N4OD", 30_000_000), ("3WE-KY", "C-N4OD", 37_124_000),
    ("K8L-X7", "C-N4OD", 35_017_600), ("Y-2ANO", "C-N4OD", 91_916_800),
    ("RE-C26", "6F-H3W", 49_865_600), ("YZS5-4", "YVBE-E", 51_982_400),
    ("9-VO0Q", "NDH-NV", 50_947_200),
    # 2026-12-06, all at 250k m3. The two to C-N4OD sit on the same line as the older ones
    # (about 26M + 3.2M per LY, + about 25M once it takes a second jump); the two that don't
    # touch C-N4OD came in about 21M above it.
    ("LJ-TZW", "C-N4OD", 57_733_600), ("ZUE-NS", "C-N4OD", 84_294_400),
    ("KVN-36", "6F-H3W", 79_868_800), ("TEG-SD", "YVBE-E", 78_396_000),
]
# Volume (m3) behind a built-in quote, where known. Shown on the Quote page so a volume effect
# can be spotted; the price model doesn't use it yet (one route, AC2E-3, read the same from 5k to
# 230k m3, but that is a single route).
COMPETITOR_VOLUMES: dict = {frozenset(("b32-14", "c-n4od")): 55_000, frozenset(("y-2ano", "c-n4od")): 100_000,
                            frozenset(("9-vo0q", "ndh-nv")): 300_000,
                            frozenset(("lj-tzw", "c-n4od")): 250_000, frozenset(("zue-ns", "c-n4od")): 250_000,
                            frozenset(("kvn-36", "6f-h3w")): 250_000, frozenset(("teg-sd", "yvbe-e")): 250_000}
ROUTES_KEY = "jfq:competitor_routes"


def _rk(a: str, b: str) -> frozenset:
    return frozenset((a.strip().lower(), b.strip().lower()))


def route_fee_map(db=None) -> dict:
    """{route: their price}: the built-in quotes plus the ones saved from the Quote page."""
    out = {_rk(a, b): float(f) for a, b, f in COMPETITOR_ROUTES}
    if db is not None:
        from app.services.jump import _get_json
        for r in _get_json(db, ROUTES_KEY, []) or []:    # [from, to, fee] or [from, to, fee, m3]
            out[_rk(r[0], r[1])] = float(r[2])
    return out


def route_volume_map(db=None) -> dict:
    """{route: m3 of the quote}: the built-in volumes plus the ones saved with a quote."""
    out = dict(COMPETITOR_VOLUMES)
    if db is not None:
        from app.services.jump import _get_json
        for r in _get_json(db, ROUTES_KEY, []) or []:
            if len(r) > 3 and r[3]:
                out[_rk(r[0], r[1])] = float(r[3])
    return out


def save_competitor_route(db, a: str, b: str, fee: float, volume: float = 0.0) -> None:
    from app.services.jump import _get_json, _set_json
    rows = [r for r in (_get_json(db, ROUTES_KEY, []) or []) if _rk(r[0], r[1]) != _rk(a, b)]
    rows.append([a.strip(), b.strip(), float(fee)] + ([float(volume)] if volume else []))
    _set_json(db, ROUTES_KEY, rows)


def _saved_fee(route_fees: dict | None, p) -> float:
    return float((route_fees or {}).get(_rk(p.system, p.dest), 0.0)) if getattr(p, "dest", None) else 0.0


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
                apply_minimum: bool = True, route_fees: dict | None = None) -> dict:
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
        fees = [(1 - UNDERCUT) * (_saved_fee(route_fees, p) or competitor_route_fee(p.loaded_ly, p.loaded_jumps))
                for p in pickups]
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
               fuel_prices: dict[int, float] | None = None, route_fees: dict | None = None) -> dict | None:
    """Price a haul-planner result. Returns the pricingQuote, or None when the engine is off
    or the plan has nothing to price. The plan itself is never modified."""
    if not ENABLE_JF_PRICING_ENGINE:
        return None
    legs, pickups, hull_trips = from_plan(data, fuel_prices)
    if not legs or not pickups or not sum(p.m3 for p in pickups):
        return None
    return price_quote(legs, pickups, collateral_isk=collateral_isk, contract_type=contract_type,
                       client=client, is_approved_bulk=is_approved_bulk, hull_trips=hull_trips,
                       route_fees=route_fees)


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
                   is_approved_bulk=is_approved_bulk, fuel_prices=fuel_prices_for(db, data),
                   route_fees=route_fee_map(db))
    if q is None:
        return {"error": "Nothing to price."}
    if apply_minimum is False:
        q = {**q}
    if local_isk:
        q = {**q, "finalQuoteIsk": _money(q["finalQuoteIsk"] + local_isk),
             "localTransfersIsk": _money(local_isk)}
    out.update(quote=q, plan=data, timeline=hp.timeline(data), fatigue=hp.fatigue_report(data))
    return out


def quote_bulk_job(db, hauls: list[tuple], destination, **kw) -> dict | None:
    """Several hauls (pickup, m3), in flying order, all delivered to one destination."""
    return quote_jobs(db, [(p, destination, m3) for p, m3 in hauls], **kw)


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
