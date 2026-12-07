"""Hauling v2 planner: the jumps, the fits and the fuel for a night's work.

Everything is costed leg by leg, per hull, at the real route flown (midpoints included):

- An empty leg flies with three economizers; a loaded leg with as many as the load leaves
  room for. Fuel is priced at Jita buy for that hull's isotope. Nothing else is a cost.
- A courier quoted on its own is a round trip from home: out to the pickup, the loaded run,
  and home again (the first leg vanishes when the pickup is home).
- Several couriers flown together are chained: start -> pickup -> drop -> next pickup ...
  and home once at the end. The plan says what that saves against flying each alone.
- A bulk job is re-based at its hub: out from where the hulls are to the first pickup, to
  the hub, then hub -> pickup -> hub for every other load, and home once at the end.
- Midpoints prefer systems with a tether; a jump that must land elsewhere says so.
- Fatigue: a jump made with the red timer at or under ten minutes counts as fresh, so the
  plan marks the jumps where a short hold finishes the run sooner.

Nothing here writes. The result is plain data for the Flight Manifest and the quote engine.
"""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models import MapSystem
from app.services import jump
from app.services.bulk_plan import jump_fatigue
from app.services.hauling_v2.fleet import Pilot
from app.services.hauling_v2.pricing import DEFAULTS, Settings

TETHER_KEY = "hv2:tether_systems"        # system ids with an alliance structure to tether on
KICKOUT_KEY = "hv2:kickout_systems"      # system ids whose station undocks you out of docking range
FALLBACK_ISOTOPE_ISK = 600.0             # only when Jita has no price for an isotope yet

BADGE_ECON = "ECONOMIZERS"
BADGE_ORE = "ORE CARGO REFIT"
BADGE_NO_TETHER = "NO TETHER"
BADGE_ONLY_ROUTE = "ONLY ROUTE"
BADGE_KICKOUT = "KICK-OUT"
BADGE_GATES = "GATES"

MAX_EXACT_ORDER = 7                       # couriers ordered by trying every order up to this many
MIN_HOLD_SAVING = 1.0                     # minutes a hold must save before it is suggested


class PlanError(Exception):
    """A plan that can't be flown: an unknown system, no route, nothing that can carry it."""


# ------------------------------------------------------------------ what a plan is made of

@dataclass
class Hop:
    to_id: int
    to: str
    ly: float
    isotopes: int


@dataclass
class Leg:
    """One hull flying from one system to another (one or more jumps)."""
    pilot_id: int
    pilot: str
    hull: str
    frm_id: int
    frm: str
    to_id: int
    to: str
    purpose: str                              # approach | haul | home
    m3: float = 0.0
    economizers: int = jump.LOW_SLOTS
    fuel_type: int | None = None
    hops: list[Hop] = field(default_factory=list)
    isk: float = 0.0
    jobs: dict = field(default_factory=dict)  # whose cargo is aboard: {job ref: m3}
    gates_to: str | None = None               # lands in `to`... then gates on to here

    @property
    def ly(self) -> float:
        return sum(h.ly for h in self.hops)

    @property
    def isotopes(self) -> int:
        return sum(h.isotopes for h in self.hops)


@dataclass
class Plan:
    kind: str                                 # courier | couriers | bulk
    legs: list[Leg] = field(default_factory=list)
    steps: list[dict] = field(default_factory=list)
    job_fuel: dict = field(default_factory=dict)        # {job ref: ISK of fuel it carries}
    fatigue: dict = field(default_factory=dict)         # {pilot name: fatigue_holds(...)}
    loads: int = 0
    separate_isk: float | None = None         # couriers: fuel if each were flown alone from home
    price_estimated: bool = False             # an isotope had no Jita price: 600 ISK assumed
    notes: list[str] = field(default_factory=list)

    @property
    def isk(self) -> float:
        return sum(leg.isk for leg in self.legs)

    @property
    def ly(self) -> float:
        return sum(leg.ly for leg in self.legs)

    @property
    def hull_jumps(self) -> int:
        return sum(len(leg.hops) for leg in self.legs)

    @property
    def cyno_lights(self) -> int:
        """One cyno per fleet jump: hulls that jump together share it."""
        return sum(1 for st in self.steps if st["kind"] == "jump")

    @property
    def isotopes(self) -> dict[int, int]:
        out: dict[int, int] = {}
        for leg in self.legs:
            if leg.fuel_type:
                out[leg.fuel_type] = out.get(leg.fuel_type, 0) + leg.isotopes
        return out

    @property
    def pilots(self) -> list[str]:
        return list(dict.fromkeys(leg.pilot for leg in self.legs))

    @property
    def saving(self) -> float | None:
        return None if self.separate_isk is None else self.separate_isk - self.isk


