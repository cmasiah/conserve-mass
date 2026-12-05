"""Haul planner (hauls redesign, phase 3): one session of bulk hauling, planned for the
fleet as a unit.

Input: pickup structures you pick (from any open bulk jobs), where the JFs start (their
live location, home or a system), the destination, where to end, the JFs to use, and
your tweaks (JFs per pickup, a pinned midpoint, the trip order).

Plan: hub-and-spoke from the destination. A trip flies the JFs it needs from where they
are to its pickup(s), loads, and jumps to the destination. Pickups are chained into one
trip only when that saves jumps and the cargo fits. A trip takes as few JFs as carry its
cargo (one JF for a small pickup). Every JF flies the lead's path after the first stop,
so the fleet lights one cyno per jump; routes prefer systems already lit. Empty legs fly
on economizers; loaded legs on the lightest fit that holds the load.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BulkJob, Contract, EntityName, MapSystem
from app.models.couriers import FINISHED_EX
from app.services.bulk_plan import STOP_MIN, Fit, fits, jump_fatigue, smallest_fit
from app.services.jump import Profile, Route, gate_jumps, map_data, plan_route

STATE_KEY = "hauls:planner"     # your options (the plan itself is redone on every view)
MAX_CHAIN = 3                    # pickups in one trip


@dataclass
class Stop:
    """A pickup structure and what's to load there (accepted contracts, not cleared)."""
    key: int                     # location id
    system_id: int
    system: str
    place: str
    sec: float | None
    type_id: int | None
    structure: str | None
    m3: float = 0.0
    value: float = 0.0
    contracts: list[int] = field(default_factory=list)
    jobs: set[int] = field(default_factory=set)
    unaccepted: int = 0          # contracts there still to accept in game (planned anyway)
    unaccepted_m3: float = 0.0
    couriers: set[int] = field(default_factory=set)   # courier contract ids picked up here
    items: dict[int, list] = field(default_factory=dict)   # type id -> [quantity, unit m3] (bulk contracts)
    custom: bool = False         # a one-off run you typed in (no contract)
    drop: int | None = None      # where this pickup's goods go (None: the plan's destination)
    mixed_drop: bool = False     # contracts here go to different places (planned to the first)


def stops_for(db: Session, job_ids: list[int], courier_ids: list[int] | None = None,
              custom: dict | None = None, any_status: bool = False) -> list[Stop]:
    """Pickups still to haul. Bulk jobs: every live contract at structures you haven't
    ticked cleared. Couriers: the contracts you picked (open or accepted). Custom: a one-off
    run from a system you typed. Contracts not accepted yet are planned too (so you can plan
    ahead) and counted in `unaccepted`; they can't be loaded until you accept them in game."""
    from app.services.hauls import cleared
    out: dict[int, Stop] = {}

    def add(c: Contract, job: BulkJob | None, done: set[int]) -> None:
        loc = c.start_location
        if loc is None or not loc.system_id or c.start_location_id in done:
            return
        ms = db.get(MapSystem, loc.system_id)
        st = out.get(loc.location_id)
        if st is None:
            st = out[loc.location_id] = Stop(
                loc.location_id, loc.system_id, ms.name if ms else (loc.system_name or "?"),
                loc.name or "Unknown structure", ms.security if ms else loc.security,
                loc.type_id, None)
        st.m3 += c.volume_m3 or 0
        st.value += (c.value_isk if job is not None else c.collateral_isk) or 0
        st.contracts.append(c.contract_id)
        if job is not None:
            for it in c.items:
                if it.is_included and it.quantity:
                    row = st.items.setdefault(it.type_id, [0, it.unit_m3 or 0])
                    row[0] += it.quantity
                    row[1] = row[1] or (it.unit_m3 or 0)
            st.jobs.add(job.id)
            if c.drop_system_id:
                if st.drop is None:
                    st.drop = c.drop_system_id
                elif st.drop != c.drop_system_id:
                    st.mixed_drop = True
        else:
            st.couriers.add(c.contract_id)
        # Bulk contracts are accepted once they finish; a courier is accepted as soon as it is in progress.
        if (c.status == "outstanding") if job is None else (c.status not in FINISHED_EX):
            st.unaccepted += 1
            st.unaccepted_m3 += c.volume_m3 or 0

    for job in db.scalars(select(BulkJob).where(BulkJob.id.in_(job_ids))):
        done = cleared(job)
        for c in job.live:
            add(c, job, done)
    if courier_ids:
        for c in db.scalars(select(Contract).where(
                Contract.contract_id.in_(courier_ids), Contract.type == "courier",
                True if any_status else Contract.status.in_(("outstanding", "in_progress")))):
            add(c, None, set())
    if custom and custom.get("sys"):
        ms = db.get(MapSystem, int(custom["sys"]))
        if ms is not None:
            out[ms.system_id] = Stop(ms.system_id, ms.system_id, ms.name, "One-off run", ms.security,
                                     None, None, m3=float(custom.get("m3") or 0),
                                     value=float(custom.get("value") or 0), custom=True)
    names = dict(db.execute(select(EntityName.entity_id, EntityName.name).where(
        EntityName.entity_id.in_({s.type_id for s in out.values() if s.type_id}))).all()) if out else {}
    for s in out.values():
        s.structure = names.get(s.type_id)
    return sorted(out.values(), key=lambda s: (s.system, s.place))


# ------------------------------------------------------------------ planning

@dataclass
class Options:
    stops: list[Stop]
    dest_id: int
    end_id: int | None = None                     # None: stay at the destination
    start: dict[int, int] = field(default_factory=dict)   # JF -> system id
    pilots: list[Profile] = field(default_factory=list)
    jfs_at: dict[int, int] = field(default_factory=dict)  # stop key -> JFs to send
    via: dict[int, int] = field(default_factory=dict)     # stop key -> pinned midpoint
    order: list[int] = field(default_factory=list)        # stop keys, your order
    even: bool = False                                    # split a big pickup into equal trips


class _Routes:
    """Memoized routes for one JF profile; `prefer` = systems with a cyno already."""

    def __init__(self, db: Session, p: Profile):
        self.db, self.p, self.memo = db, p, {}

    def __call__(self, a: int, b: int, prefer: frozenset = frozenset()) -> Route | None:
        if a == b:
            return None
        key = (a, b, prefer)
        if key not in self.memo:
            r = plan_route(self.db, a, b, self.p, prefer=set(prefer) or None)
            if r.landing and r.gate_jumps is None:
                r.gate_jumps = gate_jumps(self.db, r.landing.system_id, b)
            self.memo[key] = None if r.error else r
        return self.memo[key]


