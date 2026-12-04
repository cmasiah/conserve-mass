"""JF commercial pricing engine: a read-only sidecar for the haul planner.

Nothing here changes the planner, the fuel calculator or any route output. It reads a plan
(`haul_plan.plan` / `plan_tour` / `plan_multi` output, or plain legs) and returns a
`pricingQuote` next to it. Turn it off with ENABLE_JF_PRICING_ENGINE = False.

How a quote is built (planned_loop):
- Loaded legs earn the volume rate: 160 ISK/m3 when a pickup's loaded journey is within one
  jump (<= MAX_JUMP_LY), 260 beyond that. The 2M ISK/LY deadhead rate is never added to a
  loaded leg.
- Empty legs are charged DEADHEAD_RATE_PER_LY per LY (or absorbed, see DEADHEAD_BILLING).
- Client-billed hulls are capped at what the volume needs (ceil(m3 / HULL_CAPACITY_M3)), so
  multiboxing more hulls doesn't raise the bill, but fuel is counted on every hull flown and
  the quote never drops under FUEL_PROFIT_MULTIPLIER x that fuel.

`advertisedRateCheck` in the quote answers "did we charge more per m3 than the rate we
advertise?" and says why. `advertised_rate_card()` gives the numbers to publish.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

# ---------------------------------------------------------------- configuration
ENABLE_JF_PRICING_ENGINE = True
HOME_SYSTEM = "AC2E-3"
HUB_SYSTEM = "C-N4OD"
ISOTOPE_PRICE_ISK = 600.0                 # used only when no price comes from the fuel calculator
MAX_JUMP_LY = 10.0                        # one JF jump; beyond this is multi-jump / outer pocket
HULL_CAPACITY_M3 = 340_000                # usable per hull per trip
BASE_RATE_1J = 160.0                      # ISK/m3, journey <= MAX_JUMP_LY
BASE_RATE_2J = 260.0                      # ISK/m3, journey > MAX_JUMP_LY
DEADHEAD_RATE_PER_LY = 2_000_000.0        # ISK/LY for every empty jump (isotopes + cyno buffer)
COLLATERAL_FREE_ISK = 5_000_000_000
COLLATERAL_FEE_RATE = 0.005               # on the part above COLLATERAL_FREE_ISK (courier only)
MULTI_JUMP_FLOOR_ISK = 70_000_000
MIN_CONTRACT_TRUNK_ISK = 15_000_000       # run touches HOME_SYSTEM / HUB_SYSTEM
MIN_CONTRACT_OFFROUTE_ISK = 25_000_000
BULK_DISCOUNT = 0.10                      # approved bulk clients, on the volume charge only
APPROVED_BULK_ENTITIES: set[str] = set()  # names allowed to claim the bulk discount
FUEL_PROFIT_MULTIPLIER = 1.25
PRICING_MODE = "planned_loop"             # "planned_loop" | "per_pickup_roundtrip"
# "passthrough": empty legs are billed at DEADHEAD_RATE_PER_LY on top of the volume charge.
# "absorbed":    empty legs are shown in the ledger but not billed; only the floors lift the
#                price, so the advertised per-m3 rate holds above each floor's volume.
DEADHEAD_BILLING = "passthrough"
# Isotopes/LY at the 0.30 fuel multiplier, used only when a leg has no fuel figures.
HULL_FUEL_PER_LY = {"Nomad": 2460.0, "Anshar": 2820.0}
DEFAULT_HULL = "Nomad"

FLAG_MULTI_JF = "MULTI_JF_FUEL_FLOOR_TRIGGERED"
FLAG_PROFIT = "PROFIT_FLOOR_TRIGGERED"
FLAG_MULTI_JUMP = "MULTI_JUMP_FLOOR_TRIGGERED"
FLAG_MIN_TRUNK = "MIN_CONTRACT_TRUNK_TRIGGERED"
FLAG_MIN_OFF = "MIN_CONTRACT_OFFROUTE_TRIGGERED"
FLAG_DEADHEAD_OVER = "DEADHEAD_RAISES_RATE_ABOVE_ADVERTISED"
FLAG_FLOOR_OVER = "FLOOR_RAISES_RATE_ABOVE_ADVERTISED"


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


@dataclass
class Pickup:
    system: str
    m3: float
    loaded_ly: float                       # loaded LY this cargo rides before it's delivered
    roundtrip_empty_ly: float | None = None  # per_pickup_roundtrip only; default 2 x loaded_ly


def rate_for(loaded_ly: float) -> float:
    return BASE_RATE_1J if loaded_ly <= MAX_JUMP_LY + 1e-9 else BASE_RATE_2J


def required_trips(volume_m3: float) -> int:
    return max(1, math.ceil(volume_m3 / HULL_CAPACITY_M3))


# ---------------------------------------------------------------- read-only adapter
def from_plan(data: dict, fuel_prices: dict[int, float] | None = None
              ) -> tuple[list[Leg], list[Pickup], int]:
    """Normalize a haul-planner result into (legs, pickups, hull_trips) without touching it.

    Reads trips[].steps[]: `jump` (ly, loaded, fuel{pilot: isotopes}, fuel_types{pilot: type}),
    `load` (at, m3) and `unload`. A pickup's loaded journey is the loaded LY from its load step
    to the next unload in the same trip (a tour that drops only part of the hold at a stop is
    approximated this way). `fuel_prices` is {isotope type id: ISK}, e.g. from the existing
    fuel calculator's price lookup; without it ISOTOPE_PRICE_ISK applies.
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
                if fuel and fuel_prices:
                    isk = sum(v * fuel_prices[types[c]] for c, v in fuel.items()
                              if types.get(c) in fuel_prices) or None
                    if isk is not None and any(types.get(c) not in fuel_prices for c in fuel):
                        isk = None                    # partial prices: fall back to the default
                loaded = bool(st.get("loaded"))
                legs.append(Leg(st.get("frm") or "?", st.get("to") or "?", float(st.get("ly") or 0),
                                loaded, max(1, len(fuel)), iso, isk))
                if loaded:
                    for p in open_pickups:
                        p.loaded_ly += float(st.get("ly") or 0)
    return legs, pickups, hull_trips


