"""Bulk-job planning: one continuous tour for the jump-freighter fleet.

How a job is flown (as you fly it):
  - Every JF starts at the home hub (AC2E-3) with 0 jump fatigue.
  - A sortie: jump (empty, all economizers) to the nearest pickup with cargo left, load
    the most that pickup has (as many JFs as that takes; the rest wait where they are, so
    they burn no fuel or fatigue), jump loaded to the destination hub, unload.
  - The next sortie starts from where the fleet is (the destination), at the pickup with
    the fewest jumps (then least LY) from there, and so on until the job is done.
  - Then every JF that isn't home jumps home to AC2E-3, empty.
  - A JF with room to spare after its main pickup tops up at another pickup when that
    costs fewer jumps than coming back for it.
  - Economizers whenever a JF is empty or its load fits the bare hull; ORE expanders only
    as many as what's aboard needs, refitted at the pickup where the load outgrows the
    hull (swapped-out modules ride in the hold). A sortie's pickups are visited lightest
    first when that costs no extra jumps, so more of the flying is done on economizers. When a load needs more
    than one JF, the split with the least fuel is picked (e.g. one full, one light).
  - Routes: fewest jumps, then fewest LY, through cyno-able systems (no high-sec, Pochven
    or w-space landings), within the shortest-ranged JF's range.
Jump fatigue per jump (CCP's rules; JFs count 10% of the distance): fatigue becomes
max(10 x (1 + LY), fatigue x (1 + LY)) minutes, capped at 5 h; the jump cooldown is
max(1 + LY, fatigue before / 10) minutes, capped at 30. Fatigue counts down in real time.
Docking, loading and refitting are assumed to take STOP_MIN minutes, and each JF jumps
again as soon as its cooldown ends (cynos already in place).
"""
import hashlib
import itertools
import json
import math
from dataclasses import dataclass, field
from typing import Callable

from app.services.jump import (BONUS_DEFAULTS, LOW_SLOTS, Profile, economizer_factor,
                               fuel_for)

PLAN_VERSION = 2
MODES = {"convoy": "Fewest cyno moves", "fuel": "Least fuel"}
DEFAULT_MODE = "convoy"
MAX_STOPS = 3            # pickups one JF loads at in a sortie
SCRAP_M3 = 1000          # don't split a stack into a top-off smaller than this
MIN_TOPUP = 5000         # don't detour for less free space than this
STOP_MIN = 5.0           # minutes to dock, load or unload, refit and undock
JF_FATIGUE = 0.1         # JFs: 90% less effective distance for fatigue
FATIGUE_CAP = 300.0      # minutes (5 hours)
COOLDOWN_CAP = 30.0


@dataclass
class Cargo:
    type_id: int
    name: str
    qty: int
    unit_m3: float
    unit_value: float = 0.0

    @property
    def m3(self) -> float:
        return self.qty * self.unit_m3


@dataclass
class PickupCargo:
    system_id: int
    system: str
    location_id: int | None
    location: str
    items: list[Cargo] = field(default_factory=list)

    @property
    def m3(self) -> float:
        return sum(c.m3 for c in self.items)


@dataclass
class Hop:
    """A route between two systems: the systems jumped to (names, ids, security) and the
    LY of each jump. landing: a high-sec end is reached by gates from the last system."""
    jumps: int
    ly: list[float]
    mids: list[str]
    ids: list[int] = field(default_factory=list)       # every system jumped to, in order
    names: list[str] = field(default_factory=list)
    sec: list[float] = field(default_factory=list)
    landing: str | None = None
    gates: int | None = None

    @property
    def total_ly(self) -> float:
        return sum(self.ly)


RouteFn = Callable[[int, int], "Hop | None"]