def _path(route: _Routes, seq: list[int], prefer: frozenset) -> list[Route] | None:
    out = []
    for a, b in zip(seq, seq[1:]):
        if a == b:
            continue
        r = route(a, b, prefer)
        if r is None:
            return None
        out.append(r)
    return out


def _jumps(route: _Routes, seq: list[int]) -> int | None:
    rs = _path(route, seq, frozenset())
    return None if rs is None else sum(r.jumps for r in rs)


def _caps(p: Profile) -> tuple[float, float]:
    """(m3 with every low an ORE expander, m3 on economizers only)."""
    f = fits(p)
    return f[-1].cap, f[0].cap


def _group(o: Options, route: _Routes, fleet_cap: float) -> tuple[list[list[tuple[Stop, float]]], list[Stop]]:
    """Trips as lists of (stop, m3 taken there). Big pickups take several trips; small
    ones chain when the cargo fits and the chain saves jumps."""
    order = {k: i for i, k in enumerate(o.order)}
    reachable, unreachable = [], []
    for s in o.stops:
        if s.m3 <= 0:
            continue
        if _jumps(route, [o.dest_id, s.system_id, o.dest_id]) is None:
            unreachable.append(s)
        else:
            reachable.append(s)
    # Your order first; then nearest to the destination first.
    reachable.sort(key=lambda s: (order.get(s.key, 1e9), _jumps(route, [o.dest_id, s.system_id]) or 0, s.system))
    trips: list[list[tuple[Stop, float]]] = []
    left: list[tuple[Stop, float]] = []
    for s in reachable:
        cap = fleet_cap
        if s.key in o.jfs_at:                       # you set how many JFs go there
            cap = min(fleet_cap, o.jfs_at[s.key] * (fleet_cap / max(len(o.pilots), 1)))
        m3 = s.m3
        if o.even and m3 > cap + 1e-6:              # equal trips: each can use a lighter fit
            k = math.ceil(m3 / cap - 1e-9)
            for _ in range(k):
                trips.append([(s, m3 / k)])
            continue
        while m3 > cap + 1e-6:                      # full trips first
            trips.append([(s, cap)])
            m3 -= cap
        left.append((s, m3))
    group: list[tuple[Stop, float]] = []
    for s, m3 in left:
        if group and len(group) < MAX_CHAIN and sum(x[1] for x in group) + m3 <= fleet_cap \
                and not any(x[0].key in o.jfs_at for x in group) and s.key not in o.jfs_at:
            seq_chain = [o.dest_id] + [x[0].system_id for x in group] + [s.system_id, o.dest_id]
            chain = _jumps(route, seq_chain)
            apart = (_jumps(route, [o.dest_id] + [x[0].system_id for x in group] + [o.dest_id]) or 0) \
                + (_jumps(route, [o.dest_id, s.system_id, o.dest_id]) or 0)
            if chain is not None and chain < apart:
                group.append((s, m3))
                continue
        if group:
            trips.append(group)
        group = [(s, m3)]
    if group:
        trips.append(group)
    if o.order:                                     # keep your order across trips too
        trips.sort(key=lambda t: min(order.get(x[0].key, 1e9) for x in t))
    return trips, unreachable


@dataclass
class _JF:
    p: Profile
    pos: int
    fatigue: float = 0.0
    last_t: float = 0.0
    ready_t: float = 0.0

    def jump(self, t: float, ly: float) -> None:
        self.fatigue = max(0.0, self.fatigue - (t - self.last_t))
        cooldown, self.fatigue = jump_fatigue(self.fatigue, ly)
        self.last_t, self.ready_t = t, t + cooldown


def _pick_jfs(fleet: list[_JF], m3: float, want: int | None) -> list[_JF]:
    """The JFs for one trip, biggest holds first. Auto sends only as many as the load needs
    (one up to a hold's worth, two up to two, and so on), so ticking a pilot makes them
    available, not busy; the rest stay where they are. Set how many go to a pickup and that
    many fly, whatever the load."""
    by_cap = sorted(fleet, key=lambda j: -_caps(j.p)[0])
    if want:
        return by_cap[:max(1, min(want, len(by_cap)))]
    out, have = [], 0.0
    for j in by_cap:
        out.append(j)
        have += _caps(j.p)[0]
        if have + 1e-6 >= m3:
            break
    return out


def plan(db: Session, o: Options) -> dict:
    fleet = [_JF(p, o.start.get(p.character_id, o.dest_id)) for p in o.pilots]
    out: dict = {"trips": [], "unreachable": [], "warnings": [], "dest_id": o.dest_id,
                 "incursion": [], "dest_incursion": None}
    # Incursions: no cyno and incursion rats on the gates, so nothing is planned into
    # them; the job waits until the incursion is gone.
    from app.services.jump import incursions
    inc = incursions(db)
    if o.dest_id in inc:
        ms = db.get(MapSystem, o.dest_id)
        out["dest_incursion"] = ms.name if ms else str(o.dest_id)
        out["warnings"].append(f"{out['dest_incursion']} (the destination) has an active incursion: "
                               "nothing can be delivered until it's gone.")
        return out
    blocked = [s for s in o.stops if s.system_id in inc]
    if blocked:
        out["incursion"] = sorted({s.system for s in blocked})
        o = Options(**{**o.__dict__, "stops": [s for s in o.stops if s.system_id not in inc]})
    if o.end_id in inc:
        out["warnings"].append("The end system has an active incursion: ending at the destination.")
        o.end_id = None
    if not fleet:
        out["warnings"].append("No JF pilots ready: set them up on Pilots & ships.")
        return out
    lead = min(fleet, key=lambda j: j.p.range_ly)      # the fleet flies the shortest range
    route = _Routes(db, lead.p)
    fleet_cap = sum(_caps(j.p)[0] for j in fleet)
    groups, unreachable = _group(o, route, fleet_cap)
    out["unreachable"] = [s.system for s in unreachable]
    # Away from the destination (e.g. at home): start with the trip nearest to the fleet,
    # unless you set the order.
    if groups and not o.order and lead.pos != o.dest_id:
        def away(i: int) -> int:
            j = _jumps(route, [lead.pos, groups[i][0][0].system_id])
            return 99 if j is None else j
        near = min(range(len(groups)), key=lambda i: (away(i), i))
        groups.insert(0, groups.pop(near))
    lit: list[int] = []                                # cyno systems, in order
    t = 0.0
    names = {s.system_id: s.name for s in db.scalars(select(MapSystem).where(
        MapSystem.system_id.in_({o.dest_id, o.end_id or o.dest_id} | {s.system_id for s in o.stops})))}
    for n, grp in enumerate(groups, 1):
        m3 = sum(x[1] for x in grp)
        want = max((o.jfs_at.get(x[0].key, 0) for x in grp), default=0) or None
        jfs = _pick_jfs(fleet, m3, want)
        trip = _fly_trip(db, n, grp, jfs, o, route, lit, t, names)
        trip["dest_id"], trip["dest"] = o.dest_id, names.get(o.dest_id)
        out["trips"].append(trip)
        t = trip["end_t"]
    end = o.end_id
    if end and end != o.dest_id:
        trip = _fly_home(db, len(groups) + 1, fleet, end, route, lit, t, names)
        if trip:
            out["trips"].append(trip)
    out["totals"] = _totals(out["trips"])
    lit_names = {s.system_id: s.name for s in db.scalars(select(MapSystem).where(
        MapSystem.system_id.in_(set(lit))))} if lit else {}
    out["cynos"] = [{"system_id": sid, "system": lit_names.get(sid) or names.get(sid) or str(sid)}
                    for sid in dict.fromkeys(lit)]
    d = db.get(MapSystem, o.dest_id)
    out["dest"] = {"system": d.name, "sec": round(d.security, 1), "region": d.region_name or ""} if d else {}
    out["lead"] = lead.p.name
    out["range"] = lead.p.range_ly
    return out


