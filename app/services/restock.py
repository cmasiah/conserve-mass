"""Stockpile restocking: watched places under their minimum, filled from other watched places
that hold more than their own minimum (a haul, same system first), and whatever is left to buy.
Nothing is stored: the plan is worked out from the stock each time, so a haul that arrives or a
purchase made on the spot takes the line away by itself."""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AssetWatch, PlaceTarget, SdeType

MOVE_BASE = 1_000_000          # a move's number: place it fills × MOVE_BASE + place it comes from


def plan(db: Session) -> list[dict]:
    """Per watched place that's short: [{watch_id, label, system, items: [{type_id, name,
    have, min, short, hauls: [{watch_id, label, system, local, qty}], buy}], haul_qty, buy_qty}].
    A place gives what it holds above its own minimum (all of it with none set). A place in the
    same system gives first: that is a freighter trip, not a jump freighter's."""
    from app.services import assets as svc
    from app.services.mfg_supply import watch_system
    from app.web.routes.assets import _context, material_places
    targets = [t for t in db.scalars(select(PlaceTarget)) if t.min_qty]
    if not targets:
        return []
    places = material_places(db, "watched", _context(db))
    held: dict[int, dict[int, int]] = defaultdict(dict)       # type -> watch -> qty
    spare: dict[int, dict[int, int]] = defaultdict(dict)
    labels: dict[int, str] = {}
    for tid, rows in places.items():
        for r in rows:
            if r["watch_id"]:
                held[tid][r["watch_id"]] = r["qty"]
                labels[r["watch_id"]] = r["label"]
                over = r["qty"] - (r["min_qty"] or 0)
                if over > 0:
                    spare[tid][r["watch_id"]] = over
    watches = {w.id: w for w in db.scalars(select(AssetWatch))}
    system = {wid: watch_system(db, w) for wid, w in watches.items()}
    names = svc.type_names(db, {t.type_id for t in targets})
    by_place: dict[int, list[dict]] = defaultdict(list)
    for t in targets:
        if t.watch_id not in watches:
            continue
        have = held.get(t.type_id, {}).get(t.watch_id, 0)
        short = t.min_qty - have
        if short <= 0:
            continue
        here = system.get(t.watch_id) or ""
        hauls = []
        left = short
        for wid, over in sorted(spare.get(t.type_id, {}).items(),
                                key=lambda kv: (not (here and system.get(kv[0]) == here), -kv[1])):
            if wid == t.watch_id or left <= 0 or over <= 0:
                continue
            take = min(over, left)
            spare[t.type_id][wid] -= take         # don't promise the same spare twice
            hauls.append({"watch_id": wid, "label": labels.get(wid) or (watches[wid].label if wid in watches else ""),
                          "system": system.get(wid) or "", "local": bool(here and system.get(wid) == here), "qty": take})
            left -= take
        by_place[t.watch_id].append({"type_id": t.type_id, "name": names.get(t.type_id, f"Type {t.type_id}"),
                                     "have": have, "min": t.min_qty, "short": short, "hauls": hauls,
                                     "buy": left})
    out = []
    for wid, items in by_place.items():
        w = watches[wid]
        out.append({"watch_id": wid, "label": w.label or labels.get(wid) or f"Watched place {wid}",
                    "system": system.get(wid) or "", "items": sorted(items, key=lambda i: i["name"]),
                    "haul_qty": sum(h["qty"] for i in items for h in i["hauls"]),
                    "buy_qty": sum(i["buy"] for i in items)})
    return sorted(out, key=lambda p: p["label"])


def moves(db: Session, places: list[dict] | None = None) -> list[dict]:
    """The plan's hauls as trips, one for each pair of places: [{id, to, to_system, frm,
    frm_system, local, items: [{type_id, name, qty, m3}], m3}]. `id` names the pair, so a card
    for it on the Command Center keeps its address while the trip is still needed."""
    places = plan(db) if places is None else places
    trips: dict[tuple[int, int], dict] = {}
    for p in places:
        for i in p["items"]:
            for h in i["hauls"]:
                trip = trips.setdefault((p["watch_id"], h["watch_id"]), {
                    "id": p["watch_id"] * MOVE_BASE + h["watch_id"], "to": p["label"], "to_system": p["system"],
                    "frm": h["label"], "frm_system": h["system"], "local": h["local"], "items": [], "m3": 0.0})
                trip["items"].append({"type_id": i["type_id"], "name": i["name"], "qty": h["qty"], "m3": 0.0})
    types = {i["type_id"] for trip in trips.values() for i in trip["items"]}
    volume = {t: float(pv or v or 0.0) for t, pv, v in db.execute(
        select(SdeType.type_id, SdeType.packaged_volume, SdeType.volume).where(SdeType.type_id.in_(types)))} if types else {}
    for trip in trips.values():
        for i in trip["items"]:
            i["m3"] = i["qty"] * volume.get(i["type_id"], 0.0)
        trip["m3"] = sum(i["m3"] for i in trip["items"])
    return sorted(trips.values(), key=lambda t: (not t["local"], t["to"], t["frm"]))