def _load_from(p: PickupCargo, free: float) -> list[dict]:
    """Take what fits from a pickup: bulky-per-unit first, kept whole where possible;
    finer stacks split to fill, but never a scrap that doesn't finish the stack."""
    taken = []
    for c in sorted(p.items, key=lambda c: (-c.unit_m3, -c.m3)):
        if c.qty <= 0 or free <= 0:
            continue
        if c.unit_m3 <= 0:
            n = c.qty
        else:
            n = min(c.qty, int((free + 1e-6) // c.unit_m3))
            if n <= 0 or (n < c.qty and n * c.unit_m3 < SCRAP_M3):
                continue
        c.qty -= n
        free -= n * c.unit_m3
        taken.append({"type_id": c.type_id, "name": c.name, "qty": n,
                      "m3": round(n * c.unit_m3, 2), "value": round(n * c.unit_value, 2)})
    p.items = [c for c in p.items if c.qty > 0]
    return taken


# ------------------------------------------------------------------ fits and fatigue

@dataclass
class Fit:
    ore: int                  # ORE expanders fitted
    econ: int                 # economizers fitted
    carried: int              # economizers riding in the hold (to refit when empty)
    cap: float                # m3 you can load
    per_ly: float             # isotopes per LY

    @property
    def label(self) -> str:
        if not self.ore:
            return f"{self.econ} economizers"
        bits = [f"{self.ore} ORE expander{'s' if self.ore != 1 else ''}"]
        if self.econ:
            bits.append(f"{self.econ} economizer{'s' if self.econ != 1 else ''}")
        return " + ".join(bits)


def _hulls(p: Profile) -> tuple[float, float]:
    """Cargo and isotopes/LY of the bare hull (after skills, before modules); worked back
    from your numbers when you overrode them on Pilots & ships."""
    b = p.bonus or BONUS_DEFAULTS
    cargo = p.hull_cargo
    if not cargo or "cargo_m3" in p.overridden:
        cargo = p.cargo_m3 / ((1 + b["ore_expander_cargo"]) ** p.ore
                              * (1 + b["t2_expander_cargo"]) ** p.t2)
    fuel = p.hull_fuel
    if not fuel or "fuel_per_ly" in p.overridden:
        fuel = p.fuel_per_ly / economizer_factor(b["economizer_fuel"], p.economizers)
    return cargo, fuel


def fits(p: Profile) -> list[Fit]:
    """Loaded fits from 0 to 3 ORE expanders, the other lows economizers."""
    b = p.bonus or BONUS_DEFAULTS
    cargo, fuel = _hulls(p)
    vol = b.get("economizer_volume", BONUS_DEFAULTS["economizer_volume"])
    out = []
    for k in range(LOW_SLOTS + 1):
        cap = cargo * (1 + b["ore_expander_cargo"]) ** k - k * vol
        out.append(Fit(k, LOW_SLOTS - k, k, max(0.0, cap),
                       fuel * economizer_factor(b["economizer_fuel"], LOW_SLOTS - k)))
    return out


def empty_fit(p: Profile) -> Fit:
    return fits(p)[0]


def smallest_fit(p: Profile, m3: float) -> Fit:
    opts = fits(p)
    return next((f for f in opts if f.cap + 1e-6 >= m3), opts[-1])


def best_split(profiles: list[Profile], m3: float) -> list[Fit]:
    """The fits (one per JF) that carry m3 with the least fuel per LY between them."""
    best = None
    for combo in itertools.product(*(fits(p) for p in profiles)):
        if sum(f.cap for f in combo) + 1e-6 < m3:
            continue
        key = (round(sum(f.per_ly for f in combo), 6), sum(f.ore for f in combo))
        if best is None or key < best[0]:
            best = (key, list(combo))
    return best[1] if best else [fits(p)[-1] for p in profiles]


def leg_fits(p: Profile, loads: list[float]) -> list[Fit]:
    """The fit for each leg of a run of pickups: empty to the first (all economizers),
    then after each pickup only as many ORE expanders as what's aboard needs. A light
    first pickup flies on to the next with economizers; the JF refits ORE expanders at
    the pickup where the load outgrows the bare hull."""
    out, aboard = [empty_fit(p)], 0.0
    for m3 in loads:
        aboard += m3
        out.append(smallest_fit(p, aboard) if aboard > 0 else empty_fit(p))
    return out


def order_stops(start_id: int, stops: list["PickupCargo"], loads: dict[int, list[float]],
                profiles: dict[int, Profile], dest_id: int, route: "RouteFn") -> list[int]:
    """The order to visit a sortie's pickups in: fewest jumps, then least fuel with each
    JF's fit following what it carries (so light pickups tend to come first)."""
    n = len(stops)
    if n <= 1:
        return list(range(n))
    best = None
    for perm in itertools.permutations(range(n)):
        seq = [start_id] + [stops[i].system_id for i in perm] + [dest_id]
        hops = [route(a, b) for a, b in zip(seq, seq[1:])]
        if any(h is None for h in hops):
            continue
        fuel = 0.0
        for jid, ld in loads.items():
            fl = leg_fits(profiles[jid], [ld[i] for i in perm])
            fuel += sum(h.total_ly * f.per_ly for h, f in zip(hops, fl))
        key = (sum(h.jumps for h in hops), round(fuel, 3), perm)
        if best is None or key < best:
            best = key
    return list(best[2]) if best else list(range(n))


def jump_fatigue(fatigue: float, ly: float) -> tuple[float, float]:
    """(cooldown, fatigue after) in minutes for a JF jump of `ly` with `fatigue` now."""
    eff = 1 + ly * JF_FATIGUE
    cooldown = min(COOLDOWN_CAP, max(eff, fatigue / 10))
    return cooldown, min(FATIGUE_CAP, max(10 * eff, fatigue * eff))


@dataclass
class JF:
    profile: Profile
    pos_id: int
    pos: str
    fatigue: float = 0.0      # at last_t
    last_t: float = 0.0       # minutes since the job started: last jump
    ready_t: float = 0.0      # cooldown over
    free_t: float = 0.0       # done with what it's doing

    @property
    def id(self) -> int:
        return self.profile.character_id

    def fatigue_at(self, t: float) -> float:
        return max(0.0, self.fatigue - max(0.0, t - self.last_t))

    def state(self) -> dict:
        return {"pos_id": self.pos_id, "pos": self.pos, "fatigue": round(self.fatigue, 2),
                "last_t": round(self.last_t, 2), "ready_t": round(self.ready_t, 2),
                "free_t": round(self.free_t, 2)}


# ------------------------------------------------------------------ the tour

class _Sortie:
    """Builds one sortie's steps per JF (jumps, loads, unloads) with times and fatigue."""

    def __init__(self, n: int, route: RouteFn, base: tuple[int, str], cynos: set[int]):
        self.n, self.route, self.base, self.cynos = n, route, base, cynos
        self.jfs: dict[int, dict] = {}
        self.landed: set[int] = set()

    def _row(self, jf: JF) -> dict:
        if jf.id not in self.jfs:
            p = jf.profile
            self.jfs[jf.id] = {"pilot_id": jf.id, "pilot": p.name, "ship": p.ship_name or "",
                               "fuel_type": p.fuel_type, "fuel_name": p.fuel_name,
                               "steps": [], "fuel": 0, "jumps": 0, "ly": 0.0,
                               "m3": 0.0, "value": 0.0, "stops": []}
        return self.jfs[jf.id]

    def _sid(self, jf: JF) -> str:
        return f"s{self.n}:{jf.id}:{len(self._row(jf)['steps'])}"

    def _jump(self, jf: JF, hop: Hop, i: int, t: float, fit: Fit, loaded: bool,
              end_role: str, to_id: int, to: str) -> None:
        row = self._row(jf)
        ly = hop.ly[i]
        cooldown, after = jump_fatigue(jf.fatigue_at(t), ly)
        last = i == len(hop.ly) - 1
        sys_id = hop.ids[i] if i < len(hop.ids) else (to_id if last else 0)
        name = hop.names[i] if i < len(hop.names) else (to if last else hop.mids[i])
        role = (end_role if last and not hop.landing else "landing" if last else f"mid {i + 1}")
        fuel = fuel_for(ly, fit.per_ly)
        row["steps"].append({
            "id": self._sid(jf), "kind": "jump", "frm": jf.pos, "frm_id": jf.pos_id,
            "to": name, "to_id": sys_id, "role": role, "ly": round(ly, 4), "fuel": fuel,
            "loaded": loaded, "fit": fit.label, "ore": fit.ore, "econ": fit.econ,
            "sec": round(hop.sec[i], 1) if i < len(hop.sec) else None,
            "t": round(t, 2), "fatigue": round(after, 1), "cooldown": round(cooldown, 1),
            "my_cyno": sys_id in self.cynos})
        row["fuel"] += fuel
        row["jumps"] += 1
        row["ly"] = round(row["ly"] + ly, 4)
        jf.fatigue, jf.last_t, jf.ready_t = after, t, t + cooldown
        jf.pos_id, jf.pos = sys_id, name
        self.landed.add(sys_id)

    def _gates(self, jf: JF, hop: Hop, t: float, to_id: int, to: str) -> float:
        self._row(jf)["steps"].append({"id": self._sid(jf), "kind": "gates", "frm": hop.landing,
                                       "frm_id": jf.pos_id, "to": to, "to_id": to_id,
                                       "gates": hop.gates, "t": round(t, 2)})
        jf.pos_id, jf.pos = to_id, to
        return t + (hop.gates or 1) * 1.0

    def _hop(self, a: int, b: int, prefer: set[int] | None) -> Hop | None:
        return self.route(a, b, prefer) if prefer is not None else self.route(a, b)

    def fly(self, jf: JF, to_id: int, to: str, fit: Fit, loaded: bool, end_role: str,
            prefer: set[int] | None = None) -> bool:
        """Jump jf from where it is to `to`, one step per jump. False if no route."""
        if jf.pos_id == to_id:
            return True
        hop = self._hop(jf.pos_id, to_id, prefer)
        if hop is None:
            return False
        t = max(jf.free_t, jf.ready_t)
        for i in range(len(hop.ly)):
            t = max(t, jf.ready_t)
            self._jump(jf, hop, i, t, fit, loaded, end_role, to_id, to)
        if hop.landing:
            t = self._gates(jf, hop, t, to_id, to)
        jf.free_t = t
        return True

    def convoy(self, members: list[tuple[JF, Fit]], to_id: int, to: str, loaded: "bool | dict",
               end_role: str, prefer: set[int] | None = None) -> bool:
        """Jump several JFs together, in lockstep: one cyno per jump for all of them.
        loaded: one flag for all, or {jf id: flag} when some carry cargo and some don't."""
        aboard = (lambda j: bool(loaded.get(j.id))) if isinstance(loaded, dict) else (lambda j: loaded)
        lead = members[0][0]
        ok = True
        for j, fit in members[1:]:                 # catch up with the lead first (rare)
            if j.pos_id != lead.pos_id:
                ok = self.fly(j, lead.pos_id, lead.pos, fit, aboard(j), "mid", prefer) and ok
        if lead.pos_id == to_id:
            return ok
        hop = self._hop(lead.pos_id, to_id, prefer)
        if hop is None:
            return False
        t = max(max(j.free_t, j.ready_t) for j, _ in members)
        for i in range(len(hop.ly)):
            t = max(t, max(j.ready_t for j, _ in members))
            for j, fit in members:
                self._jump(j, hop, i, t, fit, aboard(j), end_role, to_id, to)
        if hop.landing:
            t = max(self._gates(j, hop, t, to_id, to) for j, _ in members)
        for j, _ in members:
            j.free_t = t
        return ok

    def stop(self, jf: JF, kind: str, **info) -> None:
        row = self._row(jf)
        t = jf.free_t
        row["steps"].append({"id": self._sid(jf), "kind": kind, "at": jf.pos, "at_id": jf.pos_id,
                             "t": round(t, 2), **info})
        jf.free_t = t + STOP_MIN

    def result(self, kind: str, **extra) -> dict:
        rows = list(self.jfs.values())
        return {"n": self.n, "id": f"s{self.n}", "kind": kind, "jfs": rows,
                "fuel": sum(r["fuel"] for r in rows), "jumps": sum(r["jumps"] for r in rows),
                "m3": round(sum(r["m3"] for r in rows), 2),
                "value": round(sum(r["value"] for r in rows), 2), **extra}


def _merge(items: list[dict]) -> list[dict]:
    """One line per item type, even when it came from several contracts."""
    merged: dict[int, dict] = {}
    for i in items:
        m = merged.setdefault(i["type_id"], dict(i, qty=0, m3=0.0, value=0.0))
        m["qty"] += i["qty"]
        m["m3"] = round(m["m3"] + i["m3"], 2)
        m["value"] = round(m["value"] + i["value"], 2)
    return sorted(merged.values(), key=lambda i: -i["m3"])


def plan(pickups: list[PickupCargo], profiles: list[Profile], base: tuple[int, str],
         dest: tuple[int, str], route: RouteFn, state: dict | None = None,
         first_sortie: int = 1, cynos: set[int] = frozenset(), max_sorties: int = 400,
         mode: str = "fuel", finish: "str | tuple[int, str] | None" = None) -> dict:
    """Plan the tour for the remaining cargo. Mutates `pickups` (cargo gets taken).
    state: where each JF is (and its fatigue, clock) after sorties already flown.
    finish: None = everyone flies home to base at the end; "stay" = stop at the drop-off
    (the leg home is still worked out, as an extra the user can add); (id, name) = end
    the tour in that system instead. out["home_leg"] holds the last leg's own cost."""
    base_id, base_name = base
    dest_id, dest_name = dest
    mode = mode if mode in MODES else "fuel"
    out = {"version": PLAN_VERSION, "mode": mode, "base": base_name, "base_id": base_id, "dest": dest_name,
           "dest_id": dest_id, "sorties": [], "too_big": [], "unreachable": []}
    state = state or {}
    fleet = []
    for p in profiles:
        st = state.get(str(p.character_id)) or state.get(p.character_id) or {}
        fleet.append(JF(p, st.get("pos_id", base_id), st.get("pos", base_name),
                        st.get("fatigue", 0.0), st.get("last_t", 0.0), st.get("ready_t", 0.0),
                        st.get("free_t", 0.0)))
    fleet = [j for j in fleet if fits(j.profile)[-1].cap > 0]
    if not fleet:
        return out
    out["start"] = ", ".join(dict.fromkeys(j.pos for j in fleet))

    reachable = []
    for p in pickups:
        if route(base_id, p.system_id) is None or route(p.system_id, dest_id) is None:
            out["unreachable"].append(p.system)
        else:
            reachable.append(p)
    biggest = max(fits(j.profile)[-1].cap for j in fleet)
    for p in reachable:
        for c in list(p.items):
            if c.unit_m3 > biggest:
                out["too_big"].append(f"{c.name} at {p.system}")
                p.items.remove(c)

    def jumps(a: int, b: int) -> tuple[int, float]:
        h = route(a, b)
        return (h.jumps, h.total_ly) if h else (10 ** 6, 0.0)

    clock = max((j.free_t for j in fleet), default=0.0)
    n = first_sortie - 1
    if mode == "convoy":
        n, clock = _convoy(out, fleet, reachable, route, base, dest, cynos, clock, n,
                           jumps, max_sorties)
    while mode == "fuel" and any(p.items for p in reachable) and n < first_sortie - 1 + max_sorties:
        n += 1
        left = [p for p in reachable if p.items]
        # Nearest pickup to the fleet (any JF), fewest jumps then LY; bigger first on ties.
        target = min(left, key=lambda p: (min(jumps(j.pos_id, p.system_id) for j in fleet), -p.m3))
        order = sorted(fleet, key=lambda j: (jumps(j.pos_id, target.system_id),
                                             -fits(j.profile)[-1].cap))
        chosen, room = [], 0.0
        for j in order:
            chosen.append(j)
            room += fits(j.profile)[-1].cap
            if room + 1e-6 >= target.m3:
                break
        chosen.sort(key=lambda j: -fits(j.profile)[-1].cap)
        need = target.m3
        if room + 1e-6 >= need:
            split = best_split([j.profile for j in chosen], need)
            pairs = sorted(zip(chosen, split), key=lambda x: -x[1].cap)
        else:
            pairs = [(j, fits(j.profile)[-1]) for j in chosen]
        sortie = _Sortie(n, route, base, cynos)
        for j in chosen:
            j.free_t = max(j.free_t, clock)
        for idx, (j, fit) in enumerate(pairs):
            last = idx == len(pairs) - 1
            cap = fits(j.profile)[-1].cap if last else fit.cap
            stops = [(target, _load_from(target, cap))]
            used = sum(i["m3"] for i in stops[0][1])
            # Top up the last JF from other pickups while it saves jumps.
            while last and cap - used >= MIN_TOPUP and len(stops) < MAX_STOPS:
                here = stops[-1][0].system_id
                base_j = jumps(here, dest_id)[0]
                cands = []
                for q in reachable:
                    if not q.items or any(q is s for s, _ in stops):
                        continue
                    extra = jumps(here, q.system_id)[0] + jumps(q.system_id, dest_id)[0] - base_j
                    alone = jumps(dest_id, q.system_id)[0] + jumps(q.system_id, dest_id)[0]
                    if extra < alone:
                        cands.append((extra, jumps(here, q.system_id)[1], -q.m3, q))
                if not cands:
                    break
                cands.sort(key=lambda c: c[:3])
                got = _load_from(cands[0][3], cap - used)
                if not got:
                    break
                stops.append((cands[0][3], got))
                used += sum(i["m3"] for i in got)
            if used <= 0:
                continue
            m3s = [sum(i["m3"] for i in got) for _s, got in stops]
            order = order_stops(j.pos_id, [x for x, _g in stops], {j.id: m3s}, {j.id: j.profile},
                                dest_id, route)
            stops = [stops[i] for i in order]
            legs = leg_fits(j.profile, [m3s[i] for i in order])
            fit = legs[-1]
            row = sortie._row(j)
            ok = True
            for si, (stop, got) in enumerate(stops):
                ok = ok and sortie.fly(j, stop.system_id, stop.system, legs[si], si > 0, "pickup")
                items = _merge(got)
                m3 = round(sum(i["m3"] for i in items), 2)
                value = round(sum(i["value"] for i in items), 2)
                after = legs[si + 1]
                sortie.stop(j, "load", location=stop.location, location_id=stop.location_id,
                            m3=m3, value=value, items=items,
                            refit=after.label if after.ore != legs[si].ore else None,
                            ore=after.ore, econ=after.econ, carried=after.carried)
                row["stops"].append(stop.system)
                row["m3"] = round(row["m3"] + m3, 2)
                row["value"] = round(row["value"] + value, 2)
            row["fit"], row["capacity"] = fit.label, round(fit.cap)
            ok = ok and sortie.fly(j, dest_id, dest_name, fit, True, "destination")
            sortie.stop(j, "unload", m3=row["m3"], refit=empty_fit(j.profile).label
                        if fit.ore and (dest_id != base_id or any(p.items for p in reachable)) else None)
            if not ok:
                row["error"] = "no route"
        if not sortie.jfs:
            break
        clock = max(j.free_t for j in chosen)
        out["sorties"].append(sortie.result(
            "haul", pickup=target.system, pickup_id=target.system_id,
            location=target.location, start=round(min(s["t"] for r in sortie.jfs.values()
                                                       for s in r["steps"]), 2),
            end=round(clock, 2), state={str(j.id): j.state() for j in fleet}))

    # Everyone home (or to the chosen finish; with "stay", only priced as an option).
    stay = finish == "stay"
    fin_id, fin_name = finish if isinstance(finish, tuple) else (base_id, base_name)
    out["finish"] = dest_name if stay else fin_name
    out["finish_mode"] = "stay" if stay else ("home" if fin_id == base_id else "custom")
    away = [j for j in fleet if j.pos_id != fin_id]
    if away and out["sorties"]:
        n += 1
        sortie = _Sortie(n, route, base, cynos)
        for j in away:
            j.free_t = max(j.free_t, clock)
        if mode == "convoy":
            together: dict[int, list[JF]] = {}
            for j in away:
                together.setdefault(j.pos_id, []).append(j)
            for group in together.values():
                sortie.convoy([(j, empty_fit(j.profile)) for j in group], fin_id, fin_name,
                              False, "home", set(cynos) | {base_id, dest_id, fin_id})
        else:
            for j in away:
                sortie.fly(j, fin_id, fin_name, empty_fit(j.profile), False, "home")
        before = clock
        clock = max(j.free_t for j in away)
        last = sortie.result("home", start=round(min(
            (s["t"] for r in sortie.jfs.values() for s in r["steps"]), default=clock), 2),
            end=round(clock, 2), state={str(j.id): j.state() for j in fleet})
        lt = _totals([last])
        out["home_leg"] = {"to": fin_name, "optional": stay, "jumps": lt["jumps"],
                           "fuel_by_type": lt["fuel_by_type"], "minutes": round(clock - before, 2)}
        if not stay:
            out["sorties"].append(last)
    out["totals"] = _totals(out["sorties"])
    return out


def _convoy(out: dict, fleet: list[JF], reachable: list[PickupCargo], route: RouteFn,
            base: tuple[int, str], dest: tuple[int, str], cynos: set[int], clock: float,
            n: int, jumps, max_sorties: int) -> tuple[int, float]:
    """Convoy sorties: the JFs fly together (one cyno per jump for all of them) to the
    pickup with the most cargo, top up at nearby pickups while there's room, and deliver
    together. Routes reuse systems that already had a cyno whenever that costs at most
    one extra jump, so the cyno alts move as little as possible."""
    base_id, _base_name = base
    dest_id, dest_name = dest
    used = set(cynos) | {dest_id, base_id} | {p.system_id for p in reachable}
    full = {j.id: fits(j.profile)[-1].cap for j in fleet}
    start = n
    while any(p.items for p in reachable) and n < start + max_sorties:
        n += 1
        left = [p for p in reachable if p.items]
        total = sum(p.m3 for p in left)
        chosen, room = [], 0.0
        for j in sorted(fleet, key=lambda j: -full[j.id]):     # only as many as the rest needs
            chosen.append(j)
            room += full[j.id]
            if room + 1e-6 >= total:
                break
        lead = chosen[0]
        target = max(left, key=lambda p: (round(p.m3), -jumps(lead.pos_id, p.system_id)[0]))
        free = {j.id: full[j.id] for j in chosen}
        loads: dict[int, list] = {j.id: [] for j in chosen}

        def take(p: PickupCargo) -> float:
            got_m3 = 0.0
            for j in chosen:
                if free[j.id] < SCRAP_M3 or not p.items:
                    continue
                got = _load_from(p, free[j.id])
                if got:
                    m3 = sum(i["m3"] for i in got)
                    free[j.id] -= m3
                    got_m3 += m3
                    loads[j.id].append((p, got))
            return got_m3

        stops = [target]
        take(target)
        while sum(free.values()) >= MIN_TOPUP and len(stops) < MAX_STOPS:
            here = stops[-1].system_id
            base_j = jumps(here, dest_id)[0]
            cands = []
            for q in reachable:
                if not q.items or any(q is x for x in stops):
                    continue
                extra = jumps(here, q.system_id)[0] + jumps(q.system_id, dest_id)[0] - base_j
                alone = jumps(dest_id, q.system_id)[0] + jumps(q.system_id, dest_id)[0]
                if extra < alone:
                    cands.append((extra, jumps(here, q.system_id)[1], -q.m3, q))
            if not cands:
                break
            cands.sort(key=lambda c: c[:3])
            if not take(cands[0][3]):
                break
            stops.append(cands[0][3])
        active = [j for j in chosen if loads[j.id]]
        if not active:
            break
        lead_pos = active[0].pos_id
        m3s = {j.id: [sum(i["m3"] for p, got in loads[j.id] if p is st for i in got) for st in stops]
               for j in active}
        order = order_stops(lead_pos, stops, m3s, {j.id: j.profile for j in active}, dest_id, route)
        stops = [stops[i] for i in order]
        legs = {j.id: leg_fits(j.profile, [m3s[j.id][i] for i in order]) for j in active}
        fit = {j.id: legs[j.id][-1] for j in active}
        sortie = _Sortie(n, route, base, cynos)
        for j in active:
            j.free_t = max(j.free_t, clock)
            sortie._row(j)
        ok = True
        aboard = {j.id: 0.0 for j in active}
        for si, stop in enumerate(stops):
            ok = sortie.convoy([(j, legs[j.id][si]) for j in active], stop.system_id, stop.system,
                               {j.id: aboard[j.id] > 0 for j in active}, "pickup", used) and ok
            t = max(j.free_t for j in active)
            for j in active:
                j.free_t = t
                row = sortie._row(j)
                got = [i for p, items in loads[j.id] if p is stop for i in items]
                if got:
                    before, after = legs[j.id][si], legs[j.id][si + 1]
                    items = _merge(got)
                    m3 = round(sum(i["m3"] for i in items), 2)
                    value = round(sum(i["value"] for i in items), 2)
                    sortie.stop(j, "load", location=stop.location, location_id=stop.location_id,
                                m3=m3, value=value, items=items,
                                refit=after.label if after.ore != before.ore else None,
                                ore=after.ore, econ=after.econ, carried=after.carried)
                    aboard[j.id] += m3
                    row["stops"].append(stop.system)
                    row["m3"] = round(row["m3"] + m3, 2)
                    row["value"] = round(row["value"] + value, 2)
                row["fit"], row["capacity"] = fit[j.id].label, round(fit[j.id].cap)
        ok = sortie.convoy([(j, fit[j.id]) for j in active], dest_id, dest_name,
                           {j.id: aboard[j.id] > 0 for j in active}, "destination", used) and ok
        more = any(p.items for p in reachable)
        t = max(j.free_t for j in active)
        for j in active:
            j.free_t = t
            sortie.stop(j, "unload", m3=sortie._row(j)["m3"],
                        refit=empty_fit(j.profile).label if fit[j.id].ore and (dest_id != base_id or more) else None)
            if not ok:
                sortie._row(j)["error"] = "no route"
        used |= sortie.landed
        clock = max(j.free_t for j in active)
        out["sorties"].append(sortie.result(
            "haul", pickup=target.system, pickup_id=target.system_id, location=target.location,
            start=round(min(s["t"] for r in sortie.jfs.values() for s in r["steps"]), 2),
            end=round(clock, 2), state={str(j.id): j.state() for j in fleet}))
    return n, clock


def _totals(sorties: list[dict]) -> dict:
    fuel: dict[str, int] = {}
    jumps = 0
    peak = 0.0
    for s in sorties:
        for r in s["jfs"]:
            key = str(r.get("fuel_type") or "")
            fuel[key] = fuel.get(key, 0) + r["fuel"]
            jumps += r["jumps"]
            peak = max(peak, r.get("value", 0))
    hauls = [s for s in sorties if s["kind"] == "haul"]
    return {"sorties": len(hauls), "jumps": jumps,
            "m3": round(sum(s["m3"] for s in hauls), 2),
            "value": round(sum(s["value"] for s in hauls), 2), "fuel_by_type": fuel,
            "peak_value": peak, "minutes": max((s["end"] for s in sorties), default=0),
            "pilots": len({r["pilot_id"] for s in sorties for r in s["jfs"]}),
            **_cyno_counts(sorties)}


def _cyno_counts(sorties: list[dict]) -> dict:
    cy = cyno_plan({"sorties": sorties})
    return {"cyno_lights": len(cy), "cyno_systems": len({c["system_id"] for c in cy}),
            "cyno_moves": sum(1 for a, b in zip(cy, cy[1:]) if a["system_id"] != b["system_id"])}


# ------------------------------------------------------------------ steps, cynos, map

def steps(sortie: dict) -> list[dict]:
    """Every step of a sortie, per JF in order (ids are stable for a saved plan)."""
    return [st for r in sortie["jfs"] for st in r["steps"]]


def all_steps(data: dict) -> list[dict]:
    return [st for s in data.get("sorties", []) for st in steps(s)]


def fleet_moves(data: dict) -> list[dict]:
    """The tour as the fleet flies it, in time order: JFs making the same jump together
    are one move. Each move: one cyno to light (in `to`)."""
    moves: dict[tuple, dict] = {}
    for s in data.get("sorties", []):
        for r in s["jfs"]:
            for st in r["steps"]:
                key = (s["n"], st["kind"], st.get("frm_id", st.get("at_id")),
                       st.get("to_id", st.get("at_id")), round(st["t"], 1))
                m = moves.get(key)
                if m is None:
                    m = moves[key] = dict(st, sortie=s["n"], sortie_kind=s["kind"], pilots=[],
                                          step_ids=[], fuel_total=0, m3_total=0.0)
                m["pilots"].append(r["pilot"])
                if st.get("refit"):
                    m.setdefault("refits", []).append(f"{r['pilot']}: {st['refit']}")
                m["step_ids"].append(st["id"])
                m["fuel_total"] += st.get("fuel", 0)
                m["m3_total"] += st.get("m3", 0) or 0
                m["fatigue"] = max(m.get("fatigue") or 0, st.get("fatigue") or 0)
    for m in moves.values():
        pairs = sorted(zip(m["pilots"], m["step_ids"]))
        m["pilots"], m["step_ids"] = [p for p, _ in pairs], [i for _, i in pairs]
    return sorted(moves.values(), key=lambda m: (m["sortie"], m["t"],
                                                  0 if m["kind"] == "jump" else 1))


def cyno_plan(data: dict, gate_jumps: Callable[[int, int], int | None] | None = None) -> list[dict]:
    """Where a cyno has to be lit, in order, and how far the cyno moves between them."""
    out, prev = [], None
    for m in fleet_moves(data):
        if m["kind"] != "jump":
            continue
        if out and out[-1]["system_id"] == m["to_id"] and out[-1]["sortie"] == m["sortie"]:
            out[-1]["pilots"] = sorted(set(out[-1]["pilots"]) | set(m["pilots"]))
            continue
        gates = gate_jumps(prev, m["to_id"]) if gate_jumps and prev else None
        out.append({"n": len(out) + 1, "system": m["to"], "system_id": m["to_id"],
                    "sec": m.get("sec"), "role": m["role"], "sortie": m["sortie"],
                    "sortie_kind": m["sortie_kind"],
                    "pilots": sorted(set(m["pilots"])), "t": m["t"], "my_cyno": m["my_cyno"],
                    "gates_from_prev": gates, "prev": out[-1]["system"] if out else None})
        prev = m["to_id"]
    return out


def plan_map(db, data: dict) -> tuple[dict | None, list[dict]]:
    """The tour for the Dotlan-style map: one line per fleet leg (empty legs out, loaded
    legs in, the trip home) and the steps to walk through it (jumps and stops)."""
    from sqlalchemy import select

    from app.models import MapSystem
    from app.services.jump import Leg, Route, map_data
    moves = fleet_moves(data)
    ids = {data.get("base_id"), data.get("dest_id")}
    for m in moves:
        ids |= {m.get("frm_id"), m.get("to_id"), m.get("at_id")}
    ids.discard(None)
    if not ids:
        return None, []
    sys = {s.system_id: s for s in db.scalars(select(MapSystem).where(MapSystem.system_id.in_(ids)))}
    legs: list[tuple[str, str, Route]] = []
    out_steps: list[dict] = []
    cur = None
    for m in moves:
        if m["kind"] == "jump":
            a, b = sys.get(m["frm_id"]), sys.get(m["to_id"])
            if a is None or b is None:
                continue
            fit = "loaded" if m["loaded"] else ("home" if m["sortie_kind"] == "home" else "empty")
            key = (m["sortie"], tuple(sorted(m["pilots"])), fit)
            if cur is None or cur[0] != key or cur[1].dest.system_id != a.system_id:
                r = Route(a, b)
                title = f"Sortie {m['sortie']}" if m["sortie_kind"] == "haul" else "Home"
                legs.append((f"{title} · {fit}", fit, r))
                cur = (key, r)
            r = cur[1]
            r.legs.append(Leg(a, b, m["ly"], m["fuel_total"]))
            r.dest = b
            out_steps.append(dict(m, leg=len(legs) - 1, index=len(r.legs) - 1,
                                  from_id=a.system_id, to_id=b.system_id))
        else:
            cur = None
            at = m.get("at_id") or m.get("frm_id")
            out_steps.append(dict(m, stop=True, leg=-1, index=0, from_id=at,
                                  to_id=m.get("to_id") if m["kind"] == "gates" else at))
    payload = map_data(db, legs, data.get("range") or 0)
    if payload is None:
        return None, out_steps
    for leg, (_t, fit, _r) in zip(payload["legs"], legs):
        leg["cls"] = "fit-" + fit
    idx = {n["id"]: i for i, n in enumerate(payload["nodes"])}
    roles = {}
    for s in data.get("sorties", []):
        if s.get("pickup_id") in idx:
            roles[idx[s["pickup_id"]]] = "pickup"
    if data.get("dest_id") in idx:
        roles[idx[data["dest_id"]]] = "end"
    if data.get("base_id") in idx:
        roles[idx[data["base_id"]]] = "start"
    payload["roles"] = {str(k): v for k, v in roles.items()}
    return payload, out_steps


def fingerprint(contract_ids: list[int], dest_id: int | None, pilot_ids: list[int]) -> str:
    raw = json.dumps([PLAN_VERSION, sorted(contract_ids), dest_id, sorted(pilot_ids)])
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def loaded_cargo(sorties: list[dict]) -> dict[tuple[int, int], int]:
    """(system_id, type_id) -> quantity loaded by these sorties."""
    out: dict[tuple[int, int], int] = {}
    for s in sorties:
        for st in steps(s):
            if st["kind"] == "load":
                for i in st.get("items", []):
                    k = (st["at_id"], i["type_id"])
                    out[k] = out.get(k, 0) + i["qty"]
    return out


def ceil_div(a: float, b: float) -> int:
    return math.ceil(a / b) if b else 0


# ------------------------------------------------------------------ from the database

VOLUMES_KEY = "bulk:volumes"


async def fill_unit_volumes(type_ids: set[int]) -> dict[int, float]:
    """Packaged m3 per unit by type id (ESI /universe/types, cached in settings)."""
    from app.db import session_scope
    from app.esi import client as esi
    from app.services.jump import _get_json, _set_json
    with session_scope() as db:
        cache = {int(k): v for k, v in _get_json(db, VOLUMES_KEY, {}).items()}
    for tid in sorted(type_ids - set(cache)):
        try:
            info = await esi.get(f"/universe/types/{tid}")
        except Exception:  # noqa: BLE001 — unknown volume: falls back to the contract's
            continue
        cache[tid] = float(info.get("packaged_volume") or info.get("volume") or 0)
    with session_scope() as db:
        _set_json(db, VOLUMES_KEY, {str(k): v for k, v in cache.items()})
        db.commit()
    return cache


def _route_fn(db, profile):
    """Memoized jumps between two systems for this JF: fewest jumps, then least LY. A
    high-sec end: land in the nearest cyno-able system and take the gates."""
    from app.services.jump import gate_jumps, plan_route
    memo: dict[tuple, Hop | None] = {}

    def route(a: int, b: int, prefer: set[int] | None = None) -> Hop | None:
        if a == b:
            return Hop(0, [], [])
        key = (a, b) if prefer is None else (a, b, frozenset(prefer))
        if key not in memo:
            r = plan_route(db, a, b, profile, prefer=prefer)
            if r.error or (not r.legs and not r.landing):
                memo[key] = None
            else:
                tos = [lg.to for lg in r.legs]
                memo[key] = Hop(len(r.legs), [lg.ly for lg in r.legs],
                                   [s.name for s in tos[:-1]], [s.system_id for s in tos],
                                   [s.name for s in tos], [s.security for s in tos],
                                   r.landing.name if r.landing else None,
                                   gate_jumps(db, r.landing.system_id, b) if r.landing else None)
        return memo[key]
    return route


SKIP_KEY = "bulk:skip:{job_id}"


def skipped(db, job_id: int) -> set[int]:
    """Contracts left out of the plan for now (haul them another day)."""
    from app.models import Setting
    row = db.get(Setting, SKIP_KEY.format(job_id=job_id))
    return set(json.loads(row.value)) if row and row.value else set()


def set_skipped(db, job_id: int, ids: set[int]) -> None:
    from app.models import Setting
    key = SKIP_KEY.format(job_id=job_id)
    row = db.get(Setting, key)
    if not ids:
        if row is not None:
            db.delete(row)
        return
    if row is None:
        db.add(Setting(key=key, value=json.dumps(sorted(ids))))
    else:
        row.value = json.dumps(sorted(ids))


def job_cargo(db, job, volumes: dict[int, float], skip: set[int] = frozenset()) -> list[PickupCargo]:
    """The job's live contracts as cargo per pickup system (minus any left out for now)."""
    return contracts_cargo(db, [c for c in job.live if c.contract_id not in skip], volumes)


def contracts_cargo(db, contracts, volumes: dict[int, float]) -> list[PickupCargo]:
    """Contracts as cargo per pickup system. A type with no known volume takes its share
    of the contract's m3."""
    from app.models import MapSystem
    by_sys: dict[int, PickupCargo] = {}
    for c in contracts:
        loc = c.start_location
        if not loc or not loc.system_id:
            continue
        p = by_sys.get(loc.system_id)
        if p is None:
            ms = db.get(MapSystem, loc.system_id)
            p = by_sys[loc.system_id] = PickupCargo(loc.system_id, ms.name if ms else (loc.system_name or "?"),
                                                    c.start_location_id, loc.display)
        items = [it for it in c.items if it.is_included]
        known = sum(volumes.get(it.type_id, 0) * it.quantity for it in items if it.type_id in volumes)
        unknown_qty = sum(it.quantity for it in items if it.type_id not in volumes)
        per_unknown = max(0.0, ((c.volume_m3 or 0) - known) / unknown_qty) if unknown_qty else 0.0
        for it in items:
            unit = volumes.get(it.type_id, per_unknown)
            merged = next((x for x in p.items if x.type_id == it.type_id and x.unit_m3 == unit), None)
            if merged:
                merged.qty += it.quantity
            else:
                from app.services.assets import type_names
                name = type_names(db, {it.type_id}).get(it.type_id, f"Type {it.type_id}")
                p.items.append(Cargo(it.type_id, name + (" (Copy)" if it.is_bpc else ""),
                                     it.quantity, unit, it.unit_value or 0.0))
    return list(by_sys.values())


async def make_plan(job_id: int, mode: str | None = None) -> dict:
    """(Re-)plan a job and save it. Sorties already started (any step ticked), and every
    sortie before them, are kept as flown; the tour continues from where each JF is."""
    from sqlalchemy import select

    from app.db import session_scope, utcnow
    from app.models import BulkJob, BulkPlan, CynoPoint, MapSystem
    from app.services import bulk, jump
    await jump.ensure_incursions()     # never land in a jammed system
    with session_scope() as db:
        job = db.get(BulkJob, job_id)
        type_ids = {it.type_id for c in job.live for it in c.items}
    volumes = await fill_unit_volumes(type_ids)
    with session_scope() as db:
        job = db.get(BulkJob, job_id)
        hubs = bulk.hub_systems(db)
        if not hubs:
            return {"error": "Download the star map on the Jump Planner first."}
        base = hubs[0]
        dest = db.get(MapSystem, job.dest_system_id) if job.dest_system_id else bulk.nearest_hub(db, job)
        dest = dest or base
        profs = [p for p in jump.profiles(db, enabled_only=True) if p.ready]
        if not profs:
            return {"error": "No jump freighter pilot is set up (Jump Planner › Pilots & ships)."}
        route = _route_fn(db, min(profs, key=lambda p: p.range_ly))
        cynos = set(db.scalars(select(CynoPoint.system_id)))

        old = json.loads(job.plan.data) if job.plan else {}
        done = set(json.loads(job.plan.done)) if job.plan else set()
        old_sorties = old.get("sorties", []) if old.get("version") == PLAN_VERSION else []
        started = [i for i, s in enumerate(old_sorties) if any(st["id"] in done for st in steps(s))]
        kept = [s for s in old_sorties[:started[-1] + 1] if s["kind"] == "haul"] if started else []
        state = kept[-1]["state"] if kept else {}
        skip = skipped(db, job.id) & {c.contract_id for c in job.live}
        cargo = job_cargo(db, job, volumes, skip)
        taken = loaded_cargo(kept)
        for p in cargo:
            for c in p.items:
                k = (p.system_id, c.type_id)
                use = min(c.qty, taken.get(k, 0))
                c.qty -= use
                taken[k] = taken.get(k, 0) - use
            p.items = [c for c in p.items if c.qty > 0]
        mode = mode if mode in MODES else (old.get("mode") or DEFAULT_MODE)
        other = next(m for m in MODES if m != mode)
        import copy
        args = ((base.system_id, base.name), (dest.system_id, dest.name), route)
        alt = plan(copy.deepcopy(cargo), profs, *args, state=state, first_sortie=len(kept) + 1,
                   cynos=cynos, mode=other)
        result = plan(cargo, profs, *args, state=state, first_sortie=len(kept) + 1,
                      cynos=cynos, mode=mode)
        for s in kept:
            s["kept"] = True
        result["sorties"] = kept + result["sorties"]
        result["totals"] = _totals(result["sorties"])
        result["alt"] = {"mode": other, "totals": _totals(kept + alt["sorties"])}
        result["planned_at"] = utcnow().isoformat()
        result["fleet"] = [{"pilot_id": p.character_id, "pilot": p.name, "ship": p.ship_name or "",
                            "fuel_name": p.fuel_name, "range": round(p.range_ly, 2),
                            "full": round(fits(p)[-1].cap), "light": round(fits(p)[0].cap)}
                           for p in profs]
        result["range"] = round(min(p.range_ly for p in profs), 3)
        result["skipped"] = sorted(skip)
        fp = fingerprint([c.contract_id for c in job.live if c.contract_id not in skip], dest.system_id,
                         [p.character_id for p in profs])
        row = job.plan or BulkPlan(job_id=job.id, created_at=utcnow())
        row.data, row.fingerprint, row.updated_at = json.dumps(result), fp, utcnow()
        row.done = json.dumps(sorted(done & {st["id"] for st in all_steps(result)}))
        if job.plan is None:
            db.add(row)
        if job.status in ("new", "accepted"):
            job.status = "hauling" if done else job.status
        db.commit()
        return result


# ------------------------------------------------------------------ any bulk contracts
# Jump Planner › Bulk Haul: pick contracts from any open bulk job and plan one tour.

FREE_KEY = "jump:bulkhaul"
OPEN_JOBS = ("new", "accepted", "hauling")


def free_state(db) -> dict:
    from app.services.jump import _get_json
    return _get_json(db, FREE_KEY, {}) or {}


def save_free_state(db, st: dict) -> None:
    from app.services.jump import _set_json
    _set_json(db, FREE_KEY, st)


def open_contracts(db) -> list:
    """Live contracts of open bulk jobs (what can still be hauled), newest jobs first.
    Jobs already contracted back (or completed) are delivered, so they're left out."""
    from sqlalchemy import select

    from app.models import BulkJob
    from app.services.bulk import job_stage
    jobs = db.scalars(select(BulkJob).where(BulkJob.status.in_(OPEN_JOBS))
                      .order_by(BulkJob.last_issued_at.desc())).all()
    return [c for j in jobs if job_stage(j) in ("open", "outstanding") for c in j.live]


def split_stacks(data: dict) -> list[dict]:
    """Stacks the plan splits over more than one hold (e.g. 50 Maelstroms as 6 per load):
    the only cargo worth spelling out; everything else loads whole."""
    parts: dict[tuple, list[int]] = {}
    names: dict[tuple, tuple[str, str]] = {}
    for s in data.get("sorties", []):
        for r in s["jfs"]:
            for st in r["steps"]:
                if st["kind"] != "load":
                    continue
                for i in st.get("items", []):
                    k = (st.get("at_id"), i["type_id"])
                    parts.setdefault(k, []).append(i["qty"])
                    names[k] = (i["name"], st.get("at") or "")
    out = [{"name": names[k][0], "system": names[k][1], "total": sum(v), "parts": v}
           for k, v in parts.items() if len(v) > 1]
    return sorted(out, key=lambda x: (x["system"], x["name"]))


def fuel_cost(db, totals: dict) -> dict:
    """Isotopes a plan burns and what they cost at Jita buy."""
    from app.services import prices
    from app.services.jump import ISOTOPES
    fuel = {int(k): v for k, v in (totals or {}).get("fuel_by_type", {}).items() if k}
    price = prices.jita_buy(db, set(fuel))
    return {"fuel": [(ISOTOPES.get(k, f"Type {k}"), v, v * price.get(k, 0)) for k, v in fuel.items()],
            "fuel_isk": sum(v * price.get(k, 0) for k, v in fuel.items()),
            "fuel_priced": all(k in price for k in fuel)}


async def make_free_plan(contract_ids: list[int], dest_id: int | None, mode: str | None = None,
                         finish: "str | int | None" = None,
                         start: "str | int | None" = None) -> dict:
    """Plan one tour for any chosen bulk contracts and keep it (with its ticked steps)."""
    from sqlalchemy import select

    from app.db import session_scope, utcnow
    from app.models import Contract, CynoPoint, MapSystem
    from app.services import bulk, jump
    await jump.ensure_incursions()     # never land in a jammed system
    with session_scope() as db:
        chosen = [c for c in open_contracts(db) if c.contract_id in set(contract_ids)]
        type_ids = {it.type_id for c in chosen for it in c.items}
    volumes = await fill_unit_volumes(type_ids)
    with session_scope() as db:
        hubs = bulk.hub_systems(db)
        if not hubs:
            return {"error": "Download the star map first."}
        base = hubs[0]
        dest = db.get(MapSystem, dest_id) if dest_id else None
        dest = dest or base
        profs = [p for p in jump.profiles(db, enabled_only=True) if p.ready]
        if not profs:
            return {"error": "No jump freighter pilot is set up (Pilots & ships)."}
        contracts = [db.get(Contract, c) for c in contract_ids]
        contracts = [c for c in contracts if c is not None]
        if not contracts:
            return {"error": "Pick at least one contract."}
        route = _route_fn(db, min(profs, key=lambda p: p.range_ly))
        cynos = set(db.scalars(select(CynoPoint.system_id)))
        mode = mode if mode in MODES else DEFAULT_MODE
        other = next(m for m in MODES if m != mode)
        cargo = contracts_cargo(db, contracts, volumes)
        import copy
        args = ((base.system_id, base.name), (dest.system_id, dest.name), route)
        # start: "here" (each JF where it is now), "home" (default) or a system id
        from app.services import jf_fleet
        state = None
        start_sys = db.get(MapSystem, start) if isinstance(start, int) else None
        if start_sys:
            state = {str(p.character_id): {"pos_id": start_sys.system_id, "pos": start_sys.name}
                     for p in profs}
        elif start == "here":
            state = {str(cid): {"pos_id": v["system_id"], "pos": v["system"]}
                     for cid, v in jf_fleet.positions(db, profs).items()}
        # finish: "home" (default) | "stay" (at the drop-off) | a system id
        fin_sys = db.get(MapSystem, finish) if isinstance(finish, int) else None
        fin = "stay" if finish == "stay" else ((fin_sys.system_id, fin_sys.name) if fin_sys else None)
        alt = plan(copy.deepcopy(cargo), profs, *args, cynos=cynos, mode=other, finish=fin,
                   state=copy.deepcopy(state))
        result = plan(cargo, profs, *args, cynos=cynos, mode=mode, finish=fin, state=state)
        result["alt"] = {"mode": other, "totals": alt["totals"]}
        result["planned_at"] = utcnow().isoformat()
        result["range"] = round(min(p.range_ly for p in profs), 3)
        result["fleet"] = [{"pilot_id": p.character_id, "pilot": p.name, "ship": p.ship_name or "",
                            "full": round(fits(p)[-1].cap), "light": round(fits(p)[0].cap)} for p in profs]
        st = {"contracts": sorted(c.contract_id for c in contracts), "dest_id": dest.system_id,
              "mode": mode, "plan": result, "done": [],
              "finish": "stay" if fin == "stay" else (fin_sys.system_id if fin_sys else "home"),
              "start": start_sys.system_id if start_sys else ("here" if start == "here" else "home")}
        save_free_state(db, st)
        db.commit()
        return result


def current_fingerprint(db, job) -> str:
    from app.models import MapSystem
    from app.services import bulk, jump
    dest = job.dest_system_id or (bulk.nearest_hub(db, job).system_id
                                  if bulk.nearest_hub(db, job) else None)
    profs = [p for p in jump.profiles(db, enabled_only=True) if p.ready]
    skip = skipped(db, job.id)
    return fingerprint([c.contract_id for c in job.live if c.contract_id not in skip], dest,
                       [p.character_id for p in profs])


# ------------------------------------------------------------------ costs and pricing

PRICING_KEYS = {"isk_per_jump": ("bulk:isk_per_jump", 0.0), "risk_pct": ("bulk:risk_pct", 0.0)}
LADDER = (15, 25, 50, 100)


def pricing_settings(db) -> dict[str, float]:
    from app.models import Setting
    out = {}
    for k, (key, default) in PRICING_KEYS.items():
        row = db.get(Setting, key)
        try:
            out[k] = float(row.value) if row else default
        except ValueError:
            out[k] = default
    return out


def save_pricing(db, isk_per_jump: float, risk_pct: float) -> None:
    from app.models import Setting
    for k, v in (("isk_per_jump", max(0.0, isk_per_jump)), ("risk_pct", max(0.0, min(100.0, risk_pct)))):
        key = PRICING_KEYS[k][0]
        row = db.get(Setting, key) or Setting(key=key, value="0")
        row.value = str(v)
        db.merge(row)


def costs(db, job, data: dict) -> dict:
    """What hauling this job costs (fuel at Jita buy, your ISK per jump, a risk share of
    the cargo value) and suggested rewards at +15/25/50/100%."""
    from app.services import prices
    from app.services.jump import ISOTOPES
    t = data.get("totals") or _totals(data.get("trips", []))
    fuel = {int(k): v for k, v in t.get("fuel_by_type", {}).items() if k}
    price = prices.jita_buy(db, set(fuel))
    fuel_isk = sum(v * price.get(k, 0) for k, v in fuel.items())
    s = pricing_settings(db)
    jumps = t.get("jumps", 0)
    time_isk = s["isk_per_jump"] * jumps
    risk_isk = s["risk_pct"] / 100 * (job.value_isk or 0)
    total = fuel_isk + time_isk + risk_isk
    m3 = job.m3 or 0
    ladder = [{"pct": pct, "reward": total * (1 + pct / 100),
               "per_jump": total * (1 + pct / 100) / jumps if jumps else 0,
               "per_m3": total * (1 + pct / 100) / m3 if m3 else 0} for pct in LADDER]
    return {"fuel": [(ISOTOPES.get(k, f"Type {k}"), v, v * price.get(k, 0)) for k, v in fuel.items()],
            "fuel_isk": fuel_isk, "fuel_priced": all(k in price for k in fuel),
            "time_isk": time_isk, "risk_isk": risk_isk, "total": total, "jumps": jumps,
            "ladder": ladder, **s}


# ------------------------------------------------------------------ Bulk Haul summary

def price_breakdown(db, totals: dict, value: float, m3: float) -> dict:
    """Cost of a tour (fuel at Jita buy + your ISK per jump + a risk share of the cargo
    value) and suggested charges at each markup."""
    from app.services import prices
    from app.services.jump import ISOTOPES
    fuel = {int(k): v for k, v in (totals or {}).get("fuel_by_type", {}).items() if k}
    price = prices.jita_buy(db, set(fuel))
    fuel_isk = sum(v * price.get(k, 0) for k, v in fuel.items())
    s = pricing_settings(db)
    jumps = (totals or {}).get("jumps", 0)
    time_isk = s["isk_per_jump"] * jumps
    risk_isk = s["risk_pct"] / 100 * (value or 0)
    total = fuel_isk + time_isk + risk_isk
    return {"fuel": [(ISOTOPES.get(k, f"Type {k}"), v, v * price.get(k, 0)) for k, v in fuel.items()],
            "fuel_isk": fuel_isk, "fuel_priced": all(k in price for k in fuel),
            "time_isk": time_isk, "risk_isk": risk_isk, "total": total, "jumps": jumps,
            "value": value, "m3": m3,
            "ladder": [{"pct": pct, "charge": total * (1 + pct / 100),
                        "per_m3": total * (1 + pct / 100) / m3 if m3 else 0} for pct in LADDER],
            **s}


def tour_pricing(db, data: dict, contract_ids: list[int]) -> dict:
    """What the Bulk Haul tour costs and what to charge, in total and per bulk job: the
    shared costs (fuel, time) split by each job's m³, risk by each job's own value."""
    from app.models import BulkJob, Contract
    cs = [c for c in (db.get(Contract, i) for i in contract_ids) if c is not None]
    m3 = sum(c.volume_m3 or 0 for c in cs)
    value = sum(c.value_isk or 0 for c in cs)
    out = price_breakdown(db, data.get("totals") or {}, value, m3)
    home = data.get("home_leg")
    out["home"] = price_breakdown(db, home, 0, 0) if home else None
    shared = out["fuel_isk"] + out["time_isk"]
    jobs: dict = {}
    for c in cs:
        j = jobs.setdefault(c.job_id, {"m3": 0.0, "value": 0.0, "n": 0})
        j["m3"] += c.volume_m3 or 0
        j["value"] += c.value_isk or 0
        j["n"] += 1
    rows = []
    for jid, j in jobs.items():
        job = db.get(BulkJob, jid) if jid else None
        cost = shared * (j["m3"] / m3 if m3 else 0) + out["risk_pct"] / 100 * j["value"]
        rows.append({"job": job, "n": j["n"], "m3": j["m3"], "value": j["value"], "cost": cost,
                     "share": j["m3"] / m3 if m3 else 0})
    out["jobs"] = sorted(rows, key=lambda r: -r["m3"])
    return out


def trips(data: dict, done: set) -> list[dict]:
    """The tour as the fleet flies it: one line per trip (all JFs together), with its
    stops in order, cargo, the longest JF's jump count, total fuel and progress."""
    out = []
    for s in data.get("sorties", []):
        stops: list[str] = []
        for st in sorted((st for r in s["jfs"] for st in r["steps"]), key=lambda st: st.get("t", 0)):
            if st["kind"] in ("load", "unload"):
                name = st.get("at")
            elif st["kind"] == "jump" and st.get("role") in ("pickup", "destination", "home"):
                name = st.get("to")
            else:
                continue
            if name and (not stops or stops[-1] != name):
                stops.append(name)
        first = next((st for r in s["jfs"] for st in r["steps"] if st["kind"] == "jump"), None)
        if first and (not stops or stops[0] != first["frm"]):
            stops.insert(0, first["frm"])
        ids = [st["id"] for st in steps(s)]
        out.append({"id": s["id"], "n": s["n"], "kind": s["kind"], "stops": stops,
                    "jfs": len(s["jfs"]), "m3": s.get("m3", 0), "value": s.get("value", 0),
                    "jumps": max((r["jumps"] for r in s["jfs"]), default=0),
                    "fuel": s.get("fuel", 0), "steps": len(ids),
                    "done": sum(1 for i in ids if i in done),
                    "loads": [(r["pilot"], r.get("m3", 0), r.get("capacity"), r.get("fit"))
                              for r in s["jfs"] if r.get("m3")]})
    return out