def _jump_steps(r: Route, jfs: list[_JF], fit_of: dict[int, Fit], t: float, lit: list[int],
                loaded: bool, pilots: list[str] | None = None) -> tuple[list[dict], float]:
    """Jumps of one route flown together by `jfs`; each waits for the slowest cooldown."""
    steps = []
    for lg in r.legs:
        depart = max([t] + [j.ready_t for j in jfs])
        fuel = {j.p.character_id: math.ceil(lg.ly * fit_of[j.p.character_id].per_ly) for j in jfs}
        for j in jfs:
            j.jump(depart, lg.ly)
            j.pos = lg.to.system_id
        steps.append({"kind": "jump", "frm_id": lg.frm.system_id, "to_id": lg.to.system_id,
                      "frm": lg.frm.name, "frm_sec": round(lg.frm.security, 1),
                      "frm_region": lg.frm.region_name or "", "region": lg.to.region_name or "",
                      "fatigue": round(max(j.fatigue for j in jfs), 1),
                      "to": lg.to.name, "sec": round(lg.to.security, 1), "ly": round(lg.ly, 3),
                      "wait": round(depart - t, 1), "t": round(depart, 1), "loaded": loaded,
                      "fuel": fuel, "fuel_types": {j.p.character_id: j.p.fuel_type for j in jfs},
                      "fit": {j.p.name: fit_of[j.p.character_id].label for j in jfs},
                      "lit_before": lg.to.system_id in lit,
                      "pilots": pilots or [j.p.name for j in jfs],
                      "cooldown": round(max(j.ready_t for j in jfs) - depart, 1)})
        lit.append(lg.to.system_id)
        t = depart
    if r.landing and r.dest:
        steps.append({"kind": "gates", "to": r.dest.name, "to_id": r.dest.system_id,
                      "gates": r.gate_jumps, "t": round(t, 1), "pilots": pilots or [j.p.name for j in jfs]})
        for j in jfs:
            j.pos = r.dest.system_id
    return steps, t


def _fly_trip(db: Session, n: int, grp: list[tuple[Stop, float]], jfs: list[_JF], o: Options,
              route: _Routes, lit: list[int], t0: float, names: dict) -> dict:
    total = sum(x[1] for x in grp)
    # Loads: biggest holds first.
    # Spread by hold size, so every pilot carries a share (never more than their hold).
    load = {}
    caps_sum = sum(_caps(j.p)[0] for j in jfs) or 1.0
    for j in jfs:
        load[j.p.character_id] = min(_caps(j.p)[0], total * _caps(j.p)[0] / caps_sum)
    empty = {j.p.character_id: fits(j.p)[0] for j in jfs}
    steps: list[dict] = []
    legs: list[tuple[str, str, Route]] = []
    t = t0
    first = grp[0][0]
    # 1) Each JF from where it is to the first pickup (they meet there).
    arrive = t
    for j in jfs:
        seq = [j.pos] + ([o.via[first.key]] if first.key in o.via else []) + [first.system_id]
        jr = _Routes(db, j.p)
        rs = _path(jr, seq, frozenset(lit)) or []
        tj = t
        for r in rs:
            st, tj = _jump_steps(r, [j], empty, tj, lit, False, [j.p.name])
            steps += st
            legs.append((f"Trip {n} · out", "empty", r))
        arrive = max(arrive, tj)
    t = arrive
    # 2) Load at each pickup; fly the chain together; unload at the destination.
    aboard = {j.p.character_id: 0.0 for j in jfs}
    share = {j.p.character_id: load[j.p.character_id] / total if total else 0 for j in jfs}
    stops_out = []
    for i, (s, m3) in enumerate(grp):
        t += STOP_MIN
        per = {j.p.name: round(m3 * share[j.p.character_id]) for j in jfs}
        for j in jfs:
            aboard[j.p.character_id] += m3 * share[j.p.character_id]
        fit_now = {j.p.character_id: smallest_fit(j.p, aboard[j.p.character_id]) for j in jfs}
        econ = [j.p.name for j in jfs if fit_now[j.p.character_id].ore == 0]
        steps.append({"kind": "load", "key": s.key, "at": s.system, "at_id": s.system_id, "sec": s.sec,
                      "type_id": s.type_id, "place": s.place, "structure": s.structure,
                      "m3": round(m3), "per": per, "t": round(t, 1), "econ": econ,
                      "fits": {j.p.name: fit_now[j.p.character_id].label for j in jfs}})
        stops_out.append({"key": s.key, "system": s.system, "system_id": s.system_id,
                          "place": s.place, "m3": round(m3)})
        nxt = grp[i + 1][0].system_id if i + 1 < len(grp) else o.dest_id
        seq = [s.system_id] + ([o.via[grp[i + 1][0].key]] if i + 1 < len(grp) and grp[i + 1][0].key in o.via else []) + [nxt]
        rs = _path(route, seq, frozenset(lit)) or []
        for r in rs:
            st, t = _jump_steps(r, jfs, fit_now, t, lit, True)
            steps += st
            legs.append((f"Trip {n} · loaded", "loaded", r))
    t += STOP_MIN
    steps.append({"kind": "unload", "at": names.get(o.dest_id) or str(o.dest_id), "at_id": o.dest_id,
                  "m3": round(total), "t": round(t, 1)})
    return _trip_dict(n, "haul", steps, legs, jfs, t0, t, total, stops_out, load)


