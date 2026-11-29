"""Stockpile restocking: watched places under their minimum, filled from places holding
more than their maximum (a haul), and whatever's left to buy."""
from __future__ import annotations

import json
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import AssetWatch, MfgTask, PlaceTarget

TASK_PREFIX = "Restock"


def plan(db: Session) -> list[dict]:
    """Per watched place that's short: [{watch_id, label, system, items: [{type_id, name,
    have, min, short, hauls: [{watch_id, label, qty}], buy}], haul_qty, buy_qty}]."""
    from app.services import assets as svc
    from app.services.mfg_supply import watch_system
    from app.web.routes.assets import _context, material_places
    targets = [t for t in db.scalars(select(PlaceTarget)) if t.min_qty]
    if not targets:
        return []
    places = material_places(db, "watched", _context(db))
    held: dict[int, dict[int, int]] = defaultdict(dict)       # type -> watch -> qty
    excess: dict[int, dict[int, int]] = defaultdict(dict)
    labels: dict[int, str] = {}
    for tid, rows in places.items():
        for r in rows:
            if r["watch_id"]:
                held[tid][r["watch_id"]] = r["qty"]
                labels[r["watch_id"]] = r["label"]
                if r["excess"]:
                    excess[tid][r["watch_id"]] = r["excess"]
    watches = {w.id: w for w in db.scalars(select(AssetWatch))}
    names = svc.type_names(db, {t.type_id for t in targets})
    by_place: dict[int, list[dict]] = defaultdict(list)
    for t in targets:
        if t.watch_id not in watches:
            continue
        have = held.get(t.type_id, {}).get(t.watch_id, 0)
        short = t.min_qty - have
        if short <= 0:
            continue
        hauls = []
        left = short
        for wid, spare in sorted(excess.get(t.type_id, {}).items(), key=lambda kv: -kv[1]):
            if wid == t.watch_id or left <= 0:
                continue
            take = min(spare, left)
            excess[t.type_id][wid] -= take        # don't promise the same spare twice
            hauls.append({"watch_id": wid, "label": labels.get(wid) or (watches[wid].label if wid in watches else ""),
                          "qty": take})
            left -= take
        by_place[t.watch_id].append({"type_id": t.type_id, "name": names.get(t.type_id, f"Type {t.type_id}"),
                                     "have": have, "min": t.min_qty, "short": short, "hauls": hauls,
                                     "buy": left})
    out = []
    for wid, items in by_place.items():
        w = watches[wid]
        out.append({"watch_id": wid, "label": w.label or labels.get(wid) or f"Watched place {wid}",
                    "system": watch_system(db, w), "items": sorted(items, key=lambda i: i["name"]),
                    "haul_qty": sum(h["qty"] for i in items for h in i["hauls"]),
                    "buy_qty": sum(i["buy"] for i in items)})
    return sorted(out, key=lambda p: p["label"])


def create_tasks(db: Session, places: list[dict] | None = None) -> int:
    """One haul task per (from, to) pair, unless an open restock task for it exists."""
    from app.services.mfg_supply import stock_by_place, watch_system
    places = plan(db) if places is None else places
    open_pairs = {(t.from_label, t.to_watch_id) for t in db.scalars(select(MfgTask).where(
        MfgTask.status == "open", MfgTask.title.like(f"{TASK_PREFIX}%")))}
    watches = {w.id: w for w in db.scalars(select(AssetWatch))}
    stock = stock_by_place(db)
    made = 0
    for p in places:
        moves: dict[int, list[dict]] = defaultdict(list)
        for i in p["items"]:
            for h in i["hauls"]:
                moves[h["watch_id"]].append({"type_id": i["type_id"], "name": i["name"], "qty": h["qty"]})
        for src, items in moves.items():
            w = watches.get(src)
            src_label = (w.label if w else "") or f"Watched place {src}"
            if (src_label[:200], p["watch_id"]) in open_pairs:
                continue
            here = stock.get(p["watch_id"], {})
            db.add(MfgTask(kind="haul", title=f"{TASK_PREFIX} {p['label']}"[:200], from_label=src_label[:200],
                           from_system=(watch_system(db, w) if w else "")[:64], to_label=p["label"][:200],
                           to_system=p["system"][:64], items=json.dumps(items), project="Stockpile restock",
                           created_at=utcnow(), to_watch_id=p["watch_id"],
                           baseline=json.dumps({str(i["type_id"]): here.get(i["type_id"], 0) for i in items})))
            made += 1
    return made
