"""Manufacturing › what moving stock and parts between hubs costs in jump fuel.

A load a blockade runner carries costs nothing to move. Anything bigger takes a jump
freighter round trip, flown the way the Jump Planner flies it: economizers on a leg that is
empty or fits the bare hull, ORE expanders (and the fuel that costs) on a leg that does not.
The usual trip, out light and back full, is economizers out and expanders back.

The pilot, ship, skills, jump range and isotope price are the Jump Planner's own. With
nobody known to fly a jump freighter, or no route, nothing is priced (None) and hauls show
without a cost.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.services import jump, memo

BR_M3 = 9_000.0        # what a blockade runner carries (the same line local hauls use)
FALLBACK_TTL = 600.0   # seconds the stand-in freighter (no jump pilot set up) is kept
_FALLBACK: dict = {"until": 0.0, "pilot": None}


@dataclass
class Trip:
    """A jump freighter round trip between two hubs."""
    a: int                      # system ids
    b: int
    ly: float                   # one way
    jumps: int                  # one way
    econ_fuel: int              # isotopes one way on economizers (empty, or the load fits the bare hull)
    full_fuel: int              # isotopes one way on ORE expanders
    hold_m3: float              # what it carries on expanders (economizers riding in the hold)
    bare_m3: float              # what it carries with economizers fitted
    price: float                # ISK per isotope
    pilot: str = ""
    ship: str = ""
    isotope: str = ""

    def _leg(self, load: float) -> int:
        return self.full_fuel if load > self.bare_m3 else self.econ_fuel

    def cost(self, out_m3: float, back_m3: float) -> dict:
        """Whole round trips for these loads: {ship, trips, fuel, isk}."""
        if max(out_m3, back_m3) <= BR_M3:
            return {"ship": "Blockade runner", "trips": 0, "fuel": 0, "isk": 0.0}
        hold = self.hold_m3 or 1.0
        trips = max(math.ceil(out_m3 / hold), math.ceil(back_m3 / hold), 1)
        fuel, out, back = 0, out_m3, back_m3
        for _ in range(trips):
            o, b = min(out, hold), min(back, hold)
            fuel += self._leg(o) + self._leg(b)
            out, back = out - o, back - b
        return {"ship": "Jump freighter", "trips": trips, "fuel": fuel, "isk": fuel * self.price}

    def about(self, out_m3: float, back_m3: float) -> float:
        """ISK for these loads as a share of trips (at least one): for comparing where to
        build one item, whose parts would share the trips with everything else moved."""
        if max(out_m3, back_m3) <= BR_M3:
            return 0.0
        hold = self.hold_m3 or 1.0
        share = max(out_m3 / hold, back_m3 / hold, 1.0)
        one = self._leg(min(out_m3, hold)) + self._leg(min(back_m3, hold))
        return share * one * self.price


def _isotope_price(db: Session, fuel_type: int | None) -> float:
    """The Jump Planner's own isotope price (kept daily); the Jita price if that is missing."""
    if not fuel_type:
        return 0.0
    kept = (jump._get_json(db, "jump:isotope_prices", {}) or {}).get("prices") or {}
    p = kept.get(str(fuel_type)) or kept.get(fuel_type)
    if p:
        return float(p)
    from app.models import MarketPrice
    row = db.get(MarketPrice, fuel_type)
    return float((row.jita_sell or row.jita_buy or 0) if row else 0)


def _any_freighter(db: Session):
    """With no jump pilot set up: the jump freighter one of your characters is trained for
    (the Jump Planner's own ship list), flown at that character's skills; the biggest hold
    wins. None when the ship data isn't loaded or nobody is known to fly one."""
    from app.models import Character
    from app.services import jump_finder
    ships = (jump_finder.catalog(db) or {}).get("Jump Freighter") or []
    if not ships:
        return None
    best = None
    for tid, rows in jump_finder.ship_pilots(db, [x["type_id"] for x in ships]).items():
        row = next((r for r in rows if r.get("can")), None)
        char = db.get(Character, row["id"]) if row else None
        p = jump_finder.profile_for(db, char, tid) if char is not None else None
        if p is None or not p.ready or not (p.base or {}).get("cargo"):
            continue
        race = jump.RACE.get((p.ship_name or "").split()[0], "")
        racial = jump._skill_levels(db, char.character_id).get(f"{race} Freighter", 0) if race else 0
        p.hull_fuel = p.fuel_per_ly                                  # skills in, no modules
        p.hull_cargo = p.base["cargo"] * (1 + p.bonus["cargo_per_racial"] * racial)
        p.cargo_m3 = p.hull_cargo
        if best is None or p.cargo_with(jump.LOW_SLOTS) > best.cargo_with(jump.LOW_SLOTS):
            best = p
    return best