def _fly_home(db: Session, n: int, fleet: list[_JF], end_id: int, route: _Routes,
              lit: list[int], t0: float, names: dict) -> dict | None:
    jfs = [j for j in fleet if j.pos != end_id]
    if not jfs:
        return None
    empty = {j.p.character_id: fits(j.p)[0] for j in jfs}
    steps, legs, t = [], [], t0
    pos = {j.pos for j in jfs}
    if len(pos) == 1:                              # together
        rs = _path(route, [jfs[0].pos, end_id], frozenset(lit)) or []
        for r in rs:
            st, t = _jump_steps(r, jfs, empty, t, lit, False)
            steps += st
            legs.append(("Home", "home", r))
    else:
        tt = t
        for j in jfs:
            for r in _path(_Routes(db, j.p), [j.pos, end_id], frozenset(lit)) or []:
                st, tj = _jump_steps(r, [j], empty, t, lit, False, [j.p.name])
                steps += st
                legs.append(("Home", "home", r))
                tt = max(tt, tj)
        t = tt
    return _trip_dict(n, "home", steps, legs, jfs, t0, t, 0, [], {})


# ------------------------------------------------------------------ tours (several drop-offs)

@dataclass
class _Item:
    stop: Stop
    sys: int
    drop: int
    m3: float


def _search_tour(items: list[_Item], start: int, cap: float, dist, end: int | None,
                 budget: int = 40000) -> tuple[float, list] | None:
    """The cheapest order of visits for a fleet that flies as one: at each system it
    drops what's bound there, then loads what's there (up to its hold), and moves on. Cost
    is jumps. Returns (cost, [(system, [(item, m3 unloaded)], [(item, m3 loaded)])])."""
    import itertools
    n = len(items)
    best: list = [None, None]
    seen: dict = {}
    left = [budget]

    def rec(node, rem, onb, cost, visits):
        if left[0] <= 0 or (best[0] is not None and cost >= best[0]):
            return
        left[0] -= 1
        unl = [(i, onb[i]) for i in range(n) if onb[i] > 1e-6 and items[i].drop == node]
        onb2 = [0.0 if items[i].drop == node else onb[i] for i in range(n)]
        free = cap - sum(onb2)
        here = [i for i in range(n) if items[i].sys == node and rem[i] > 1e-6][:4]
        for order in (itertools.permutations(here) if here else [()]):
            rem3, onb3, f, lds = list(rem), list(onb2), free, []
            for i in order:
                take = min(rem3[i], f)
                if take > 1e-6:
                    rem3[i] -= take
                    onb3[i] += take
                    f -= take
                    lds.append((i, take))
            if visits and not unl and not lds:
                continue                              # a stop that does nothing
            key = (node, tuple(round(x) for x in rem3), tuple(round(x) for x in onb3))
            if seen.get(key, 1e18) <= cost:
                continue
            seen[key] = cost
            v = visits + [(node, unl, lds)]
            if not any(x > 1e-6 for x in rem3) and not any(x > 1e-6 for x in onb3):
                total = cost + (dist(node, end) if end else 0)
                if best[0] is None or total < best[0]:
                    best[0], best[1] = total, v
                continue
            targets = {items[i].drop for i in range(n) if onb3[i] > 1e-6} | \
                      {items[i].sys for i in range(n) if rem3[i] > 1e-6}
            for tn in sorted(targets - {node}, key=lambda x: (dist(node, x), x)):
                rec(tn, tuple(rem3), tuple(onb3), cost + dist(node, tn) + 0.01, v)

    rec(start, tuple(i.m3 for i in items), tuple(0.0 for _ in items), 0.0, [])
    return None if best[1] is None else (best[0], best[1])


