"""What the Planets page shows, worked out from the colonies (pi.colonies) and their forecasts:
the days ahead, what needs you, one reset run a pilot, one planet close up, and the history."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import PiColony, PiVisit, SdeType, Setting, WalletJournal
from app.services import pi, pi_fit, pi_sim

SPAN = 96                             # hours on the timeline
SOON_H = 48                           # a planet that stops within this is on the list
PROGRAMS = (3, 4, 7)                  # days a reset can be planned for
DEST_KEY = "pi:dest"                  # {item: "sell" | "stock"}: where you put a product, when you chose
DELUGE_M3 = 30_000                    # its infrastructure hold; Upwell Hauler adds a tenth a level
SEG = {"e": "Extracting", "s": "From stock", "f": "Storage full", "x": "Stopped"}


def cycle_for(hours: float) -> int:
    """The cycle EVE gives an extractor program of this length, in seconds."""
    return 900 if hours <= 25 else 1800 if hours <= 50 else 3600 if hours <= 100 else 7200 if hours <= 200 else 14_400


def volumes(db: Session, ids: set[int]) -> dict[int, float]:
    return {t: v or 0.0 for t, v in db.execute(select(SdeType.type_id, SdeType.volume).where(SdeType.type_id.in_(ids)))} if ids else {}


def goods(c: dict, vol: dict[int, float], at: int | None = None) -> list[dict]:
    """The finished goods on a planet now (or at a later hour of its forecast)."""
    fc, held = c["fc"], defaultdict(float)
    for p in c["pins"]:
        for i in p.get("contents") or []:
            held[i["type_id"]] += i["amount"]
    if fc:
        k = min(pi_sim.HOURS, c["k"] if at is None else at)
        have = {t: held.get(t, 0) + row[k] for t, row in fc["made"].items()}
    else:                                    # not played forward: what EVE last showed of what its top factories make
        names = {f["name"] for f in c["factories"]}
        have = {t: n for t, n in held.items() if c["names"].get(t) in names}
    out = []
    for t, n in have.items():
        if n >= 1:
            net = c["price"].get(t, 0) - c["tax_isk"].get(t, 0)
            out.append({"id": t, "name": c["names"].get(t, str(t)), "units": int(n), "m3": n * vol.get(t, 0), "isk": n * net, "tax": n * c["tax_isk"].get(t, 0)})
    return sorted(out, key=lambda g: -g["isk"])


def advice(c: dict, days: int) -> list[dict]:
    """What to do with each raw when you reset the planet for this many days:
      do     "Restart", or "Leave off" while what is there lasts longer than that
      aim    the average an hour that uses up the stock and no more by the next visit
      gives  the average an hour the same heads would bring over that long (None: no extractor)
      fit    how that compares: ok | over | under"""
    hours = days * 24
    by_name: dict[str, list[dict]] = defaultdict(list)
    for p in c["pins"]:
        if p.get("product_type_id"):
            by_name[c["names"].get(p["product_type_id"], "")].append(p)
    out = []
    for r in c["raws"]:
        if not r["uses"] or r.get("brought"):
            continue
        aim = max(0.0, r["uses"] - r["stock"] / hours)
        cyc = cycle_for(hours)
        gives = [sum(pi.program(int(p["qty_per_cycle"]), cyc, hours * 3600 // cyc)) / hours for p in by_name.get(r["name"], []) if p.get("qty_per_cycle")]
        off = aim < r["uses"] * 0.1
        got = sum(gives) if gives else None
        out.append({"name": r["name"], "do": "Leave off" if off else "Restart", "aim": aim, "gives": got, "uses": r["uses"], "stock": r["stock"],
                    "days": r["stock"] / r["uses"] / 24,
                    "fit": "" if off or got is None else "over" if got > aim * 1.1 else "under" if got < aim * 0.9 else "ok"})
    return out


def bring(c: dict, days: int) -> list[dict]:
    """Goods a factory planet needs from you to run this many days."""
    return [{"name": r["name"], "units": int(n)} for r in c["raws"] if r.get("brought") and (n := r["uses"] * days * 24 - r["stock"]) >= 1]


def lane(c: dict, vol: dict[int, float], now: datetime) -> dict:
    """One planet on the timeline: its stretches (state, start %, width %), and for the visit
    line the ISK and m3 on the pad at every hour and the ISK an hour it makes at its best."""
    ends = [(e["end"] - now).total_seconds() / 3600 for e in c["extractors"] if e["end"] and e["state"] in ("ok", "soon")]
    last = max(ends, default=0)
    fc, k = c["fc"], c["k"]
    states = []
    for h in range(SPAN):
        if fc and fc["stop"] is not None and k + h >= fc["stop"]:
            s = "x"
        elif fc and fc["full"] is not None and k + h >= fc["full"]:
            s = "f"
        elif h < last:
            s = "e"
        else:
            s = "s" if fc else ""
        states.append(s)
    segs, start = [], 0
    for h in range(1, SPAN + 1):
        if h == SPAN or states[h] != states[start]:
            if states[start]:
                segs.append((states[start], round(start * 100 / SPAN, 2), round((h - start) * 100 / SPAN, 2)))
            start = h
    isk, m3, best = [], [], 0.0
    if fc:
        for h in range(0, SPAN + 1, 4):
            g = goods(c, vol, k + h)
            isk.append(round(sum(x["isk"] for x in g)))
            m3.append(round(sum(x["m3"] for x in g)))
        for t, row in fc["made"].items():
            per = max((row[min(pi_sim.HOURS, h + 24)] - row[h] for h in range(0, pi_sim.HOURS - 23, 6)), default=0) / 24
            best += per * (c["price"].get(t, 0) - c["tax_isk"].get(t, 0))
    return {"segs": segs, "isk": isk, "m3": m3, "best": round(best), "ends": round(min(ends), 1) if ends else None,
            "stop": c["runs"] if fc else None}


def needs(c: dict, best: float, days: int) -> dict | None:
    """The one line a planet gets on the list: the first thing that costs, else a program that
    has run out or is about to. None: leave it alone."""
    fc, k = c["fc"], c["k"]
    todo = [a["name"] for a in advice(c, days) if a["do"] == "Restart"]
    fix = ("Restart " + " + ".join(todo)) if todo else "Bring goods" if bring(c, days) else "Open it"
    full = fc["full"] - k if fc and fc["full"] is not None else None
    ended = any(e["state"] == "stopped" for e in c["extractors"])
    end = min(((e["left"].total_seconds() / 3600) for e in c["extractors"] if e["state"] in ("ok", "soon") and e["left"]), default=None)
    row = {"c": c, "loss": best * 24, "do": fix, "note": None}
    if c["state"] == "stopped":
        return {**row, "h": 0, "what": "Stopped", "cls": "neg", **({"do": "Take goods off"} if full is not None and full <= 0 else {})}
    if full is not None and full <= SOON_H and (c["runs"] is None or full <= c["runs"]):
        return {**row, "h": max(0, full), "what": "Full", "cls": "neg" if full < 12 else "warn", "do": "Take goods off"}
    if c["runs"] is not None and c["runs"] <= SOON_H:
        return {**row, "h": c["runs"], "what": "Stops", "cls": "neg" if c["runs"] < 12 else "warn"}
    if ended or (end is not None and end <= 12):
        return {**row, "h": 0 if ended else end, "what": "Program ended" if ended else "Program ends", "cls": "warn", "note": c["runs"] if fc else None, "later": True}
    return None


def destinations(db: Session) -> dict[int, str]:
    return {int(t): v for t, v in pi._json_setting(db, DEST_KEY).items()}


def set_destination(db: Session, type_id: int, to: str) -> None:
    mine = pi._json_setting(db, DEST_KEY)
    if to in ("sell", "stock"):
        mine[str(type_id)] = to
    row = db.get(Setting, DEST_KEY) or Setting(key=DEST_KEY, value="")
    row.value = json.dumps(mine)
    db.add(row)


def runs(pilots: list[dict], vol: dict[int, float], days: int, dest: dict[int, str], held: dict[int, int]) -> list[dict]:
    """One reset run a pilot: their planets system by system, what to restart and what to take,
    against their own Deluge. A product goes where you said; else to the stockpile while a
    committed build still needs it, and to the sale hangar otherwise."""
    out = []
    for r in pilots:
        stops, lists = [], {"sell": defaultdict(int), "stock": defaultdict(int)}
        for c in sorted(r["colonies"], key=lambda c: (c["system_name"], c["due"])):
            take = goods(c, vol)
            for g in take:
                g["to"] = dest.get(g["id"]) or ("stock" if held.get(g["id"]) else "sell")
                lists[g["to"]][g["name"]] += g["units"]
            stops.append({"c": c, "raws": advice(c, days), "bring": bring(c, days), "take": take, "m3": sum(g["m3"] for g in take)})
        hold = DELUGE_M3 * (1 + 0.1 * r["hauler"]) if r["hauler"] else 0
        m3 = sum(s["m3"] for s in stops)
        out.append({"r": r, "stops": stops, "m3": m3, "hold": hold, "pct": round(m3 * 100 / hold) if hold else None,
                    "loads": -(-m3 // hold) if hold else None, "isk": sum(g["isk"] for s in stops for g in s["take"]),
                    "tax": sum(g["tax"] for s in stops for g in s["take"]),
                    "lists": {k: "\n".join(f"{n}\t{u}" for n, u in sorted(v.items())) for k, v in lists.items()}})
    return out


def history(db: Session, led: dict, now: datetime, days: int = 30) -> dict:
    """The last days, one bar each, and every month with the customs tax the wallet shows."""
    first = (now - timedelta(days=days - 1)).date()
    bars = []
    for i in range(days):
        d = (first + timedelta(days=i)).isoformat()
        bars.append({"day": d, **(led["days"].get(d) or {"made": 0.0, "hauled": 0.0, "down_h": 0.0, "full_h": 0.0})})
    top = max((b["made"] for b in bars), default=0) or 1
    for b in bars:
        b["pct"] = round(b["made"] * 100 / top, 1)
    month = func.strftime("%Y-%m", WalletJournal.date)
    tax = dict(db.execute(select(month, func.sum(-WalletJournal.amount)).where(
        WalletJournal.owner_type == "character", WalletJournal.ref_type.in_(("planetary_export_tax", "planetary_import_tax"))).group_by(month)).tuples().all())
    return {"bars": bars, "months": [{"month": m, **v, "tax": tax.get(m, 0.0)} for m, v in led["months"].items()]}


def curve(c: dict, now: datetime, w: int = 560, h: int = 110) -> list[dict]:
    """Each program as a line: units an hour over its length, and where now is on it."""
    progs = [(e["product"], p) for p, e in ((pi.pull(x), {"product": c["names"].get(x.get("product_type_id"), "")}) for x in c["pins"] if x.get("product_type_id")) if p]
    top = max((max(p["units"]) * 3600 / p["cycle"] for _n, p in progs), default=1) or 1
    out = []
    for name, p in progs:
        n = len(p["units"])
        pts = " ".join(f"{round(i * w / max(1, n - 1), 1)},{round(h - u * 3600 / p['cycle'] / top * (h - 6), 1)}" for i, u in enumerate(p["units"]))
        gone = (now - p["start"]).total_seconds() / (p["end"] - p["start"]).total_seconds()
        out.append({"name": name, "points": pts, "now": round(min(1, max(0, gone)) * w, 1), "avg": p["avg"], "total": p["total"], "end": p["end"], "live": p["end"] > now})
    return out


def close_up(db: Session, c: dict, now: datetime) -> dict:
    """One planet for its window: every good on it, step by step, its programs and past visits."""
    fc, k = c["fc"], c["k"]
    steps: list[list[dict]] = []
    if fc:
        tiers = c["tiers"]
        every = {**{t: ("in", n) for t, n in fc["need"].items()}, **{t: ("out", None) for t in fc["made"]}}
        held = {g["id"]: g["units"] for g in goods(c, {})}
        for tier in sorted({tiers.get(t, 0) for t in every}):
            col = []
            for t, (kind, need) in every.items():
                if tiers.get(t, 0) == tier:
                    short = fc["short"].get(t)
                    col.append({"name": c["names"].get(t, str(t)), "now": held.get(t, 0) if kind == "out" else fc["stock"][t][k], "need": need,
                                "lasts": max(0, short - k) if short is not None else None, "out": kind == "out"})
            steps.append(sorted(col, key=lambda x: x["name"]))
    col: PiColony = c["colony"]
    past = list(db.scalars(select(PiVisit).where(PiVisit.character_id == col.character_id, PiVisit.planet_id == col.planet_id, PiVisit.made.is_not(None))
                           .order_by(PiVisit.seen_at.desc()).limit(5)))
    return {"steps": steps, "curve": curve(c, now), "visits": past, **setup(db, c)}


def setup(db: Session, c: dict) -> dict:
    """What the colony uses of its command center, and the colony as a template to copy."""
    from app.services.sde import PI_KEY
    col, sch = c["colony"], pi.recipes(db)
    listed = {int(k): v for k, v in (pi._json_setting(db, PI_KEY).get("pins") or {}).items()}
    kinds = {}
    for p in c["pins"]:
        name = c["names"].get(p.get("type_id"), "")
        kind = (listed.get(p.get("type_id")) or [None])[0] or pi.pin_kind(name, p)
        kinds[p.get("type_id")] = pi_fit.factory_kind(name) if kind == "factory" else "launchpad" if kind == "spaceport" else kind
    layout = json.loads(col.layout or "{}")
    fit = pi_fit.load(c["pins"], layout.get("links") or [], col.upgrade_level, c["radius"], kinds,
                      {t: (v[2], v[3]) for t, v in listed.items() if len(v) >= 4})
    made = ", ".join(sorted(c["names"].get(t, "") for t in c["fc"]["made"])) if c["fc"] else ""
    text = pi_fit.template(c["pins"], layout, col.upgrade_level, c["radius"], c["planet_id"], " ".join(x for x in (c["planet"].title(), made) if x),
                           sch, {t for t, k in kinds.items() if k == "command"}) if layout.get("routes") else None
    return {"fit": fit, "template": text}