def pilot(db: Session):
    """Whose freighter prices the trips: of the jump pilots switched on and ready, the one
    that carries the most on expanders; with none set up, a character trained for one."""
    def make():
        ready = [p for p in jump.profiles(db, enabled_only=True) if p.ready]
        if ready:
            return max(ready, key=lambda p: (p.cargo_with(jump.LOW_SLOTS), p.name))
        # Reading every character's skills is not for every page view: kept ten minutes.
        if _FALLBACK["until"] < time.monotonic():
            _FALLBACK.update(until=time.monotonic() + FALLBACK_TTL, pilot=_any_freighter(db))
        return _FALLBACK["pilot"]
    return memo.remember(db, ("mfg-haul-pilot",), make)


_ROUTES: dict[tuple, tuple | None] = {}      # (a, b, pilot numbers, jammed systems) -> (ly, jumps, econ fuel, full fuel)
_ROUTES_KEEP = 64


def clear_routes() -> None:
    _ROUTES.clear()
    _FALLBACK.update(until=0.0, pilot=None)


def trip(db: Session, a: int | None, b: int | None) -> Trip | None:
    """The round trip between two hub systems, or None when it cannot be priced (no jump
    pilot, no route, no isotope price, or the same system)."""
    if not a or not b or a == b:
        return None
    lo, hi = min(a, b), max(a, b)

    def make():
        p = pilot(db)
        if p is None:
            return None
        price = _isotope_price(db, p.fuel_type)
        if not price:
            return None
        full_rate = p.fuel_with(0) if p.hull_fuel else p.fuel_per_ly
        econ_rate = p.empty_fuel_per_ly
        key = (lo, hi, p.character_id, round(p.range_ly, 3), round(econ_rate, 2), round(full_rate, 2),
               frozenset(jump.jammed(db)))
        if key not in _ROUTES:
            r = jump.plan_route(db, lo, hi, p)
            if len(_ROUTES) >= _ROUTES_KEEP:
                _ROUTES.clear()
            _ROUTES[key] = None if (r.error or not r.legs) else (
                r.total_ly, r.jumps, sum(jump.fuel_for(leg.ly, econ_rate) for leg in r.legs),
                sum(jump.fuel_for(leg.ly, full_rate) for leg in r.legs))
        got = _ROUTES[key]
        if got is None:
            return None
        vol = (p.bonus or jump.BONUS_DEFAULTS).get("economizer_volume", jump.BONUS_DEFAULTS["economizer_volume"])
        hold = (p.cargo_with(jump.LOW_SLOTS) - jump.LOW_SLOTS * vol) if p.hull_cargo else p.hold_m3
        return Trip(a=lo, b=hi, ly=got[0], jumps=got[1], econ_fuel=got[2], full_fuel=got[3],
                    hold_m3=max(hold, 1.0), bare_m3=p.hull_cargo or p.cargo_m3, price=price,
                    pilot=p.name, ship=p.ship_name or "Jump freighter", isotope=p.fuel_name)
    return memo.remember(db, ("mfg-haul-trip", lo, hi), make)