def plan_tour(db: Session, o: Options) -> dict | None:
    """plan(), for pickups whose goods go to different places. The fleet flies as one and
    visits systems in the order that needs the fewest jumps: pickups and drop-offs mixed
    (carry A to B, load there for C, and so on), not one round trip per drop-off. The last
    leg ends where you asked. None when it can't be planned (the caller falls back)."""
    from collections import Counter
    from app.services.jump import incursions
    fleet = [_JF(p, o.start.get(p.character_id, o.dest_id)) for p in o.pilots]
    out: dict = {"trips": [], "unreachable": [], "warnings": [], "incursion": [], "dest_incursion": None,
                 "cynos": [], "dests": []}
    if not fleet:
        out["warnings"].append("No JF pilots ready: set them up on Pilots & ships.")
        return out
    inc = incursions(db)
    stops = [s for s in o.stops if s.m3 > 0]
    blocked = [s for s in stops if s.system_id in inc or (s.drop or o.dest_id) in inc]
    if blocked:
        out["incursion"] = sorted({s.system for s in blocked})
        stops = [s for s in stops if s not in blocked]
    end_id = None if o.end_id in inc else o.end_id
    lead = min(fleet, key=lambda j: j.p.range_ly)
    route = _Routes(db, lead.p)
    start = Counter(j.pos for j in fleet).most_common(1)[0][0]
    dist_memo: dict = {}

    def dist(a: int, b: int) -> float:
        if a == b:
            return 0.0
        if (a, b) not in dist_memo:
            j = _jumps(route, [a, b])
            dist_memo[(a, b)] = 99.0 if j is None else float(j)
        return dist_memo[(a, b)]

    items = []
    for s in stops:
        d = s.drop or o.dest_id
        if dist(s.system_id, d) >= 99 or dist(start, s.system_id) >= 99:
            out["unreachable"].append(s.system)
        else:
            items.append(_Item(s, s.system_id, d, s.m3))
    if not items:
        return out if out["unreachable"] or out["incursion"] else None
    ranked = sorted(fleet, key=lambda j: -_caps(j.p)[0])
    found = _search_tour(items, start, sum(_caps(j.p)[0] for j in fleet), dist, end_id)
    if found is None:
        return None
    # Fly with the fewest JFs that don't add a jump to the tour; the others stay where they are.
    for k in range(1, len(ranked)):
        small = _search_tour(items, start, sum(_caps(j.p)[0] for j in ranked[:k]), dist, end_id)
        if small is not None and small[0] <= found[0] + 1e-9:
            fleet, found = ranked[:k], small
            break
    visits = found[1]
    names = {m.system_id: m.name for m in db.scalars(select(MapSystem).where(MapSystem.system_id.in_(
        {v[0] for v in visits} | {start, end_id or start} | {j.pos for j in fleet})))}
    by_cap = sorted(fleet, key=lambda j: -_caps(j.p)[0])

    caps_all = sum(_caps(j.p)[0] for j in fleet) or 1.0

    def split(total: float) -> dict[int, float]:
        """Spread by hold size so every pilot carries a share (never more than their hold)."""
        return {j.p.character_id: min(_caps(j.p)[0], total * _caps(j.p)[0] / caps_all) for j in by_cap}

    lit: list[int] = []
    t = 0.0
    n = 0
    aboard_total = 0.0
    onboard: dict[int, float] = {}                # item index -> m3 aboard
    pre: list[dict] = []
    pre_legs: list = []
    for j in fleet:                               # JFs not with the group meet it at the start
        if j.pos != start:
            for r in _path(_Routes(db, j.p), [j.pos, start], frozenset(lit)) or []:
                st, tj = _jump_steps(r, [j], {j.p.character_id: fits(j.p)[0]}, 0.0, lit, False, [j.p.name])
                pre += st
                pre_legs.append(("Trip 1 · out", "empty", r))
                t = max(t, tj)
    for k, (node, unl, lds) in enumerate(visits[:-1]):
        n += 1
        t0 = t if k else 0.0
        steps = list(pre) if k == 0 else []
        legs = list(pre_legs) if k == 0 else []
        stops_out = []
        for i, m3 in lds:
            it = items[i]
            before = split(sum(onboard.values()))
            onboard[i] = onboard.get(i, 0.0) + m3
            after = split(sum(onboard.values()))
            t += STOP_MIN
            fit_now = {j.p.character_id: smallest_fit(j.p, after[j.p.character_id]) for j in fleet}
            steps.append({"kind": "load", "key": it.stop.key, "at": it.stop.system, "at_id": it.sys, "sec": it.stop.sec,
                          "type_id": it.stop.type_id, "place": it.stop.place, "structure": it.stop.structure,
                          "m3": round(m3), "t": round(t, 1),
                          "per": {j.p.name: round(after[j.p.character_id] - before[j.p.character_id]) for j in fleet},
                          "econ": [j.p.name for j in fleet if fit_now[j.p.character_id].ore == 0],
                          "fits": {j.p.name: fit_now[j.p.character_id].label for j in fleet}})
            stops_out.append({"key": it.stop.key, "system": it.stop.system, "system_id": it.sys,
                              "place": it.stop.place, "m3": round(m3), "drop": it.drop})
        carried = sum(onboard.values())
        load = split(carried)
        fit_move = {j.p.character_id: smallest_fit(j.p, load[j.p.character_id]) for j in fleet}
        nxt = visits[k + 1][0]
        for r in _path(route, [node, nxt], frozenset(lit)) or []:
            st, t = _jump_steps(r, fleet, fit_move, t, lit, carried > 0)
            steps += st
            legs.append((f"Trip {n} · loaded" if carried > 0 else f"Trip {n} · out",
                         "loaded" if carried > 0 else "empty", r))
        dropped = visits[k + 1][1]
        if dropped:
            t += STOP_MIN
            ms = db.get(MapSystem, nxt)
            steps.append({"kind": "unload", "at": names.get(nxt) or str(nxt), "at_id": nxt,
                          "m3": round(sum(m for _i, m in dropped)), "t": round(t, 1),
                          "sec": round(ms.security, 1) if ms else None,
                          "region": (ms.region_name or "") if ms else ""})
            for i, _m in dropped:
                onboard.pop(i, None)
        trip = _trip_dict(n, "haul", steps, legs, fleet, t0, t, carried, stops_out, load)
        trip["dest_id"], trip["dest"] = nxt, names.get(nxt)
        out["trips"].append(trip)
    if end_id and any(j.pos != end_id for j in fleet):
        trip = _fly_home(db, n + 1, fleet, end_id, route, lit, t, names)
        if trip:
            out["trips"].append(trip)
    if not out["trips"]:
        return None
    out["totals"] = _totals(out["trips"])
    out["totals"]["m3"] = sum(i.m3 for i in items)
    out["totals"]["trips"] = sum(1 for tr in out["trips"] if tr["kind"] == "haul" and tr["m3"] > 0)
    drops = list(dict.fromkeys(v[0] for v in visits if v[1]))
    out["dests"] = drops
    out["dest_id"] = drops[-1] if drops else o.dest_id
    out["dest"] = {"system": " · ".join(names.get(d, str(d)) for d in drops), "sec": None, "region": ""}
    lit_names = {m.system_id: m.name for m in db.scalars(select(MapSystem).where(
        MapSystem.system_id.in_(set(lit))))} if lit else {}
    out["cynos"] = [{"system_id": sid, "system": lit_names.get(sid) or str(sid)} for sid in dict.fromkeys(lit)]
    out["lead"], out["range"] = lead.p.name, lead.p.range_ly
    if o.jfs_at or o.via:
        out["warnings"].append("With several drop-offs the planner picks the route itself: "
                               "JFs per pickup and pinned midpoints don't apply.")
    return out


