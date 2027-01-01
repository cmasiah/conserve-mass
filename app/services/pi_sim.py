"""One planetary colony played forward from what EVE last showed.

ESI gives a colony as it was when you last opened it in game, and nothing changes there until
you open it again. So what happens in between is worked out once, when a colony is read, and
kept with it (PiColony.forecast); a page only looks up the hour it is.

How a colony runs, as played here:
  * an extractor delivers at the end of every cycle, by CCP's yield formula (pi.program);
  * a factory takes a cycle's goods from its own buffer when it starts, turns them out when the
    cycle ends, and starts again as soon as its buffer is full;
  * goods only move along routes. A store hands them to the factories routed from it as soon as
    they have room for them; what does not fit in a store is lost.
Where several factories draw on the same goods the order is by pin, which EVE does not promise:
the totals hold, which of two short factories runs does not.
"""
from __future__ import annotations

import heapq
from datetime import datetime

HOURS = 14 * 24                    # how far ahead a colony is played
QUIET_H = 6                        # output looked at together, so a long cycle is no gap
STAYS_H = 24                       # and it stays that way this long: a planet starting up from nothing has not stopped
VERSION = 1


def play(pins: list[dict], routes: list[list], sch: dict[int, dict], kinds: dict[int, tuple[str, float]],
         volumes: dict[int, float], programs: dict[int, dict], seen: datetime, hours: int = HOURS) -> dict | None:
    """pins: as stored (market._trim_pin). routes: [source pin, destination pin, item, units].
    sch: {schematic: {cycle, out, qty, in: {item: units}}}. kinds: {structure type: (kind, m3)}.
    programs: {pin: {start, cycle, units}} of the extractors (pi.pull). seen: when EVE showed it.

    -> {"made": {finished item: units made by the end of each hour, added up},
        "stock": {item used here: units there at each hour}, "fill": {store pin: % full at each hour},
        "need": {item: units an hour the factories take}, "short": {item: first hour its factories
        get under half of that for a day}, "brought": {item: units an hour} (used here, not made or pulled here),
        "stop": hour the finished goods stop coming, "full": hour goods start being lost};
       None when the colony can't be played (a factory whose recipe is not known, or no routes)."""
    fac: dict[int, dict] = {}
    stores: dict[int, dict] = {}
    pulls: dict[int, int] = {}
    for p in pins:
        pid = p.get("pin_id")
        if p.get("product_type_id"):
            pulls[pid] = p["product_type_id"]
        elif p.get("schematic_id"):
            s = sch.get(p["schematic_id"])
            if not s or not s.get("in") or not s.get("out") or not s.get("cycle"):
                return None
            fac[pid] = {"s": s, "buf": {i["type_id"]: i["amount"] for i in p.get("contents") or []}, "on": False}
        else:
            kind, cap = kinds.get(p.get("type_id"), ("other", 0.0))
            if cap > 0:
                goods = {i["type_id"]: float(i["amount"]) for i in p.get("contents") or []}
                stores[pid] = {"kind": kind, "cap": cap, "has": goods, "m3": sum(volumes.get(t, 0) * n for t, n in goods.items())}
    if not routes or not stores or not (fac or pulls):
        return None
    out: dict[tuple[int, int], list[tuple[int, float]]] = {}       # (source, item) -> [(destination, units)]
    into: dict[int, list[tuple[int, int]]] = {}                    # factory -> [(store, item)]
    fed_by: dict[int, list[int]] = {}                              # store -> factories it feeds
    for src, dst, tid, qty, *_way in routes:
        if src in stores and dst in fac:
            into.setdefault(dst, []).append((src, tid))
            if dst not in fed_by.setdefault(src, []):
                fed_by[src].append(dst)
        elif src in fac or src in pulls:
            out.setdefault((src, tid), []).append((dst, float(qty or 1)))
    for lst in fed_by.values():
        lst.sort()
    need: dict[int, float] = {}
    for f in fac.values():
        for t, n in f["s"]["in"].items():
            need[t] = need.get(t, 0) + n * 3600 / f["s"]["cycle"]
    makes = {f["s"]["out"] for f in fac.values()} | set(pulls.values())
    finished = {t for t in makes if t not in need}
    full_rate = {t: sum(f["s"]["qty"] * 3600 / f["s"]["cycle"] for f in fac.values() if f["s"]["out"] == t) for t in finished}

    made = {t: [0] for t in finished}
    stock: dict[int, list[int]] = {t: [] for t in need}
    fill: dict[int, list[int]] = {pid: [] for pid, s in stores.items() if s["kind"] != "command"}
    took = {t: [0.0] * hours for t in need}
    total = {t: 0.0 for t in finished}
    lost_at: int | None = None
    heap: list[tuple[float, int, int]] = []                        # (seconds from seen, order, pin)
    order = 0
    hour = 0

    def there(t: int) -> float:
        return sum(s["has"].get(t, 0) for s in stores.values()) + sum(f["buf"].get(t, 0) for f in fac.values())

    def note() -> None:
        for t, row in stock.items():
            row.append(round(there(t)))
        for pid, row in fill.items():
            row.append(min(100, round(stores[pid]["m3"] * 100 / stores[pid]["cap"])))

    def draw(pid: int) -> None:
        f = fac[pid]
        for src, t in into.get(pid, ()):
            lack = f["s"]["in"].get(t, 0) - f["buf"].get(t, 0)
            has = stores[src]["has"].get(t, 0)
            if lack > 0 and has > 0:
                n = min(lack, has)
                stores[src]["has"][t] = has - n
                stores[src]["m3"] -= n * volumes.get(t, 0)
                f["buf"][t] = f["buf"].get(t, 0) + n

    def begin(pid: int, at: float) -> None:
        nonlocal order
        f = fac[pid]
        draw(pid)
        if f["on"] or any(f["buf"].get(t, 0) < n for t, n in f["s"]["in"].items()):
            return
        for t, n in f["s"]["in"].items():
            f["buf"][t] -= n
            took[t][min(hours - 1, int(at // 3600))] += n
        f["on"] = True
        order += 1
        heapq.heappush(heap, (at + f["s"]["cycle"], order, pid))
        draw(pid)

    def deliver(src: int, t: int, units: float, at: float) -> None:
        nonlocal lost_at
        to = out.get((src, t), ())
        whole = sum(q for _d, q in to)
        rest = units
        woken: list[int] = []
        for dst, q in to:
            part = units * q / whole
            if dst in stores:
                s, v = stores[dst], volumes.get(t, 0)
                got = min(part, max(0.0, (s["cap"] - s["m3"]) / v)) if v else part
                s["has"][t] = s["has"].get(t, 0) + got
                s["m3"] += got * v
                woken += fed_by.get(dst, ())
            elif dst in fac:
                got = min(part, max(0.0, fac[dst]["s"]["in"].get(t, 0) - fac[dst]["buf"].get(t, 0)))
                fac[dst]["buf"][t] = fac[dst]["buf"].get(t, 0) + got
                woken.append(dst)
            else:
                continue
            rest -= got
            if t in total:
                total[t] += got
        if rest > units * 0.01 and lost_at is None and to:
            lost_at = int(at // 3600)
        for pid in woken:
            if not fac[pid]["on"]:
                begin(pid, at)
            else:
                draw(pid)

    for p in pins:                                                  # what was running when EVE last showed it
        pid = p.get("pin_id")
        if pid in fac and p.get("_began") is not None and 0 <= -p["_began"] < fac[pid]["s"]["cycle"]:
            fac[pid]["on"] = True
            order += 1
            heapq.heappush(heap, (p["_began"] + fac[pid]["s"]["cycle"], order, pid))
    for pid, pr in programs.items():
        at = (pr["start"] - seen).total_seconds()
        for i in range(len(pr["units"])):
            if at + (i + 1) * pr["cycle"] > 0:
                order += 1
                heapq.heappush(heap, (at + (i + 1) * pr["cycle"], order, pid))
                break
    note()
    for pid in sorted(fac):
        if not fac[pid]["on"]:
            begin(pid, 0.0)
    while hour < hours:
        at = heap[0][0] if heap else float("inf")
        while hour < hours and at > (hour + 1) * 3600:             # nothing more happens in this hour
            hour += 1
            for t in finished:
                made[t].append(round(total[t]))
            note()
        if hour >= hours or not heap:
            break
        at, _o, pid = heapq.heappop(heap)
        if pid in fac:
            f = fac[pid]
            f["on"] = False
            deliver(pid, f["s"]["out"], f["s"]["qty"], at)
            begin(pid, at)
        else:
            pr = programs[pid]
            i = round((at - (pr["start"] - seen).total_seconds()) / pr["cycle"])
            deliver(pid, pulls[pid], pr["units"][i - 1], at)
            if i < len(pr["units"]):
                order += 1
                heapq.heappush(heap, (at + pr["cycle"], order, pid))

    def quiet_from() -> int | None:
        """The first hour after which the next six, and the whole next day, bring under a quarter of
        what the factories can make (nothing at all, on a planet without factories)."""
        def quiet(h: int, span: int) -> bool:
            to = min(hours, h + span)
            return all(made[t][to] - made[t][h] <= full_rate[t] * (to - h) / 4 for t in finished)
        h = next((h for h in range(0, hours - QUIET_H + 1) if quiet(h, QUIET_H) and quiet(h, STAYS_H)), None)
        while h is not None and h < hours and not quiet(h, 1):       # to the hour it really ends
            h += 1
        return h

    def thin(t: int, h: int, span: int) -> bool:
        row = took[t][h:h + span]
        return sum(row) < need[t] * len(row) / 2
    short = {}
    for t, n in need.items():
        for h in range(0, hours - QUIET_H + 1):
            if thin(t, h, QUIET_H) and thin(t, h, STAYS_H) and stock[t][h] < n:
                while h < hours and not thin(t, h, 1):
                    h += 1
                short[t] = h
                break
    return {"v": VERSION, "made": made, "stock": stock, "fill": fill, "need": need, "short": short,
            "brought": {t: n for t, n in need.items() if t not in makes}, "stop": quiet_from() if finished else 0, "full": lost_at}