@dataclass(frozen=True)
class Courier:
    ref: str | int
    pickup_id: int
    drop_id: int
    m3: float


@dataclass(frozen=True)
class Stop:
    """One pickup system of a bulk job. `jobs` says whose cargo it is: ((ref, m3), ...)."""
    system_id: int
    m3: float
    jobs: tuple = ()

    def shares(self) -> dict:
        return dict(self.jobs) if self.jobs else {"job": self.m3}


# ------------------------------------------------------------------ fatigue

def fatigue_holds(jumps: list[float], fatigue: float = 0.0) -> dict:
    """The quickest way through a run of jumps (light years each), starting with `fatigue`
    minutes on the red timer. Before any jump you may hold until the timer is down to ten
    minutes; that jump then counts as fresh. Returns the hold before each jump, the minutes
    each hold saves, the finish time with and without holds, and the worst the timer gets.
    Time is counted from now to the last jump (the cooldown after it doesn't delay anything)."""
    n = len(jumps)
    memo: dict = {}

    def best(i: int, f: float) -> tuple[float, tuple]:
        """(minutes from being ready for jump i to making the last jump, holds from i on)."""
        if i >= n:
            return 0.0, ()
        key = (i, round(f, 3))
        if key in memo:
            return memo[key]

        def go(start: float) -> tuple[float, tuple]:
            cooldown, after = jump_fatigue(start, jumps[i])
            if i == n - 1:
                return 0.0, ()
            rest, holds = best(i + 1, max(0.0, after - cooldown))
            return cooldown + rest, holds
        now_t, now_h = go(f)
        choice = (now_t, (0.0,) + now_h, 0.0)
        if f > 10.0 + 1e-9:
            hold = f - 10.0
            held_t, held_h = go(10.0)
            if hold + held_t < now_t - MIN_HOLD_SAVING:      # not worth a callout for seconds
                choice = (hold + held_t, (hold,) + held_h, now_t - (hold + held_t))
        memo[key] = (choice[0], choice[1])
        saves[key] = choice[2]
        return memo[key]

    saves: dict = {}
    finish, holds = best(0, fatigue)
    # replay: the plain run, and the chosen one for its peak and each hold's saving
    plain, f, peak_plain = 0.0, fatigue, fatigue
    for i, dist in enumerate(jumps):
        cooldown, after = jump_fatigue(f, dist)
        peak_plain = max(peak_plain, after)
        if i < n - 1:
            plain += cooldown
        f = max(0.0, after - cooldown)
    f, peak, saved = fatigue, fatigue, []
    for i, dist in enumerate(jumps):
        saved.append(round(saves.get((i, round(f, 3)), 0.0), 1) if holds[i] else 0.0)
        f = f - holds[i]
        cooldown, after = jump_fatigue(f, dist)
        peak = max(peak, after)
        f = max(0.0, after - cooldown)
    return {"holds": [round(h, 1) for h in holds], "saves": saved, "finish": round(finish, 1),
            "plain_finish": round(plain, 1), "peak": round(peak, 1), "plain_peak": round(peak_plain, 1),
            "end": round(f, 1)}


# ------------------------------------------------------------------ the planner

def isotope_prices(db: Session, pilots: list[Pilot]) -> tuple[dict[int, float], bool]:
    """(Jita buy per isotope the fleet burns, whether any had to be assumed)."""
    from app.services import prices
    wanted = {p.fuel_type for p in pilots if p.fuel_type}
    found = prices.jita_buy(db, wanted) if wanted else {}
    return ({t: found.get(t, FALLBACK_ISOTOPE_ISK) for t in wanted}, bool(wanted - set(found)))