def plan_multi(db: Session, o: Options) -> dict:
    """plan(), for pickups whose goods go to different places: one leg of the job per
    drop-off, flown in a chain (each starts where the last ended, the first nearest to the
    pilots) and the last one ends where you asked. One drop-off: plain plan()."""
    from dataclasses import replace
    by: dict[int, list[Stop]] = {}
    for s in o.stops:
        by.setdefault(s.drop or o.dest_id, []).append(s)
    if len(by) <= 1:
        return plan(db, replace(o, dest_id=next(iter(by), o.dest_id)))
    tour_plan = plan_tour(db, o)
    if tour_plan is not None:
        return tour_plan
    ms = {m.system_id: m for m in db.scalars(select(MapSystem).where(MapSystem.system_id.in_(
        set(by) | {s.system_id for s in o.stops} | set(o.start.values()))))}
    pos = {p.character_id: o.start.get(p.character_id, next(iter(by))) for p in o.pilots}
    todo = dict(by)
    merged: dict = {"trips": [], "unreachable": [], "warnings": [], "incursion": [], "dest_incursion": None,
                    "cynos": [], "dests": []}
    clock = 0.0
    from app.services.jump import ly
    while todo:
        here = next(iter(pos.values()), None)
        def away(drop: int) -> float:
            if here is None or here not in ms:
                return 0.0
            return min((ly(ms[here], ms[s.system_id]) for s in todo[drop] if s.system_id in ms), default=0.0)
        drop = min(todo, key=lambda d: (away(d), d))
        stops = todo.pop(drop)
        sub = plan(db, replace(o, stops=stops, dest_id=drop, end_id=o.end_id if not todo else None,
                               start=dict(pos), jfs_at=o.jfs_at, order=[]))
        for tr in sub["trips"]:
            tr["n"] = len(merged["trips"]) + 1
            tr["id"] = f"t{tr['n']}-{tr['kind']}"
            tr["start_t"] = round(tr["start_t"] + clock, 1)
            tr["end_t"] = round(tr["end_t"] + clock, 1)
            merged["trips"].append(tr)
            if tr["kind"] == "haul":
                for j in tr["jfs"]:
                    pos[j["id"]] = drop
        if sub["trips"]:
            clock = max(clock, sub["trips"][-1]["end_t"] - 0)
        for k in ("unreachable", "warnings", "incursion", "cynos"):
            merged[k] += [x for x in sub.get(k, []) if x not in merged[k]]
        merged["dests"].append(drop)
        merged["dest_incursion"] = merged["dest_incursion"] or sub.get("dest_incursion")
        for k in ("lead", "range"):
            merged.setdefault(k, sub.get(k))
    merged["dest_id"] = merged["dests"][-1]
    merged["totals"] = _totals(merged["trips"])
    names = [ms[d].name for d in merged["dests"] if d in ms]
    merged["dest"] = {"system": " · ".join(names), "sec": None, "region": ""}
    return merged


def _trip_dict(n, kind, steps, legs, jfs, t0, t1, m3, stops, load) -> dict:
    fuel_by_type: dict[str, int] = {}
    jf_jumps: dict[int, int] = {}
    for st in steps:
        if st["kind"] != "jump":
            continue
        for cid, f in st["fuel"].items():
            ft = next((j.p.fuel_type for j in jfs if j.p.character_id == cid), None)
            fuel_by_type[str(ft)] = fuel_by_type.get(str(ft), 0) + f
            jf_jumps[cid] = jf_jumps.get(cid, 0) + 1
    return {"id": f"t{n}-{kind}", "n": n, "kind": kind, "steps": steps, "legs": legs,
            "stops": stops, "m3": round(m3), "start_t": round(t0, 1), "end_t": round(t1, 1),
            "jfs": [{"id": j.p.character_id, "pilot": j.p.name, "ship": j.p.ship_name,
                     "m3": round(load.get(j.p.character_id, 0)), "cap": round(_caps(j.p)[0]),
                     "econ_cap": round(_caps(j.p)[1])} for j in jfs],
            "jumps": sum(jf_jumps.values()), "fleet_jumps": sum(1 for s in steps if s["kind"] == "jump"),
            "fuel_by_type": fuel_by_type}


def _totals(trips: list[dict]) -> dict:
    fuel: dict[str, int] = {}
    for tr in trips:
        for k, v in tr["fuel_by_type"].items():
            fuel[k] = fuel.get(k, 0) + v
    haul = [t for t in trips if t["kind"] == "haul"]
    return {"jumps": sum(t["jumps"] for t in trips), "fleet_jumps": sum(t["fleet_jumps"] for t in trips),
            "fuel_by_type": fuel, "m3": sum(t["m3"] for t in haul), "trips": len(haul),
            "minutes": max((t["end_t"] for t in trips), default=0)}


def leg_totals(trips: list[dict], kinds=("home",)) -> dict:
    return _totals([t for t in trips if t["kind"] in kinds])


# ------------------------------------------------------------------ fatigue

def _fatigue_jumps(data: dict) -> list[dict]:
    """The plan's jumps in flying order, each with what the simulator needs: the LY, and the gap
    between the previous jump leaving and the pilots being free to go again (stops, gates)."""
    steps = [st for tr in data.get("trips", []) for st in tr.get("steps", []) if st.get("kind") == "jump"]
    steps.sort(key=lambda st: st["t"])
    out, prev_t = [], None
    for st in steps:
        free = st["t"] - (st.get("wait") or 0)
        out.append({"ly": st["ly"], "free": free, "d": max(0.0, free - prev_t) if prev_t is not None else 0.0,
                    "frm": st["frm"], "to": st["to"], "t": st["t"]})
        prev_t = st["t"]
    return out


def _fatigue_sim(jumps: list[dict], pause: dict[int, float] | None = None) -> dict:
    """Fly the same jumps with `pause` minutes added before the jump at each index. The same rules
    as the plan: fatigue counts down in real time, a jump can't leave before the last cooldown ends."""
    pause = pause or {}
    f, last, ready, dep, peak, waited = 0.0, None, 0.0, 0.0, 0.0, 0.0
    for i, j in enumerate(jumps):
        free = (j["free"] if i == 0 else dep + j["d"]) + pause.get(i, 0.0)
        depart = max(free, ready)
        waited += depart - free
        if last is not None:
            f = max(0.0, f - (depart - last))
        cd, f = jump_fatigue(f, j["ly"])
        last, ready, dep, peak = depart, depart + cd, depart, max(peak, f)
    return {"finish": dep, "peak": peak, "end": f, "cooldown_wait": waited}


