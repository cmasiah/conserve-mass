"""What goes in which hold: packing a bulk pickup's real items into jump freighter loads.

Items come whole. A packaged battleship is 50,000 m³ and can't be split between two hulls,
so a pickup of ships may need more loads (and never fills a hold to the last m³) than its
volume alone suggests. Small things (anything under LUMP_M3 a unit) are treated as loose
filler: they top up whatever room is left, and are never itemised.

- lumps(): a pickup's items, split into whole units to place and loose filler.
- pack(): fills holds one after another, biggest units first, then the filler.
- planned_m3(): the volume to plan the pickup with, so the planner makes as many loads as
  the packing needs (every load but the last counted as full).
- checklist(): fits the packed loads onto the plan's load steps: per hull, what it takes.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

LUMP_M3 = 2_500.0          # a frigate packaged: anything this big a unit is placed whole
ITEMISE_UP_TO = 12         # a hold lists its lumps when there are this many kinds or fewer


@dataclass
class Hold:
    capacity: float
    lumps: Counter = field(default_factory=Counter)      # type id -> units
    m3: float = 0.0
    filler: float = 0.0                                  # loose small items, m³

    @property
    def room(self) -> float:
        return self.capacity - self.m3


def lumps(rows: list[tuple[int, float, int]]) -> tuple[list[tuple[int, float, int]], float]:
    """rows: (type id, unit m³, units). Returns ([(type id, unit m³, units)] to place whole,
    loose filler m³)."""
    whole, loose = [], 0.0
    for tid, unit, qty in rows:
        if unit >= LUMP_M3:
            whole.append((tid, unit, qty))
        else:
            loose += unit * qty
    return whole, loose


def pack(whole: list[tuple[int, float, int]], loose: float, capacities) -> tuple[list[Hold], float]:
    """Fill holds in order (`capacities` yields each next hold's size): each takes the biggest
    units that still fit, then loose filler up to the brim. Returns the holds used and what
    could not be placed (m³) when the capacities ran out."""
    units = sorted(((tid, unit) for tid, unit, qty in whole for _ in range(qty)), key=lambda u: -u[1])
    holds: list[Hold] = []
    caps = iter(capacities)
    while units or loose > 1e-6:
        try:
            cap = next(caps)
        except StopIteration:
            return holds, sum(u for _t, u in units) + loose
        h = Hold(cap)
        rest = []
        for tid, unit in units:
            if unit <= h.room + 1e-6:
                h.lumps[tid] += 1
                h.m3 += unit
            else:
                rest.append((tid, unit))
        units = rest
        take = min(loose, h.room)
        h.filler, h.m3, loose = take, h.m3 + take, loose - take
        if h.m3 <= 1e-6:                                          # nothing fits this hold at all
            return holds, sum(u for _t, u in units) + loose
        holds.append(h)
    return holds, 0.0


def repeat(cap: float):
    while True:
        yield cap


def planned_m3(whole, loose: float, cap: float) -> float:
    """The volume to plan with so the planner makes as many loads as the packing needs."""
    holds, _left = pack(whole, loose, repeat(cap))
    if len(holds) <= 1:
        return sum(h.m3 for h in holds)
    return (len(holds) - 1) * cap + holds[-1].m3


def checklist(holds_by_step: list[tuple[dict, str, float]], whole, loose: float,
              names: dict[int, str]) -> float:
    """Pack into the plan's own load slots, in order: [(step, pilot name, hold m³)]. Sets on
    each step `m3[pilot]` to what really goes aboard and `cargo[pilot]` to the units to load
    (when there are lumps). Returns m³ that did not fit (0 when the plan has room)."""
    holds, left = pack(whole, loose, (cap for _st, _name, cap in holds_by_step))
    itemise = bool(whole)
    for (st, name, _cap), h in zip(holds_by_step, holds + [None] * len(holds_by_step)):
        if h is None:
            st["m3"].pop(name, None)                              # the packing needed fewer loads
            continue
        st["m3"][name] = h.m3
        if itemise:
            lines = [(names.get(t, f"Type {t}"), n) for t, n in sorted(h.lumps.items(), key=lambda kv: (-kv[1], kv[0]))]
            st.setdefault("cargo", {})[name] = {"lines": lines[:ITEMISE_UP_TO], "more": max(0, len(lines) - ITEMISE_UP_TO),
                                                 "filler": h.filler}
    return left