def marked_systems(db: Session, key: str) -> set[int]:
    return {int(i) for i in (jump._get_json(db, key, []) or [])}


class Planner:
    def __init__(self, db: Session, pilots: list[Pilot], s: Settings = DEFAULTS,
                 prices: dict[int, float] | None = None, avoid=None):
        if not pilots:
            raise PlanError("No jump freighter pilot is ready.")
        self.db, self.pilots, self.s = db, pilots, s
        self.avoid = frozenset(avoid or ())        # go around these, for this plan only
        self.price_estimated = False
        if prices is None:
            prices, self.price_estimated = isotope_prices(db, pilots)
        self.prices = prices
        self.tether = marked_systems(db, TETHER_KEY)
        self.kickout = marked_systems(db, KICKOUT_KEY)
        home = jump.find_system(db, s.home)
        if home is None:
            raise PlanError(f"{s.home} isn't on the star map (is it downloaded?).")
        self.home_id = home.system_id
        self._routes: dict = {}
        self._names: dict[int, str] = {}

    # -- systems and routes

    def system_id(self, name_or_id) -> int:
        if isinstance(name_or_id, int):
            return name_or_id
        ms = jump.find_system(self.db, str(name_or_id))
        if ms is None:
            raise PlanError(f"Unknown system: {name_or_id}")
        return ms.system_id

    def name(self, system_id: int) -> str:
        if system_id not in self._names:
            ms = self.db.get(MapSystem, system_id)
            self._names[system_id] = ms.name if ms else str(system_id)
        return self._names[system_id]

    def where(self, pilot: Pilot) -> int:
        return pilot.system_id or self.home_id

    def route(self, pilot: Pilot, a: int, b: int) -> jump.Route:
        key = (round(pilot.range_ly, 4), a, b)
        if key not in self._routes:
            r = jump.plan_route(self.db, a, b, pilot.profile, prefer=self.tether or None,
                                avoid=(self.avoid - {a, b}) or None)
            if r.error:
                raise PlanError(f"{self.name(a)} → {self.name(b)}: {r.error}")
            self._routes[key] = r
        return self._routes[key]

    def leg(self, pilot: Pilot, a: int, b: int, *, m3: float = 0.0, jobs: dict | None = None,
            purpose: str = "haul") -> Leg | None:
        """One hull from a to b with `m3` aboard; None when it is already there."""
        if a == b:
            return None
        if m3 > 0 and pilot.load_class(m3) is None:
            raise PlanError(f"{m3:,.0f} m³ doesn't fit {pilot.name}'s {pilot.hull} ({pilot.hold:,.0f} m³).")
        r = self.route(pilot, a, b)
        econ = pilot.economizers_for(m3)
        per_ly = pilot.per_ly(econ)
        hops = [Hop(h.to.system_id, h.to.name, h.ly, jump.fuel_for(h.ly, per_ly)) for h in r.legs]
        end = r.landing or r.dest
        leg = Leg(pilot.id, pilot.name, pilot.hull, a, self.name(a), end.system_id, end.name, purpose,
                  m3=m3, economizers=econ, fuel_type=pilot.fuel_type, hops=hops, jobs=dict(jobs or {}),
                  gates_to=r.dest.name if r.landing is not None else None)
        leg.isk = leg.isotopes * self.prices.get(pilot.fuel_type or 0, FALLBACK_ISOTOPE_ISK)
        return leg

    def cheapest(self, m3: float) -> Pilot:
        """The cheapest hull that can carry it (the fleet is kept cheapest first)."""
        from app.services.hauling_v2.fleet import rank
        for p in rank(self.pilots, self.prices):
            if p.load_class(m3) is not None:
                return p
        raise PlanError(f"{m3:,.0f} m³ is more than any one hull carries.")

    # -- steps: what the pilot reads, in order

    def _jump_steps(self, legs: list[Leg], first: bool = False) -> list[dict]:
        """Legs flown together as fleet jumps: hulls taking the same hops share a step (and
        a cyno)."""
        groups: dict[tuple, list[Leg]] = {}
        for leg in legs:
            groups.setdefault((leg.frm_id,) + tuple(h.to_id for h in leg.hops), []).append(leg)
        steps = []
        for path, members in groups.items():
            for i in range(len(path) - 1):
                iso: dict[int, int] = {}
                for leg in members:
                    if leg.fuel_type:
                        iso[leg.fuel_type] = iso.get(leg.fuel_type, 0) + leg.hops[i].isotopes
                to_id, last = path[i + 1], i == len(path) - 2
                badges = []
                if i == 0 and all(leg.m3 == 0 for leg in members) and first:
                    badges.append(BADGE_ECON)
                if self.tether and to_id not in self.tether:
                    badges.append(BADGE_NO_TETHER)
                    if not last:
                        badges.append(BADGE_ONLY_ROUTE)   # a midpoint the route could not avoid
                if to_id in self.kickout:
                    badges.append(BADGE_KICKOUT)
                if last and members[0].gates_to:
                    badges.append(BADGE_GATES)
                steps.append({
                    "kind": "jump", "from_id": path[i], "from": self.name(path[i]), "to_id": to_id,
                    "to": self.name(to_id), "ly": round(members[0].hops[i].ly, 3),
                    "pilots": [leg.pilot for leg in members], "loaded": any(leg.m3 > 0 for leg in members),
                    "m3": {leg.pilot: leg.m3 for leg in members if leg.m3 > 0}, "isotopes": iso,
                    "isk": sum(leg.hops[i].isotopes * self.prices.get(leg.fuel_type or 0, FALLBACK_ISOTOPE_ISK)
                               for leg in members),
                    "gates_to": members[0].gates_to if last else None, "badges": badges})
        return steps

    def _load_step(self, system_id: int, loads: dict[int, float], unload: bool = False) -> dict:
        by = {p.id: p for p in self.pilots}
        fits = {by[pid].name: jump.LOW_SLOTS - by[pid].economizers_for(m3) for pid, m3 in loads.items()}
        badge = BADGE_ECON if unload else (BADGE_ORE if any(fits.values()) else None)
        return {"kind": "unload" if unload else "load", "system_id": system_id, "system": self.name(system_id),
                "m3": {by[pid].name: m3 for pid, m3 in loads.items()},
                "expanders": {} if unload else {n: k for n, k in fits.items() if k},
                "badges": [badge] if badge else []}

    def _finish(self, plan: Plan) -> Plan:
        """Running totals on the steps, and each hull's fatigue with its holds."""
        isk, ly = 0.0, 0.0
        per_pilot: dict[str, list[int]] = {}
        for i, st in enumerate(plan.steps):
            if st["kind"] == "jump":
                isk += st["isk"]
                ly += st["ly"]
                for name in st["pilots"]:
                    per_pilot.setdefault(name, []).append(i)
            st["total_isk"], st["total_ly"] = isk, round(ly, 3)
        start = {p.name: p.fatigue_min for p in self.pilots}
        for name, idx in per_pilot.items():
            out = fatigue_holds([plan.steps[i]["ly"] for i in idx], start.get(name, 0.0))
            plan.fatigue[name] = out
            for i, hold, saves in zip(idx, out["holds"], out["saves"]):
                if hold > 0:
                    plan.steps[i].setdefault("holds", {})[name] = {"minutes": hold, "saves": saves}
        plan.price_estimated = self.price_estimated
        return plan

    # -- couriers

    def standalone(self, c: Courier, pilot: Pilot | None = None) -> Plan:
        """One courier on its own: home -> pickup -> drop -> home, in the cheapest hull that
        carries it. This is what a quote's floor is built on."""
        pilot = pilot or self.cheapest(c.m3)
        legs = [self.leg(pilot, self.home_id, c.pickup_id, purpose="approach"),
                self.leg(pilot, c.pickup_id, c.drop_id, m3=c.m3, jobs={c.ref: c.m3}),
                self.leg(pilot, c.drop_id, self.home_id, purpose="home")]
        plan = Plan("courier", [leg for leg in legs if leg is not None], loads=1)
        plan.job_fuel = {c.ref: plan.isk}
        return plan

    def _units(self, couriers: list[Courier], pilot: Pilot) -> list[tuple[int, int, dict]]:
        """Couriers on the same lane packed into as few holds as they fit (largest first)."""
        lanes: dict[tuple[int, int], list[Courier]] = {}
        for c in couriers:
            if pilot.load_class(c.m3) is None:
                raise PlanError(f"Courier {c.ref} ({c.m3:,.0f} m³) doesn't fit {pilot.name}'s {pilot.hull}.")
            lanes.setdefault((c.pickup_id, c.drop_id), []).append(c)
        units = []
        for (a, b), rows in lanes.items():
            holds: list[dict] = []
            for c in sorted(rows, key=lambda c: -c.m3):
                home = next((h for h in holds if sum(h.values()) + c.m3 <= pilot.hold + 1e-6), None)
                if home is None:
                    home = {}
                    holds.append(home)
                home[c.ref] = home.get(c.ref, 0.0) + c.m3
            units += [(a, b, h) for h in holds]
        return units

    def couriers(self, couriers: list[Courier], *, from_home: bool = False, return_home: bool = True) -> Plan:
        """Several couriers flown as one run by one hull: the order that burns the least,
        ending at home. `separate_isk` is the fuel if each were flown alone from home."""
        if not couriers:
            raise PlanError("Nothing to plan.")
        pilot = self.cheapest(max(c.m3 for c in couriers))
        start = self.home_id if from_home else self.where(pilot)
        units = self._units(couriers, pilot)

        def run(order) -> list[tuple[Leg, bool]]:
            at, legs = start, []
            for a, b, jobs in order:
                legs.append((self.leg(pilot, at, a, purpose="approach"), False))
                legs.append((self.leg(pilot, a, b, m3=sum(jobs.values()), jobs=jobs), True))
                at = b
            if return_home:
                legs.append((self.leg(pilot, at, self.home_id, purpose="home"), False))
            return [(leg, loaded) for leg, loaded in legs if leg is not None]

        def cost(order) -> float:
            return sum(leg.isk for leg, _ in run(order))
        if len(units) <= MAX_EXACT_ORDER:
            order = min(itertools.permutations(units), key=lambda o: (round(cost(o), 2), [u[0] for u in o]))
        else:                                   # too many to try every order: nearest pickup next
            left, order, at = list(units), [], start
            while left:
                nxt = min(left, key=lambda u: self.leg(pilot, at, u[0]).isk if at != u[0] else 0.0)
                left.remove(nxt)
                order.append(nxt)
                at = nxt[1]
        plan = Plan("couriers", loads=len(units), price_estimated=self.price_estimated)
        at, first = start, True
        for a, b, jobs in order:
            approach = self.leg(pilot, at, a, purpose="approach")
            haul = self.leg(pilot, a, b, m3=sum(jobs.values()), jobs=jobs)
            if approach is not None:
                plan.legs.append(approach)
                plan.steps += self._jump_steps([approach], first)
            plan.steps.append(self._load_step(a, {pilot.id: haul.m3}))
            plan.legs.append(haul)
            plan.steps += self._jump_steps([haul])
            plan.steps.append(self._load_step(b, {pilot.id: haul.m3}, unload=True))
            self._share(plan, [leg for leg in (approach, haul) if leg is not None], jobs)
            at, first = b, False
        if return_home:
            home = self.leg(pilot, at, self.home_id, purpose="home")
            if home is not None:
                plan.legs.append(home)
                plan.steps += self._jump_steps([home])
                self._share(plan, [home], {c.ref: c.m3 for c in couriers})
        plan.separate_isk = sum(self.standalone(c, pilot).isk for c in couriers)
        return self._finish(plan)

    @staticmethod
    def _share(plan: Plan, legs: list[Leg], jobs: dict) -> None:
        """Split these legs' fuel between the jobs by the m3 each has in them."""
        total = sum(jobs.values())
        fuel = sum(leg.isk for leg in legs)
        for ref, m3 in jobs.items():
            plan.job_fuel[ref] = plan.job_fuel.get(ref, 0.0) + (fuel * m3 / total if total else 0.0)

    # -- bulk

    def _wave(self, remaining: float, max_hulls: int, ranked: list[Pilot]) -> dict[int, float]:
        """The hulls for the next trip to a pickup and what each carries: as many as the
        volume needs (up to the limit), cheapest first. When this trip clears the pickup the
        load is shared evenly, so each hull keeps as many economizers as it can."""
        chosen, room = [], 0.0
        for p in ranked[:max_hulls]:
            chosen.append(p)
            room += p.hold
            if room >= remaining - 1e-6:
                break
        if room >= remaining - 1e-6:
            even = remaining / len(chosen)
            if all(even <= p.hold + 1e-6 for p in chosen):
                return {p.id: even for p in chosen}
        loads, left = {}, remaining
        for p in chosen:
            take = min(p.hold, left)
            if take > 1e-6:
                loads[p.id] = take
                left -= take
        return loads

    def bulk(self, stops: list[Stop], hub_id: int, *, hulls: int | str = "auto",
             return_home: bool = True) -> Plan:
        """A bulk job to one hub. `hulls`: "auto" sends as many as each pickup needs; a number
        caps it (1 = the cheapest hull does every trip). Tries each pickup as the first one
        (the only choice that changes the fuel once trips are re-based) and keeps the best."""
        stops = [st for st in stops if st.m3 > 1e-6]
        if not stops:
            raise PlanError("Nothing to plan.")
        limit = len(self.pilots) if hulls == "auto" else max(1, min(int(hulls), len(self.pilots)))
        best: Plan | None = None
        for first in stops:
            rest = sorted((st for st in stops if st is not first),
                          key=lambda st: (st.system_id != first.system_id, self.name(st.system_id)))
            plan = self._bulk([first] + rest, hub_id, limit, return_home)
            if best is None or (round(plan.isk, 2), plan.cyno_lights) < (round(best.isk, 2), best.cyno_lights):
                best = plan
        return best

    def _bulk(self, order: list[Stop], hub_id: int, limit: int, return_home: bool) -> Plan:
        from app.services.hauling_v2.fleet import rank
        ranked = rank(self.pilots, self.prices)
        by = {p.id: p for p in ranked}
        at = {p.id: self.where(p) for p in ranked}
        plan, used, first = Plan("bulk"), [], True
        all_jobs: dict = {}
        for stop in order:
            shares = stop.shares()
            for ref, m3 in shares.items():
                all_jobs[ref] = all_jobs.get(ref, 0.0) + m3
            remaining = stop.m3
            while remaining > 1e-6:
                loads = self._wave(remaining, limit, ranked)
                if not loads:
                    raise PlanError("No hull can carry this.")
                carried = sum(loads.values())
                jobs = {ref: m3 * carried / stop.m3 for ref, m3 in shares.items()}
                approach, haul = [], []
                for pid, m3 in loads.items():
                    p = by[pid]
                    if pid not in used:
                        used.append(pid)
                    leg = self.leg(p, at[pid], stop.system_id, purpose="approach")
                    if leg is not None:
                        approach.append(leg)
                    haul.append(self.leg(p, stop.system_id, hub_id, m3=m3,
                                         jobs={ref: v * m3 / carried for ref, v in jobs.items()}))
                    at[pid] = hub_id
                haul = [leg for leg in haul if leg is not None]
                plan.legs += approach + haul
                plan.steps += self._jump_steps(approach, first)
                plan.steps.append(self._load_step(stop.system_id, loads))
                plan.steps += self._jump_steps(haul)
                plan.steps.append(self._load_step(hub_id, loads, unload=True))
                self._share(plan, approach + haul, jobs)
                plan.loads += len(loads)
                remaining -= carried
                first = False
        if return_home:
            home = [leg for leg in (self.leg(by[pid], at[pid], self.home_id, purpose="home") for pid in used)
                    if leg is not None]
            plan.legs += home
            plan.steps += self._jump_steps(home)
            self._share(plan, home, all_jobs)
        return self._finish(plan)


# ------------------------------------------------------------------ straight-line check

def trip_ly(plan: Plan) -> float:
    """Light years flown by every hull (for the tests and the Ledger)."""
    return math.fsum(leg.ly for leg in plan.legs)