def fatigue_report(data: dict) -> dict | None:
    """Fatigue over the whole plan, and the pauses that get it done sooner.

    Fatigue is what the red timer shows; the blue cooldown before the next jump is the larger of
    1 + 0.1 x LY minutes and a tenth of the fatigue. Both only grow while you keep jumping, and
    fatigue under 10 minutes counts as 10, so a pause that brings it under that starts the next jump
    as if fresh. Tips come from re-flying the plan with pauses and keeping the ones that finish sooner."""
    jumps = _fatigue_jumps(data)
    if not jumps:
        return None
    base = _fatigue_sim(jumps)
    pause: dict[int, float] = {}
    tips, cur = [], base
    for _ in range(3):
        best = None
        for i in range(1, len(jumps)):
            for m in range(1, 61):
                trial = {**pause, i: pause.get(i, 0.0) + m}
                r = _fatigue_sim(jumps, trial)
                gain = cur["finish"] - r["finish"]
                if gain >= 1.0 and (best is None or gain > best[0] + 1e-9):
                    best = (gain, i, m, trial, r)
        if best is None:
            break
        gain, i, m, pause, r = best
        j = jumps[i]
        tips.append({"at": j["frm"], "to": j["to"], "wait": m, "saves": round(gain, 1),
                     "peak": round(r["peak"]), "peak_before": round(cur["peak"])})
        cur = r
    return {"jumps": len(jumps), "peak": round(base["peak"], 1), "end": round(base["end"], 1),
            "finish": round(base["finish"], 1), "cooldown_wait": round(base["cooldown_wait"], 1),
            "to_ten": round(max(0.0, base["end"] - 10), 1), "to_zero": round(base["end"], 1),
            "tips": tips, "faster": round(base["finish"] - cur["finish"], 1) if tips else 0.0,
            "peak_after": round(cur["peak"]) if tips else round(base["peak"])}


# ------------------------------------------------------------------ map

def _merge_jumps(steps: list[dict]) -> list[tuple[dict, int]]:
    """Pilots who jump the same hop one after another become one step: (step, how many)."""
    out: list[tuple[dict, int]] = []
    for st in steps:
        if out and st["kind"] == "jump" and out[-1][0]["kind"] == "jump" \
                and out[-1][0]["frm_id"] == st["frm_id"] and out[-1][0]["to_id"] == st["to_id"] \
                and out[-1][0]["loaded"] == st["loaded"]:
            m, n = out[-1]
            m = dict(m)
            m["pilots"] = list(dict.fromkeys(m["pilots"] + st["pilots"]))
            for k in ("fatigue", "wait", "cooldown"):
                m[k] = max(m[k], st[k])
            m["fuel"] = {**m["fuel"], **st["fuel"]}
            m["fuel_types"] = {**m.get("fuel_types", {}), **st.get("fuel_types", {})}
            m["fit"] = {**m.get("fit", {}), **st.get("fit", {})}
            m["lit_before"] = m["lit_before"] or st["lit_before"]
            out[-1] = (m, n + 1)
        else:
            out.append((st, 1))
    return out


def _fuel_by_type(st: dict) -> dict[int, int]:
    out: dict[int, int] = {}
    for cid, f in (st.get("fuel") or {}).items():
        ft = (st.get("fuel_types") or {}).get(cid)
        if ft:
            out[ft] = out.get(ft, 0) + f
    return out


def timeline(data: dict) -> list[dict]:
    """The whole plan as one numbered list of cards (what the map walks through): a start
    per trip, each jump (merged with the load or unload at the system it lands in), gate
    legs and stops. Each card carries `map`: what to highlight on the map."""
    out: list[dict] = []
    li = 0                                          # index into the map's legs
    dest = data.get("dest") or {}
    for tr in data.get("trips", []):
        legs = [r for _t, _f, r in tr["legs"] if r.legs]
        jump_pos = [(li + i, k) for i, r in enumerate(legs) for k in range(len(r.legs))]
        li += len(legs)
        jn = 0
        merged = _merge_jumps(tr["steps"])
        steps = [m[0] for m in merged]
        counts = [m[1] for m in merged]
        first = next((s for s in steps if s["kind"] == "jump"), None)
        trip = ("Trip " + str(tr["n"])) if tr["kind"] == "haul" else "Home"
        i = 0
        lead = True                                 # the trip's first card carries its start
        # Starting with a load right where the pilots are: "Trip 1 start · load".
        if first and steps and steps[0]["kind"] == "load" and steps[0].get("at_id") == first["frm_id"]:
            card = {"kicker": f"{trip} start · load", "kind": "start", "trip": tr["n"], "system": first["frm"],
                    "sec": first["frm_sec"], "region": first["frm_region"],
                    "pilots": [j["pilot"] for j in tr["jfs"]],
                    "map": {"kind": "stop", "stop": True, "leg": -1, "index": 0,
                            "from_id": first["frm_id"], "to_id": first["frm_id"]}}
            card.update(_stop_fields(steps[0]))
            out.append(card)
            i, lead = 1, False
        while i < len(steps):
            st = steps[i]
            nxt = steps[i + 1] if i + 1 < len(steps) else None
            if st["kind"] == "jump":
                leg, k = jump_pos[jn] if jn < len(jump_pos) else (-1, 0)
                jn += counts[i]
                card = {"kicker": "jump", "kind": "jump", "trip": tr["n"], "fuel": _fuel_by_type(st),
                        "fit": _fit_text(st.get("fit")), "loaded": st.get("loaded", False), "system": st["to"], "sec": st["sec"],
                        "region": st["region"], "ly": st["ly"], "fatigue": st["fatigue"],
                        "timer": st["cooldown"], "wait": st["wait"], "same_cyno": st["lit_before"],
                        "pilots": st["pilots"], "all": len(st["pilots"]) == len(tr["jfs"]), "frm": st["frm"],
                        "map": {"kind": "jump", "leg": leg, "index": k,
                                "from_id": st["frm_id"], "to_id": st["to_id"]}}
                if nxt and nxt["kind"] in ("load", "unload") and nxt.get("at_id") == st["to_id"]:
                    card.update(_stop_fields(nxt))
                    card["kicker"] = "jump & load" if nxt["kind"] == "load" else "arrive & unload"
                    i += 1
                if lead:                            # no separate "start" card: it's this step
                    card["kicker"] = (f"{trip} start · {card['kicker']}" if tr["kind"] == "haul"
                                      else "Home · refit & " + card["kicker"])
                    lead = False
                out.append(card)
            elif st["kind"] == "gates":
                lead = False
                out.append({"kicker": "gate in", "kind": "gates", "trip": tr["n"], "system": st["to"], "gates": st["gates"],
                            "map": {"kind": "stop", "stop": True, "leg": -1, "index": 0,
                                    "from_id": st["to_id"], "to_id": st["to_id"]}})
            else:
                lead = False
                card = {"kicker": "load" if st["kind"] == "load" else "unload", "kind": st["kind"], "trip": tr["n"],
                        "system": st["at"], "sec": st.get("sec") if st["kind"] == "load" else st.get("sec", dest.get("sec")),
                        "region": "" if st["kind"] == "load" else st.get("region", dest.get("region", "")),
                        "map": {"kind": "stop", "stop": True, "leg": -1, "index": 0,
                                "from_id": st.get("at_id"), "to_id": st.get("at_id")}}
                card.update(_stop_fields(st))
                out.append(card)
            i += 1
    for n, c in enumerate(out):
        c["n"] = n
    return out