def price_hauls(db: Session, hauls: list[dict]) -> tuple[float, list[dict]]:
    """Put the jump fuel on a build's hauls. Hauls between the same two systems at the same
    stage share round trips (what goes out and what comes back ride the same freighter), so
    the fuel is worked out per pair and stage and shared out by volume.

    Each jump haul gets "ship", "trips", "fuel_isk" (and "unpriced" when it cannot be
    priced). Returns (total ISK, [{a, b, from, to, stage, out_m3, back_m3, ship, trips,
    fuel, isk, pilot, hull, ly}])."""
    groups: dict[tuple, list[dict]] = {}
    for h in hauls:
        if h.get("how") != "jump" or h.get("suggest"):
            continue
        a, b = h.get("system_id"), h.get("to_system_id")
        if not a or not b:
            h["unpriced"] = True
            continue
        groups.setdefault((h.get("stage") or "before", min(a, b), max(a, b)), []).append(h)
    total, legs = 0.0, []
    for (stage, lo, hi), hs in groups.items():
        out_m3 = sum(h["m3"] for h in hs if h["system_id"] == lo)
        back_m3 = sum(h["m3"] for h in hs if h["system_id"] == hi)
        t = trip(db, lo, hi)
        if t is None:
            for h in hs:
                h["unpriced"] = max(out_m3, back_m3) > BR_M3
                if not h["unpriced"]:
                    h["ship"], h["trips"], h["fuel_isk"] = "Blockade runner", 0, 0.0
            continue
        c = t.cost(out_m3, back_m3)
        moved = (out_m3 + back_m3) or 1.0
        for h in hs:
            h["ship"], h["trips"], h["fuel_isk"] = c["ship"], c["trips"], c["isk"] * h["m3"] / moved
            if c["trips"]:                             # the round trips this haul rides on, with the others the same way
                h["leg"] = {"trips": c["trips"], "fuel": c["fuel"], "isk": c["isk"], "out_m3": out_m3, "back_m3": back_m3,
                            "hauls": len(hs), "pilot": t.pilot, "hull": t.ship, "ly": t.ly}
        total += c["isk"]
        if not c["trips"]:
            continue                                   # a blockade runner's worth: no fuel, no line
        first = next(h for h in hs if h["system_id"] == lo) if out_m3 else None
        other = next((h for h in hs if h["system_id"] == hi), None)
        legs.append({"a": lo, "b": hi, "stage": stage,
                     "from": (first["system"] if first else other["to_system"]),
                     "to": (first["to_system"] if first else other["system"]),
                     "out_m3": out_m3, "back_m3": back_m3, **c, "pilot": t.pilot, "hull": t.ship, "ly": t.ly})
    return total, legs


