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
  It is flown as one crew, for time rather than fuel: every hull the job will use leaves on
  the first trip, the trips are handed to whoever has flown least (so fatigue stays level),
  every hull flies the same hops (one cyno per fleet jump), and the routes keep to as few
  cyno systems as they can: a midpoint that serves several pickups is used for all of them.
- Midpoints prefer systems with a tether; a jump that must land elsewhere says so.
- Fatigue: a jump made with the blue (fatigue) timer at or under ten minutes counts as fresh, so the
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
BADGE_ORE = "ORE REFIT"
BADGE_NO_TETHER = "NO TETHER"
BADGE_ONLY_ROUTE = "ONLY ROUTE"
BADGE_KICKOUT = "KICK-OUT"
BADGE_GATES = "GATES"
BADGE_LEAVE_ECON = "ECONOMIZERS STAY HOME"   # two-way shuttle: fly fully expanded, the hold gains their room
BADGE_REFIT_ECON = "REFIT ECONOMIZERS"

MAX_EXACT_ORDER = 7                       # couriers ordered by trying every order up to this many
MAX_HOLD_JUMPS = 400          # longer runs (only an absurd quote) skip working out holds
MIN_HOLD_SAVING = 1.0                     # minutes a hold must save before it is suggested
LOADS_PER_HULL = 4                        # a bulk job brings one more hull for every this many loads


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
    fleet_finish: float = 0.0                 # minutes of waiting before jumps, the fleet as one
    price_estimated: bool = False             # an isotope had no Jita price: 600 ISK assumed
    notes: list[str] = field(default_factory=list)
    pair: dict | None = None                  # a two-way shuttle: each direction's refs and fuel alone
    bare: bool = False                        # a shuttle flown with the economizers left at home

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
    def cyno_systems(self) -> int:
        """Different systems a cyno is lit in."""
        return len({st["to_id"] for st in self.steps if st["kind"] == "jump"})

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
    minutes on the blue (fatigue) timer. Before any jump you may hold until the timer is down to ten
    minutes; that jump then counts as fresh. Returns the hold before each jump, the minutes
    each hold saves, the finish time with and without holds, and the worst the timer gets.
    Time is counted from now to the last jump (the cooldown after it doesn't delay anything)."""
    n = len(jumps)
    saves: dict = {}

    def nxt(start: float, i: int) -> float:          # the blue timer when ready for jump i + 1
        cooldown, after = jump_fatigue(start, jumps[i])
        return max(0.0, after - cooldown)

    # Every blue timer the run can reach before each jump: the plain chain, plus one fresh
    # chain from each place a hold could start (a hold always leaves 10 minutes, so at most
    # i + 1 of them before jump i). Worked out front to back, then best times back to front,
    # in loops: a run of any length (a huge quote) never runs out of stack.
    if n > MAX_HOLD_JUMPS:                           # so long a run: no holds worked out
        states: list[dict] = []
    else:
        states = [{} for _ in range(n)]
        if n:
            states[0][round(fatigue, 3)] = fatigue
        for i in range(n - 1):
            for f in list(states[i].values()):
                g = nxt(f, i)
                states[i + 1].setdefault(round(g, 3), g)
                if f > 10.0 + 1e-9:
                    g = nxt(10.0, i)
                    states[i + 1].setdefault(round(g, 3), g)
    best: list[dict] = [{} for _ in states]           # (i, key) -> (minutes to the last jump, hold)
    for i in range(len(states) - 1, -1, -1):
        for key, f in states[i].items():
            def go(start: float) -> float:
                if i == n - 1:
                    return 0.0
                cooldown, _after = jump_fatigue(start, jumps[i])
                return cooldown + best[i + 1][round(nxt(start, i), 3)][0]
            now_t = go(f)
            choice = (now_t, 0.0, 0.0)
            if f > 10.0 + 1e-9:
                hold = f - 10.0
                held_t = go(10.0)
                if hold + held_t < now_t - MIN_HOLD_SAVING:      # not worth a callout for seconds
                    choice = (hold + held_t, hold, now_t - (hold + held_t))
            best[i][key] = (choice[0], choice[1])
            saves[(i, key)] = choice[2]
    holds_l, f = [], fatigue
    for i in range(len(states)):
        hold = best[i][round(f, 3)][1]
        holds_l.append(hold)
        f = nxt(10.0 if hold else f, i)
    holds = tuple(holds_l) if states else (0.0,) * n
    finish = best[0][round(fatigue, 3)][0] if states and n else None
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
    if finish is None:
        finish = plain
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
        self.fleet: Pilot | None = None            # bulk: the shortest-ranged hull; every route is flown at its range
        self.cynos: set[int] | None = None         # bulk: systems the plan already lights a cyno in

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
        lead = self.fleet or pilot
        key = (round(lead.range_ly, 4), a, b, self.cynos is not None)
        if key not in self._routes:
            r = jump.plan_route(self.db, a, b, lead.profile, prefer=self.tether or None,
                                avoid=(self.avoid - {a, b}) or None, reuse=self.cynos)
            if r.error:
                raise PlanError(f"{self.name(a)} → {self.name(b)}: {r.error}")
            self._routes[key] = r
        if self.cynos is not None:
            self.cynos.update(h.to.system_id for h in self._routes[key].legs)
        return self._routes[key]

    def leg(self, pilot: Pilot, a: int, b: int, *, m3: float = 0.0, jobs: dict | None = None,
            purpose: str = "haul", bare: bool = False) -> Leg | None:
        """One hull from a to b with `m3` aboard; None when it is already there. `bare`: the
        hull flies fully expanded with its economizers left at home (a two-way shuttle), so
        every leg burns at the expanded rate and the hold is the bare hold."""
        if a == b:
            return None
        if bare:
            if m3 > pilot.bare_hold + 1e-6:
                raise PlanError(f"{m3:,.0f} m³ doesn't fit {pilot.name}'s {pilot.hull} ({pilot.bare_hold:,.0f} m³).")
        elif m3 > 0 and pilot.load_class(m3) is None:
            raise PlanError(f"{m3:,.0f} m³ doesn't fit {pilot.name}'s {pilot.hull} ({pilot.hold:,.0f} m³).")
        r = self.route(pilot, a, b)
        econ = 0 if bare else pilot.economizers_for(m3)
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

    def _load_step(self, system_id: int, loads: dict[int, float], unload: bool = False, bare: bool = False) -> dict:
        by = {p.id: p for p in self.pilots}
        fits = {by[pid].name: (jump.LOW_SLOTS if bare else jump.LOW_SLOTS - by[pid].economizers_for(m3))
                for pid, m3 in loads.items()}
        badge = None if bare else BADGE_ECON if unload else (BADGE_ORE if any(fits.values()) else None)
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
        self._fleet_waits(plan)
        plan.price_estimated = self.price_estimated
        return plan

    def _fleet_replay(self, plan: Plan, held: set) -> tuple[float, dict]:
        """Fly the plan's jumps as a fleet: each jump goes when the last of its hulls is ready
        (its red reactivation timer out, plus a hold where (step index, pilot) is in `held`); every hull's
        timers run down while the fleet waits. (total minutes waited, {step index: what each
        jump waits and the blue fatigue timers after it})."""
        fat = {p.name: float(p.fatigue_min or 0.0) for p in self.pilots}
        cool: dict[str, float] = {}
        total, out = 0.0, {}
        for i, st in enumerate(plan.steps):
            if st["kind"] != "jump":
                continue
            need = {}
            for name in st["pilots"]:
                c = cool.get(name, 0.0)
                h = max(0.0, fat.get(name, 0.0) - c - 10.0) if (i, name) in held else 0.0
                need[name] = (c, h)
            wait = max((c + h for c, h in need.values()), default=0.0)
            for name in set(fat) | set(cool):
                fat[name] = max(0.0, fat.get(name, 0.0) - wait)
                cool[name] = max(0.0, cool.get(name, 0.0) - wait)
            after, red = {}, {}
            for name in st["pilots"]:
                red[name] = fat.get(name, 0.0)
                c, a = jump_fatigue(fat.get(name, 0.0), st["ly"])
                cool[name], fat[name] = c, a
                after[name] = round(a, 1)
            out[i] = {"wait": wait, "need": need, "after": after, "red": red}
            total += wait
        return total, out

    def _fleet_waits(self, plan: Plan) -> None:
        """The wait before each jump, for the fleet as a whole (see _fleet_replay). Holds are
        first worked out hull by hull; one stays only if it makes the whole fleet finish at
        least MIN_HOLD_SAVING sooner, since every hull in the jump sits through it. Jumps are
        numbered on their own (Jump 1, 2, …), and each carries `wait` (minutes), `waits` per
        hull and the blue fatigue timer each hull has after it. `fleet_finish` is the sum of the waits."""
        held = {(i, name) for i, st in enumerate(plan.steps) if st["kind"] == "jump" for name in st.get("holds") or {}}
        total, _ = self._fleet_replay(plan, held)
        changed = True
        while changed:                                   # drop the holds the fleet doesn't gain from
            changed = False
            for h in sorted(held):
                without, _ = self._fleet_replay(plan, held - {h})
                if without < total + MIN_HOLD_SAVING:
                    held, total, changed = held - {h}, without, True
        saves = {h: self._fleet_replay(plan, held - {h})[0] - total for h in held}
        total, out = self._fleet_replay(plan, held)
        jn = 0
        for i, st in enumerate(plan.steps):
            if st["kind"] != "jump":
                continue
            jn += 1
            st["jn"] = jn
            o = out[i]
            kept = {n: {"minutes": round(o["need"][n][1], 1), "saves": round(saves[(i, n)], 1)}
                    for n in st["pilots"] if (i, n) in held}
            if kept:
                st["holds"] = kept
            else:
                st.pop("holds", None)
            st["wait"] = round(o["wait"], 1)
            st["waits"] = {n: {"cool": round(c, 1), "hold": round(h, 1), "red": round(o["red"][n], 1)}
                           for n, (c, h) in o["need"].items()}
            st["hold_saves"] = round(sum(v["saves"] for v in kept.values()), 1) if kept else 0.0
            st["red_after"] = o["after"]
        plan.fleet_finish = round(total, 1)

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
        load is shared the way that burns the least fuel (see _cheapest_split)."""
        chosen, room = [], 0.0
        for p in ranked[:max_hulls]:
            chosen.append(p)
            room += p.hold
            if room >= remaining - 1e-6:
                break
        if room >= remaining - 1e-6:
            split = self._cheapest_split(remaining, chosen)
            if split:
                return split
        loads, left = {}, remaining
        for p in chosen:
            take = min(p.hold, left)
            if take > 1e-6:
                loads[p.id] = take
                left -= take
        return loads

    def _cheapest_split(self, m3: float, hulls: list[Pilot]) -> dict[int, float] | None:
        """A pickup's last trip shared between these hulls so the loaded jump burns the least
        fuel. Every fit is tried (0 to 3 ORE expanders a hull, the rest economizers): the
        cheapest set of fits that holds it all wins, then the fewest expanders to swap in, and
        the load is spread as evenly as those fits allow. Two hulls with 2 expanders each can
        beat one full hull and one part-loaded, and the other way round: it depends on the volume."""
        if any(not p.limits for p in hulls):
            even = m3 / len(hulls)
            return {p.id: even for p in hulls} if all(even <= p.hold + 1e-6 for p in hulls) else None
        best = None
        for fits in itertools.product(*(range(len(p.limits)) for p in hulls)):    # fits[i] = expanders on hull i
            caps = [p.limits[k] for p, k in zip(hulls, fits)]
            if sum(caps) < m3 - 1e-6:
                continue
            fuel = sum(p.per_ly(len(p.limits) - 1 - k) * self.prices.get(p.fuel_type or 0, FALLBACK_ISOTOPE_ISK)
                       for p, k in zip(hulls, fits))
            key = (round(fuel, 6), sum(fits), max(fits) - min(fits))
            if best is None or key < best[0]:
                best = (key, caps)
        if best is None:
            return None
        loads, left = {}, m3                       # as even as the chosen fits allow: smallest hold first
        order = sorted(zip(hulls, best[1]), key=lambda pc: pc[1])
        for i, (p, cap) in enumerate(order):
            take = min(cap, left / (len(order) - i))
            loads[p.id] = take
            left -= take
        return {p.id: loads[p.id] for p in hulls}

    def _crew(self, stops: list[Stop], limit: int) -> list[Pilot]:
        """The hulls this job flies with, cheapest first: as many as its biggest pickup needs
        at once, and one more for every LOADS_PER_HULL loads so a long job is shared out."""
        from app.services.hauling_v2.fleet import rank
        ranked = rank(self.pilots, self.prices)[:limit]
        at_once = max(len(self._wave(st.m3, limit, ranked)) for st in stops)
        hold = max(p.hold for p in ranked)
        loads = sum(math.ceil(st.m3 / hold - 1e-9) for st in stops) if hold else 0
        return ranked[:min(limit, max(at_once, math.ceil(loads / LOADS_PER_HULL)))]

    def _seed_midpoints(self, stops: list[Stop], hub_id: int) -> None:
        """Pick the midpoints before any route is drawn: for the pickups one jump out of the
        hub's reach, the fewest systems that between them are in range of the hub and of every
        such pickup (the one serving most pickups first; a tether when there is one)."""
        g = jump.graph(self.db, self.avoid or None)
        hub = g.sys.get(hub_id)
        if hub is None:
            return
        reach = self.fleet.range_ly
        near_hub = {t.system_id: d for t, d in g.near(hub, reach)}
        options: dict[int, dict[int, float]] = {}
        for sid in {st.system_id for st in stops}:
            sysm = g.sys.get(sid)
            if sysm is None or sid == hub_id or sid in near_hub:
                continue
            via = {t.system_id: near_hub[t.system_id] + d for t, d in g.near(sysm, reach) if t.system_id in near_hub}
            if self.tether and any(m in self.tether for m in via):
                via = {m: d for m, d in via.items() if m in self.tether}
            if via:
                options[sid] = via
        while options:
            score: dict[int, tuple[int, float]] = {}
            for via in options.values():
                for mid, d in via.items():
                    n, total = score.get(mid, (0, 0.0))
                    score[mid] = (n + 1, total + d)
            mid = min(score, key=lambda m: (-score[m][0], m not in self.cynos, score[m][1] / score[m][0], m))
            self.cynos.add(mid)
            options = {sid: via for sid, via in options.items() if mid not in via}

    def bulk(self, stops: list[Stop], hub_id: int, *, hulls: int | str = "auto",
             return_home: bool = True, leave=frozenset()) -> Plan:
        """A bulk job to one hub, flown as one crew. `hulls`: "auto" brings as many as the job
        needs (see _crew); a number caps it (1 = the cheapest hull does every trip). Tries each
        pickup as the first one and keeps the plan with the fewest fleet jumps, then the least fuel.
        `leave`: hulls (ids) no later part of the run needs: they go home even when the rest
        don't, along with a hull already jumping there when they can (one cyno)."""
        stops = [st for st in stops if st.m3 > 1e-6]
        if not stops:
            raise PlanError("Nothing to plan.")
        limit = len(self.pilots) if hulls == "auto" else max(1, min(int(hulls), len(self.pilots)))
        crew = self._crew(stops, limit)
        self.fleet = min(crew, key=lambda p: p.range_ly)
        self.cynos = {self.home_id, hub_id} | {st.system_id for st in stops} | {self.where(p) for p in crew}
        try:
            self._seed_midpoints(stops, hub_id)
            best: Plan | None = None
            for first in stops:
                rest = sorted((st for st in stops if st is not first),
                              key=lambda st: (st.system_id != first.system_id, self.name(st.system_id)))
                plan = self._bulk([first] + rest, hub_id, crew, return_home, leave)
                if best is None or (plan.cyno_lights, round(plan.isk, 2)) < (best.cyno_lights, round(best.isk, 2)):
                    best = plan
            return best
        finally:
            self.fleet, self.cynos = None, None

    def _bulk(self, order: list[Stop], hub_id: int, crew: list[Pilot], return_home: bool,
              leave=frozenset()) -> Plan:
        by = {p.id: p for p in crew}
        seat = {p.id: i for i, p in enumerate(crew)}
        at = {p.id: self.where(p) for p in crew}
        flown = {p.id: 0.0 for p in crew}                   # LY so far: the next trip goes to whoever has least
        plan, first = Plan("bulk"), True
        all_jobs: dict = {}
        for stop in order:
            shares = stop.shares()
            for ref, m3 in shares.items():
                all_jobs[ref] = all_jobs.get(ref, 0.0) + m3
            remaining = stop.m3
            while remaining > 1e-6:
                turn = sorted(crew, key=lambda p: (round(flown[p.id], 3), seat[p.id]))
                loads = self._wave(remaining, len(crew), turn)
                if not loads:
                    raise PlanError("No hull can carry this.")
                carried = sum(loads.values())
                jobs = {ref: m3 * carried / stop.m3 for ref, m3 in shares.items()}
                # The first trip takes the whole crew out: a hull with nothing to load yet flies along empty.
                flying = {p.id: loads.get(p.id, 0.0) for p in crew} if first else loads
                approach, haul = [], []
                for pid, m3 in flying.items():
                    p = by[pid]
                    approach.append(self.leg(p, at[pid], stop.system_id, purpose="approach"))
                    haul.append(self.leg(p, stop.system_id, hub_id, m3=m3,
                                         jobs={ref: v * m3 / carried for ref, v in jobs.items()} if m3 else None))
                    at[pid] = hub_id
                if not first and stop.system_id == self.home_id:    # done here: home with the hull going back for more
                    for pid in leave:
                        if pid in by and pid not in flying:
                            approach.append(self.leg(by[pid], at[pid], self.home_id, purpose="home"))
                            at[pid] = self.home_id
                approach = [leg for leg in approach if leg is not None]
                haul = [leg for leg in haul if leg is not None]
                for leg in approach + haul:
                    flown[leg.pilot_id] += leg.ly
                plan.legs += approach + haul
                plan.steps += self._jump_steps(approach, first)
                plan.steps.append(self._load_step(stop.system_id, loads))
                plan.steps += self._jump_steps(haul)
                plan.steps.append(self._load_step(hub_id, loads, unload=True))
                self._share(plan, approach + haul, jobs)
                plan.loads += len(loads)
                remaining -= carried
                first = False
        going = crew if return_home else [p for p in crew if p.id in leave]
        if going:
            home = [leg for leg in (self.leg(p, at[p.id], self.home_id, purpose="home") for p in going)
                    if leg is not None]
            plan.legs += home
            plan.steps += self._jump_steps(home)
            self._share(plan, home, all_jobs)
        return self._finish(plan)

    def homecoming(self, away: list[Pilot], jobs: dict) -> Plan:
        """Hulls a run left somewhere, flown home: together where they are together. `jobs`
        carry the fuel."""
        plan = Plan("bulk")
        self.fleet = min(away, key=lambda p: p.range_ly)
        self.cynos = {self.home_id} | {self.where(p) for p in away}
        try:
            plan.legs = [leg for leg in (self.leg(p, self.where(p), self.home_id, purpose="home") for p in away)
                         if leg is not None]
        finally:
            self.fleet, self.cynos = None, None
        plan.steps = self._jump_steps(plan.legs)
        self._share(plan, plan.legs, jobs)
        return self._finish(plan)

    def retime(self, legs: list[Leg], steps: list[dict]) -> Plan:
        """A run made of several plans, timed as one: a hull's timers carry over from one part
        to the next. Rewrites the steps' waits, holds, numbers and running totals. The pilots
        must carry the fatigue they started the run with."""
        for st in steps:
            st.pop("holds", None)
        return self._finish(Plan("bulk", legs=legs, steps=steps))

    # -- two-way shuttle

    def shuttle(self, a_id: int, out: Stop, b_id: int, back: Stop, *, hulls: int | str = "auto",
                return_home: bool = True) -> Plan:
        """Two bulk loads running opposite ways between the same two systems (out: picked up at
        A for B; back: picked up at B for A), flown as one shuttle: every round trip carries a
        load out and, while there is one, a load back. Two fits are tried and the cheaper
        kept (fewer cyno lights first, then fuel):

        * economizers carried, as on any bulk job (refit to expanders when loaded, back to
          economizers for an empty leg), the hold less the room they take;
        * economizers left at home, every leg fully expanded: a bigger hold, so maybe fewer
          trips, but an empty leg burns at the expanded rate. Only when the crew starts at
          home, home is one of the two systems and the run ends there.
        """
        if out.m3 <= 1e-6 or back.m3 <= 1e-6:
            raise PlanError("A shuttle needs a load each way.")
        limit = len(self.pilots) if hulls == "auto" else max(1, min(int(hulls), len(self.pilots)))
        crew = self._crew([Stop(out.system_id, max(out.m3, back.m3))], limit)   # sized for the bigger direction
        self.fleet = min(crew, key=lambda p: p.range_ly)
        self.cynos = {self.home_id, a_id, b_id} | {self.where(p) for p in crew}
        try:
            # Either end first: hulls already sitting at B start with B's load, not an empty jump to A.
            ways = ((a_id, out, b_id, back), (b_id, back, a_id, out))
            options = [self._shuttle(*w, crew, return_home, bare=False) for w in ways]
            at_home = all(self.where(p) == self.home_id for p in crew)
            if return_home and at_home and self.home_id in (a_id, b_id):
                options += [self._shuttle(*w, crew, return_home, bare=True) for w in ways]
            return min(options, key=lambda pl: (pl.cyno_lights, round(pl.isk, 2)))
        finally:
            self.fleet, self.cynos = None, None

    def _shuttle(self, a_id: int, out: Stop, b_id: int, back: Stop, crew: list[Pilot],
                 return_home: bool, *, bare: bool) -> Plan:
        by = {p.id: p for p in crew}
        at = {p.id: self.where(p) for p in crew}
        cap = {p.id: (p.bare_hold if bare else p.hold) for p in crew}
        left = {"out": out.m3, "back": back.m3}
        shares = {"out": out.shares(), "back": back.shares()}
        plan, first = Plan("bulk"), True
        plan.notes.append("Two-way shuttle: " + ("economizers left at home, fully expanded both ways"
                                                 if bare else "economizers carried"))

        def take(side: str) -> dict[int, float]:
            """This trip's loads for one direction, hull by hull, as full as they go."""
            loads, rest = {}, left[side]
            for p in crew:
                m3 = min(cap[p.id], rest)
                if m3 > 1e-6:
                    loads[p.id] = m3
                    rest -= m3
            return loads

        def fly(frm: int, to: int, loads: dict[int, float], side: str, purpose: str, crew_now: list[Pilot]) -> None:
            nonlocal first
            carried = sum(loads.values())
            jobs = {ref: m3 * carried / (out.m3 if side == "out" else back.m3) for ref, m3 in shares[side].items()}
            legs, approach = [], []
            for p in crew_now:
                if at[p.id] != frm:                     # get to the pickup first: together, one cyno
                    leg = self.leg(p, at[p.id], frm, purpose="approach", bare=bare)
                    if leg is not None:
                        approach.append(leg)
                    at[p.id] = frm
            if approach:
                plan.legs += approach
                plan.steps += self._jump_steps(approach, first)
                first = False
            if loads:
                step = self._load_step(frm, loads, bare=bare)
                if bare and first:
                    step["badges"].append(BADGE_LEAVE_ECON)
                plan.steps.append(step)
            for p in crew_now:
                m3 = loads.get(p.id, 0.0)
                leg = self.leg(p, frm, to, m3=m3, purpose=purpose if m3 else "approach", bare=bare,
                               jobs={ref: v * m3 / carried for ref, v in jobs.items()} if m3 else None)
                if leg is not None:
                    legs.append(leg)
                at[p.id] = to
            plan.legs += legs
            plan.steps += self._jump_steps(legs, first and not loads)
            first = False
            if loads:
                plan.steps.append(self._load_step(to, loads, unload=True, bare=bare))
                plan.loads += len(loads)
                left[side] -= carried

        while left["out"] > 1e-6 or left["back"] > 1e-6:
            # Out: the hulls with a load, and any more the next return needs to fetch.
            o = take("out") if left["out"] > 1e-6 else {}
            need = set(o) | set(take("back") if left["back"] > 1e-6 else {})
            fly(a_id, b_id, o, "out", "haul", [p for p in crew if p.id in need])
            if left["out"] <= 1e-6 and left["back"] <= 1e-6:
                break
            # Back: every hull over there comes back together (one cyno), loaded or not.
            bk = take("back") if left["back"] > 1e-6 else {}
            fly(b_id, a_id, bk, "back", "haul", [p for p in crew if at[p.id] == b_id])
        if return_home:
            home = [leg for leg in (self.leg(p, at[p.id], self.home_id, purpose="home", bare=bare) for p in crew)
                    if leg is not None]
            plan.legs += home
            plan.steps += self._jump_steps(home)
        if bare:
            last = next((st for st in reversed(plan.steps) if st["kind"] in ("unload", "load")), None)
            if last is not None:
                last["badges"].append(BADGE_REFIT_ECON)
        plan.bare = bare
        settle_refits(plan)
        return self._finish(plan)


def settle_refits(plan: Plan) -> None:
    """Refits only when the fit really changes. A hull delivering and then loading again in the
    same system keeps its expanders (no economizers in between, no ORE refit after); one that
    flies on empty refits economizers, and the badge names it when not the whole group does.
    A load step lists only the hulls that need more expanders than they carry; a smaller load
    keeps the fit already on board rather than refit twice. Hulls start on economizers
    (with them left at home they're expanded throughout, so nothing changes)."""
    if plan.bare:
        return
    steps = plan.steps
    fitted: dict[str, int] = {}
    for i, st in enumerate(steps):
        if st["kind"] == "load":
            ex = dict(st.setdefault("fit_need", dict(st.get("expanders") or {})))   # kept, so settling twice is safe
            for name in st["m3"]:
                ex.setdefault(name, 0)
            change = {n: k for n, k in ex.items() if k > fitted.get(n, 0)}     # more room needed: refit up
            for n, k in ex.items():                                                # less: the fit on board will do
                fitted[n] = max(k, fitted.get(n, 0))
            st["expanders"] = change
            st["badges"] = [b for b in st.get("badges", []) if b != BADGE_ORE] + ([BADGE_ORE] if change else [])
        elif st["kind"] == "unload":
            empty = []
            for name in st["m3"]:
                nxt = next((x for x in steps[i + 1:] if name in (x.get("pilots") or ()) or name in (x.get("m3") or {})), None)
                if not (nxt is not None and nxt["kind"] == "load" and nxt.get("system_id") == st.get("system_id")):
                    empty.append(name)                     # flies on empty (or the run ends): economizers
                    fitted[name] = 0
            st["badges"] = [b for b in st.get("badges", []) if b != BADGE_ECON] + ([BADGE_ECON] if empty else [])
            st["econ"] = empty if len(empty) < len(st["m3"]) else []


# ------------------------------------------------------------------ straight-line check

def trip_ly(plan: Plan) -> float:
    """Light years flown by every hull (for the tests and the Ledger)."""
    return math.fsum(leg.ly for leg in plan.legs)