# ---------------------------------------------------------------- the engine
def _fuel_isk(leg: Leg) -> float:
    if leg.fuel_isk is not None:
        return leg.fuel_isk
    iso = leg.fuel_isotopes
    if iso is None:
        iso = leg.ly * HULL_FUEL_PER_LY.get(leg.hull, HULL_FUEL_PER_LY[DEFAULT_HULL]) * leg.hulls
    return iso * ISOTOPE_PRICE_ISK


def _money(x: float) -> float:
    return round(x, 2)


def price_quote(legs: list[Leg], pickups: list[Pickup] | None = None, *,
                volume_m3: float | None = None, collateral_isk: float = 0.0,
                contract_type: str = "courier", client: str | None = None,
                is_approved_bulk: bool | None = None, hull_trips: int | None = None,
                pricing_mode: str | None = None, deadhead_billing: str | None = None) -> dict:
    """Price one job. `legs` are the legs actually flown (all hulls); see `from_plan`."""
    mode = pricing_mode or PRICING_MODE
    billing = deadhead_billing or DEADHEAD_BILLING
    if contract_type not in ("courier", "bulk"):
        raise ValueError("contract_type must be 'courier' or 'bulk'")
    loaded_ly = sum(l.ly for l in legs if l.loaded)
    if not pickups:
        pickups = [Pickup(HUB_SYSTEM, float(volume_m3 or 0), loaded_ly)]
    volume = float(sum(p.m3 for p in pickups))
    if volume_m3 is not None and abs(volume_m3 - volume) > 1:
        raise ValueError("volume_m3 doesn't match the pickups' volumes")
    trips = required_trips(volume)
    active_hulls = max((l.hulls for l in legs), default=1)
    flown = hull_trips if hull_trips else active_hulls
    scale = min(1.0, trips / flown) if flown else 1.0          # fleet-scaling protection

    approved = bool(is_approved_bulk) if is_approved_bulk is not None else \
        (client is not None and client in APPROVED_BULK_ENTITIES)
    discount_on = contract_type == "bulk" and approved

    # --- volume charge, per pickup tier
    gross_volume = sum(p.m3 * rate_for(p.loaded_ly) for p in pickups)
    discount = gross_volume * BULK_DISCOUNT if discount_on else 0.0
    volume_charge = gross_volume - discount
    adv_rate = gross_volume / volume if volume else BASE_RATE_1J
    adv_rate *= (1 - BULK_DISCOUNT) if discount_on else 1.0

    # --- deadhead
    empty_ly_flown = sum(l.ly * l.hulls for l in legs if not l.loaded)
    if mode == "per_pickup_roundtrip":
        rt_ly = sum((p.roundtrip_empty_ly if p.roundtrip_empty_ly is not None else 2 * p.loaded_ly)
                    * required_trips(p.m3) for p in pickups)
        deadhead_calc = rt_ly * DEADHEAD_RATE_PER_LY
    else:
        deadhead_calc = empty_ly_flown * scale * DEADHEAD_RATE_PER_LY
    deadhead_billed = deadhead_calc if billing == "passthrough" else 0.0

    # --- collateral
    collateral_fee = 0.0
    if contract_type == "courier":
        collateral_fee = max(0.0, collateral_isk - COLLATERAL_FREE_ISK) * COLLATERAL_FEE_RATE

    # --- fuel actually burned (every hull) and what a billed-hulls-only run would burn
    total_fuel = sum(_fuel_isk(l) for l in legs)
    standard_fuel = total_fuel * scale

    # --- floors
    touches_trunk = any(s in (HOME_SYSTEM, HUB_SYSTEM) for l in legs for s in (l.frm, l.to)) or \
        any(p.system in (HOME_SYSTEM, HUB_SYSTEM) for p in pickups)
    min_floor = MIN_CONTRACT_TRUNK_ISK if touches_trunk else MIN_CONTRACT_OFFROUTE_ISK
    multi_jump = any(p.loaded_ly > MAX_JUMP_LY + 1e-9 for p in pickups)
    applicable_floor = max(min_floor, MULTI_JUMP_FLOOR_ISK if multi_jump else 0.0)
    fuel_floor = total_fuel * FUEL_PROFIT_MULTIPLIER

    pre_floor = volume_charge + deadhead_billed + collateral_fee
    final = max(pre_floor, applicable_floor, fuel_floor)
    flags: list[str] = []
    if final > pre_floor + 1e-6:
        if fuel_floor >= applicable_floor:
            # More hulls flown than the volume needs, and that extra burn is what lifted it.
            flags.append(FLAG_MULTI_JF if flown > trips and total_fuel > standard_fuel + 1 else FLAG_PROFIT)
        elif multi_jump and applicable_floor == MULTI_JUMP_FLOOR_ISK:
            flags.append(FLAG_MULTI_JUMP)
        else:
            flags.append(FLAG_MIN_TRUNK if touches_trunk else FLAG_MIN_OFF)
    floor_topup = max(0.0, final - pre_floor)

    # --- advertised-rate check (collateral is its own advertised fee, so it's left out)
    effective_ex_coll = (final - collateral_fee) / volume if volume else 0.0
    over = effective_ex_coll - adv_rate
    within = over <= 0.005
    if not within:
        if deadhead_billed > 0:
            flags.append(FLAG_DEADHEAD_OVER)
        if floor_topup > 0:
            flags.append(FLAG_FLOOR_OVER)
    needed = max(applicable_floor, fuel_floor)
    break_even = math.ceil(needed / adv_rate) if adv_rate else None

    # --- ledger
    ledger = []
    loaded_total = sum(l.ly for l in legs if l.loaded) or 0.0
    for i, l in enumerate(legs, 1):
        if l.loaded:
            charge = volume_charge * (l.ly / loaded_total) if loaded_total else 0.0
        else:
            charge = deadhead_calc * (l.ly * l.hulls / empty_ly_flown) if (
                mode == "planned_loop" and empty_ly_flown and billing == "passthrough") else 0.0
        ledger.append({"step": i, "route": f"{l.frm} -> {l.to}", "type": "loaded" if l.loaded else "empty",
                       "ly": round(l.ly, 3), "hulls": l.hulls,
                       "chargeIsk": _money(charge), "fuelIsk": _money(_fuel_isk(l))})
    if mode == "per_pickup_roundtrip" and billing == "passthrough":
        ledger.append({"step": len(ledger) + 1, "route": "standalone round-trip deadhead", "type": "empty",
                       "ly": round(sum((p.roundtrip_empty_ly if p.roundtrip_empty_ly is not None
                                        else 2 * p.loaded_ly) * required_trips(p.m3) for p in pickups), 3),
                       "hulls": trips, "chargeIsk": _money(deadhead_billed), "fuelIsk": 0.0})

    return {
        "mode": mode, "deadheadBilling": billing, "contractType": contract_type,
        "totalVolumeM3": volume, "requiredTrips": trips, "activeHullCount": active_hulls,
        "hullTripsFlown": flown, "ledger": ledger,
        "volumeChargeIsk": _money(gross_volume), "discountAppliedIsk": _money(discount),
        "deadheadChargeIsk": _money(deadhead_billed), "deadheadAbsorbedIsk": _money(deadhead_calc - deadhead_billed),
        "collateralFeeIsk": _money(collateral_fee),
        "floors": {"applicableMinimumFloorIsk": applicable_floor, "multiJumpFloorApplies": multi_jump,
                   "fuelFloorIsk": _money(fuel_floor), "floorTopUpIsk": _money(floor_topup)},
        "flags": flags, "preFloorIsk": _money(pre_floor),
        "finalQuoteIsk": _money(final),
        "effectiveIskPerM3": round(final / volume, 2) if volume else 0.0,
        "totalActualFuelCost": _money(total_fuel),
        "estimatedNetProfitIsk": _money(final - total_fuel),
        "advertisedRateCheck": {
            "advertisedIskPerM3": round(adv_rate, 2),
            "effectiveIskPerM3ExCollateral": round(effective_ex_coll, 2),
            "overAdvertisedIskPerM3": round(max(0.0, over), 2),
            "withinAdvertised": within,
            "deadheadIskPerM3": round(deadhead_billed / volume, 2) if volume else 0.0,
            "floorTopUpIskPerM3": round(floor_topup / volume, 2) if volume else 0.0,
            "volumeAtWhichAdvertisedRateHoldsM3": break_even,
        },
    }