class Flows:
    """What a build moves between systems, for comparing where to build.

    A made item travels from where it is built to where it is used. A bought material that
    is bought where you live (`local`: no shipping in its price, or taken from stock) travels
    from the home system to where it is used; one priced with shipping is delivered to
    wherever it is used. Final products are not moved (a capital flies itself).

    steps: {made item: {material: units}}; where: {made item: system id}; volume: {type: m3
    each, packaged}; held: {type: {system id: units}} what is already there (stock, and running
    jobs where they run): used where it lies first, and carried from there otherwise."""

    def __init__(self, db: Session, steps: dict[int, dict[int, float]], where: dict[int, int | None],
                 volume: dict[int, float], home: int | None, local: set[int], held: dict[int, dict[int, float]] | None = None):
        self.db, self.steps, self.where = db, steps, dict(where)
        self.volume, self.home, self.local, self.held = volume, home, local, held or {}
        self.users: dict[int, list[tuple[int, float]]] = {}            # {material: [(made item, units)]}
        for t, mats in steps.items():
            for m, q in mats.items():
                self.users.setdefault(m, []).append((t, q))
        self._costs: dict[tuple, dict | None] = {}
        self.base = self._all(self.where)
        self.now = self.total(self.base)

    def _carry(self, m: int, need: dict[int, float], where: dict):
        """What travels so that each system has the m it needs: ((from, to), m3). What lies in
        a system is used there first, then it goes where it lacks; the rest comes from where m
        is made, or from home when it is bought there."""
        need, lie, vol = dict(need), dict(self.held.get(m) or {}), self.volume.get(m, 0.0)
        for d in need:
            n = min(need[d], lie.get(d, 0.0))
            if n:
                need[d] -= n
                lie[d] -= n
        for s in sorted(lie, key=lambda s: -lie[s]):
            for d in need:
                n = min(need[d], lie[s])
                if n > 0:
                    need[d] -= n
                    lie[s] -= n
                    yield (s, d), n * vol
        src = where.get(m) if m in self.steps else self.home if m in self.local else None
        for d, n in need.items():
            if n > 1e-9 and src and src != d:
                yield (src, d), n * vol

    def _all(self, where: dict) -> dict[tuple[int, int], float]:
        flows: dict[tuple[int, int], float] = {}
        for m, users in self.users.items():
            need: dict[int, float] = {}
            for t, q in users:
                if where.get(t):
                    need[where[t]] = need.get(where[t], 0.0) + q
            for k, v in self._carry(m, need, where):
                flows[k] = flows.get(k, 0.0) + v
        return flows

    def _pair(self, lo: int, hi: int, out_m3: float, back_m3: float) -> dict | None:
        """Round trips for one pair of systems; None when it cannot be priced."""
        if max(out_m3, back_m3) <= BR_M3:
            return {"ship": "Blockade runner", "trips": 0, "fuel": 0, "isk": 0.0}
        key = (lo, hi, round(out_m3), round(back_m3))
        if key not in self._costs:
            t = trip(self.db, lo, hi)
            self._costs[key] = t.cost(out_m3, back_m3) if t else None
        return self._costs[key]

    def total(self, flows: dict[tuple[int, int], float], only: set | None = None) -> dict:
        """{isk, trips, m3, unpriced} for these flows (or only the pairs in `only`)."""
        pairs = {(min(a, b), max(a, b)) for a, b in flows}
        isk, trips, m3, unpriced = 0.0, 0, 0.0, False
        for lo, hi in pairs:
            if only is not None and (lo, hi) not in only:
                continue
            out, back = flows.get((lo, hi), 0.0), flows.get((hi, lo), 0.0)
            c = self._pair(lo, hi, out, back)
            m3 += out + back
            if c is None:
                unpriced = True
                continue
            isk += c["isk"]
            trips += c["trips"]
        return {"isk": isk, "trips": trips, "m3": m3, "unpriced": unpriced}

    def moved(self, t: int, to: int) -> dict:
        """Building t in `to` instead of where it is now: {isk, trips} are the change in the
        whole build's jump fuel and trips (it shares trips with everything else moved);
        m3 is what t itself would then send between systems."""
        if t not in self.steps:
            return {"isk": 0.0, "trips": 0, "m3": 0.0, "unpriced": False}
        there = {**self.where, t: to}
        mine = self._own(t, to, there)
        if self.where.get(t) == to:
            return {"isk": 0.0, "trips": 0, "m3": mine, "unpriced": False}
        flows = self._all(there)
        touched = {(min(k), max(k)) for k in self.base.keys() | flows.keys() if abs(self.base.get(k, 0.0) - flows.get(k, 0.0)) > 1e-6}
        was, then = self.total(self.base, touched), self.total(flows, touched)
        return {"isk": then["isk"] - was["isk"], "trips": then["trips"] - was["trips"], "m3": mine,
                "unpriced": was["unpriced"] or then["unpriced"]}

    def _own(self, t: int, at: int | None, where: dict) -> float:
        """The m3 that arrive for building t at `at`, and what leaves of it for where it is used."""
        if not at:
            return 0.0
        into = sum(v for m, q in self.steps[t].items() for _k, v in self._carry(m, {at: q}, where))
        need: dict[int, float] = {}
        for c, q in self.users.get(t, ()):
            if where.get(c):
                need[where[c]] = need.get(where[c], 0.0) + q
        return into + sum(v for (src, _d), v in self._carry(t, need, where) if src == at)

    def with_moves(self, where: dict[int, int]) -> dict:
        """The whole build's fuel with these items built where `where` says (the rest as now)."""
        return self.total(self._all({**self.where, **where}))

    def everything_in(self, to: int, which: set[int]) -> dict:
        """The whole build's fuel with every item in `which` built in `to`."""
        return self.total(self._all({**self.where, **{t: to for t in which}}))