def _fit_text(fit: dict | None) -> str:
    """'3 economizers' when every pilot has the same fit, else 'A: ... · B: ...'."""
    if not fit:
        return ""
    labels = list(dict.fromkeys(fit.values()))
    return labels[0] if len(labels) == 1 else " · ".join(f"{n}: {v}" for n, v in fit.items())


def _stop_fields(st: dict) -> dict:
    if st["kind"] == "load":
        return {"refit": _fit_text(st.get("fits")), "structure": st.get("structure"), "type_id": st.get("type_id"), "place": st.get("place"),
                "m3": st["m3"], "per": st.get("per") or {}, "econ": st.get("econ") or [], "load": True}
    return {"m3": st["m3"], "unload": True}


def map_payload(db: Session, data: dict) -> tuple[dict | None, list[dict]]:
    """The plan on the jump map (empty legs out, loaded legs in, the trip home) and the
    map part of each timeline card, in the same order."""
    legs = [lg for tr in data.get("trips", []) for lg in tr["legs"] if lg[2].legs]
    if not legs:
        return None, []
    payload = map_data(db, legs, data.get("range") or 0)
    if payload is None:
        return None, []
    for leg, (_t, fit, _r) in zip(payload["legs"], legs):
        leg["cls"] = "fit-" + fit
    idx = {nd["id"]: i for i, nd in enumerate(payload["nodes"])}
    roles = {str(idx[s["system_id"]]): "pickup" for tr in data["trips"] for s in tr["stops"]
             if s.get("system_id") in idx}
    for d in (data.get("dests") or [data.get("dest_id")]):
        if d in idx:
            roles[str(idx[d])] = "end"
    payload["roles"] = roles
    return payload, [c["map"] for c in timeline(data)]


# ------------------------------------------------------------------ what goes in each JF

LIST_MAX_QTY = 300      # a stack this small is a hull-type item worth listing
LIST_MAX_LINES = 15     # a pickup with more kinds than this is too fine-grained to list
LIST_MIN_M3 = 10_000    # and a stack must be at least this big in total (not 250 afterburners)


def _listable(qty: float, unit: float) -> bool:
    return qty <= LIST_MAX_QTY and qty * unit >= LIST_MIN_M3


def _draw(pool: list | None, m3: float) -> list[list]:
    """Take about `m3` out of a pickup's items, bulkiest first, whole units only."""
    out, rem = [], m3
    for ln in pool or []:
        if rem <= 1e-6:
            break
        name, qty, unit = ln
        take = min(qty, int((rem + 1e-6) // unit)) if unit else qty
        if take > 0:
            ln[1] -= take
            rem -= take * unit
            out.append([name, take, unit])
    return out


def attach_manifests(db: Session, data: dict, stops: list[Stop], pilots: list[Profile],
                     taken: dict[int, float] | None = None) -> None:
    """For trips that carry a few bulky items ("20 Cerberus, 40 Falcon"), split them across
    the trip's JFs with the hull fit each needs, as on the bulk-haul page, so each JF can
    be loaded from a list. Pickups of hundreds of small items get no list, only a summary."""
    from app.services import jump as jsvc
    from app.services.assets import type_names
    from app.services.bulk_plan import VOLUMES_KEY
    vols = {int(k): v for k, v in (jsvc._get_json(db, VOLUMES_KEY, {}) or {}).items()}
    ids = {t for s in stops for t in s.items}
    names = type_names(db, ids) if ids else {}
    pools: dict[int, list] = {}
    for s in stops:
        lines = [[names.get(t, f"Type {t}"), int(q), float(u or vols.get(t, 0))] for t, (q, u) in s.items.items()]
        lines = [ln for ln in lines if ln[1] > 0 and ln[2] > 0]
        listable = [ln for ln in lines if _listable(ln[1], ln[2])]
        if not listable or len(listable) > LIST_MAX_LINES:
            continue
        pools[s.key] = sorted(lines, key=lambda ln: -ln[2])
    for k, m3 in (taken or {}).items():
        _draw(pools.get(k), m3)
    prof = {p.character_id: p for p in pilots}
    for tr in data.get("trips", []):
        if tr.get("kind") != "haul":
            continue
        drawn: list[list] = []
        for st in tr["steps"]:
            if st["kind"] == "load" and st.get("key") in pools:
                drawn += _draw(pools[st["key"]], st["m3"])
        if not drawn:
            continue
        haulers = [jsvc.Hauler(prof[j["id"]]) for j in tr["jfs"] if j["id"] in prof]
        merged: dict[str, list] = {}
        for name, qty, unit in drawn:
            row = merged.setdefault(name, [name, 0, unit])
            row[1] += qty
        fine = {n for n, q, u in merged.values() if not _listable(q, u)}
        plan = jsvc.plan_haul([jsvc.Item(n, q, u) for n, q, u in merged.values()], haulers)
        rows = []
        for ld in plan.loads:
            listed = [(n, q, m) for n, q, m in ld.items if n not in fine]
            other = [(n, q, m) for n, q, m in ld.items if n in fine]
            h = ld.hauler
            rows.append({"pilot": h.profile.name, "ship": h.profile.ship_name, "wave": ld.wave,
                         "fit": (f"{h.loaded_ore} ORE" + (f" + {jsvc.LOW_SLOTS - h.loaded_ore} econ" if h.loaded_ore < jsvc.LOW_SLOTS else "")),
                         "m3": round(ld.m3), "cap": round(h.capacity), "lines": listed,
                         "other": {"types": len(other), "m3": round(sum(m for _n, _q, m in other))} if other else None,
                         "clip": "\n".join(f"{n} {q}" for n, q, _m in listed)})
        if rows:
            tr["manifest"] = rows