def quote_plan(data: dict, *, collateral_isk: float = 0.0, contract_type: str = "courier",
               client: str | None = None, is_approved_bulk: bool | None = None,
               fuel_prices: dict[int, float] | None = None, **kw) -> dict | None:
    """Price a haul-planner result. Returns the pricingQuote, or None when the engine is off
    or the plan has nothing to price. The plan itself is never modified."""
    if not ENABLE_JF_PRICING_ENGINE:
        return None
    legs, pickups, hull_trips = from_plan(data, fuel_prices)
    if not legs or not pickups or not sum(p.m3 for p in pickups):
        return None
    return price_quote(legs, pickups, collateral_isk=collateral_isk, contract_type=contract_type,
                       client=client, is_approved_bulk=is_approved_bulk, hull_trips=hull_trips, **kw)


def with_quote(data: dict, **kw) -> dict:
    """The route output next to its quote: a new dict, the original untouched."""
    q = quote_plan(data, **kw)
    return data if q is None else {**data, "pricingQuote": q}


def advertised_rate_card() -> dict:
    """The numbers to publish: the two per-m3 rates, the minimums, and the volume above which
    each rate really is what a customer pays (the minimums stop mattering there)."""
    def be(floor: float, rate: float) -> int:
        return math.ceil(floor / rate)
    return {
        "oneJump": {"rateIskPerM3": BASE_RATE_1J, "maxLy": MAX_JUMP_LY,
                    "minimumIsk": MIN_CONTRACT_TRUNK_ISK,
                    "rateAppliesFromM3": be(MIN_CONTRACT_TRUNK_ISK, BASE_RATE_1J)},
        "multiJump": {"rateIskPerM3": BASE_RATE_2J, "minimumIsk": MULTI_JUMP_FLOOR_ISK,
                      "rateAppliesFromM3": be(MULTI_JUMP_FLOOR_ISK, BASE_RATE_2J)},
        "offRouteMinimumIsk": MIN_CONTRACT_OFFROUTE_ISK,
        "collateral": {"freeUpToIsk": COLLATERAL_FREE_ISK, "feeAbove": COLLATERAL_FEE_RATE, "courierOnly": True},
        "approvedBulkDiscount": BULK_DISCOUNT,
        "deadheadBilling": DEADHEAD_BILLING,
    }
