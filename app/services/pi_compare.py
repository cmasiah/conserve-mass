"""What one planet earns a day on each planetary good, after customs tax and inputs: dug up
and made on the planet itself, or made by a factory planet out of goods brought in."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import MarketBest, MarketPrice
from app.services import pi, pi_fit, pi_page

BASES = (("buy", "Jita buy"), ("split", "Split"), ("sell", "Jita sell"), ("home", "Home sell"))
# The five raws of each kind of planet.
FOUND = {"barren": ("Aqueous Liquids", "Base Metals", "Carbon Compounds", "Microorganisms", "Noble Metals"),
         "gas": ("Aqueous Liquids", "Base Metals", "Ionic Solutions", "Noble Gas", "Reactive Gas"),
         "ice": ("Aqueous Liquids", "Heavy Metals", "Microorganisms", "Noble Gas", "Planktic Colonies"),
         "lava": ("Base Metals", "Felsic Magma", "Heavy Metals", "Non-CS Crystals", "Suspended Plasma"),
         "oceanic": ("Aqueous Liquids", "Carbon Compounds", "Complex Organisms", "Microorganisms", "Planktic Colonies"),
         "plasma": ("Base Metals", "Heavy Metals", "Noble Metals", "Non-CS Crystals", "Suspended Plasma"),
         "storm": ("Aqueous Liquids", "Base Metals", "Ionic Solutions", "Noble Gas", "Suspended Plasma"),
         "temperate": ("Aqueous Liquids", "Autotrophs", "Carbon Compounds", "Complex Organisms", "Microorganisms")}
HIGH_TECH = ("barren", "temperate")     # the only planets that take a high-tech plant (P4)
RAW_H = 24_000                          # raw an hour a planet pulls, when none of yours says
P2_LINES = 10                           # P2 an hour of two advanced factories


def prices(db: Session, ids: set[int], basis: str, home: int | None) -> tuple[dict[int, float], datetime | None]:
    """({item: ISK}, when the oldest of them was read)."""
    if basis == "home":
        if not home:
            return {}, None
        rows = list(db.scalars(select(MarketBest).where(MarketBest.location_id == home, MarketBest.type_id.in_(ids))))
        return {r.type_id: r.best_sell for r in rows if r.best_sell}, min((pi._aware(r.updated_at) for r in rows if r.best_sell), default=None)
    out = {}
    for p in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids))):
        v = {"buy": p.jita_buy, "sell": p.jita_sell, "split": (p.jita_buy + p.jita_sell) / 2 if p.jita_buy and p.jita_sell else None}[basis]
        if v:
            out[p.type_id] = v
    at = db.scalar(select(func.min(MarketPrice.updated_at)).where(MarketPrice.type_id.in_(out)))
    return out, pi._aware(at) if at else None


def raw_an_hour(cols: list[dict], days: int) -> int:
    """What your own planets would pull on average with programs this long, all heads counted."""
    each = [sum(a["gives"] for a in pi_page.advice(c, days) if a["gives"]) for c in cols]
    each = [e for e in each if e > 0]
    if each:
        return round(sum(each) / len(each))
    return RAW_H


def rows(sch: dict[int, dict], names: dict[int, str], tiers: dict[int, int], vol: dict[int, float], price: dict[int, float],
         tax: float, days: int, raw_h: float, level: int = 5, pay: dict[int, float] | None = None) -> list[dict]:
    """One line for every good and way to make it, for one planet and one day. price: what the
    good sells for. pay: what its inputs cost to buy (the same prices when left out)."""
    pay = {t: v for t, v in (pay if pay is not None else price).items() if v}
    price = {t: v for t, v in price.items() if v}
    recipe = {s["out"]: s for s in sch.values()}
    base = {t: pi.BASE_COST[tiers.get(t, 0)] for t in {*recipe, *(t for s in sch.values() for t in s["in"])}}

    def line(t: int, how: str, planets: tuple, units: float, inputs: dict[int, float], n: int) -> dict:
        lacks = [names.get(x, str(x)) for x, at in ((t, price), *((i, pay) for i in inputs)) if not at.get(x)]
        value = units * price.get(t, 0)
        cost = sum(k * pay.get(x, 0) for x, k in inputs.items())
        duty = units * base[t] * tax / 100 + sum(k * base[x] * tax / 200 for x, k in inputs.items())
        m3 = units * vol.get(t, 0) + sum(k * vol.get(x, 0) for x, k in inputs.items())
        return {"id": t, "name": names.get(t, str(t)), "tier": tiers.get(t, 0), "how": how, "planets": planets, "units": units, "n": n,
                "value": value, "cost": cost, "tax": duty, "net": None if lacks else value - cost - duty, "m3": m3 * days, "lacks": lacks,
                "inputs": [(names.get(x, str(x)), round(k)) for x, k in inputs.items()]}
    out = []
    for t, s in recipe.items():
        tier = tiers.get(t, 0)
        if tier == 1:
            raw = next(iter(s["in"]))
            where = tuple(k for k, v in FOUND.items() if names.get(raw) in v)
            out.append(line(t, "dug", where, raw_h / pi.RAW_PER_P1 * 24, {}, 0))
            continue
        if tier == 2 and all(x in recipe for x in s["in"]):
            need = {names.get(next(iter(recipe[x]["in"]))) for x in s["in"]}
            where = tuple(k for k, v in FOUND.items() if need <= set(v))
            if where:
                made = min(P2_LINES, raw_h / len(need) / pi.RAW_PER_P1 / pi.P1_PER_P2)
                out.append(line(t, "dug", where, made * 24, {}, 2))
        an_h = {x: n * 3600 / s["cycle"] for x, n in s["in"].items()}
        n, _stores = pi_fit.factories(tier, sum(k * vol.get(x, 0) for x, k in an_h.items()), days, level)
        if n:
            out.append(line(t, "factory", HIGH_TECH if tier == 4 else tuple(FOUND), n * s["qty"] * 3600 / s["cycle"] * 24, {x: k * n * 24 for x, k in an_h.items()}, n))
    return sorted(out, key=lambda r: (r["net"] is None, -(r["net"] or 0)))


def yours(cols: list[dict], lines: list[dict]) -> list[dict]:
    """Your planets by kind and product beside the best P1 or P2 that kind of planet digs up
    and makes by itself, both worked out the same way. Only what you could switch."""
    dug = [r for r in lines if r["how"] == "dug" and r["net"] is not None]
    by_id = {r["id"]: r for r in dug}
    packs: dict[tuple, int] = defaultdict(int)
    for c in cols:
        if c["fc"] and len(c["fc"]["made"]) == 1 and not any(r.get("brought") for r in c["raws"]):
            packs[(c["planet"], next(iter(c["fc"]["made"])))] += 1
    out = []
    for (kind, t), n in packs.items():
        now = by_id.get(t)
        best = next((r for r in dug if kind in r["planets"]), None)
        if now and best:
            out.append({"planet": kind, "n": n, "now": now, "best": best, "gain": best["net"] - now["net"]})
    return sorted(out, key=lambda x: -x["gain"] * x["n"])


def build_needs(db: Session, ids: set[int], cols: list[dict], names: dict[int, str]) -> list[dict]:
    """Planetary goods your committed builds still take, beside what is in the watched hangars,
    on your pads, and made a day. Shortest first."""
    from app.services import planner
    builds = [b for b in planner.started(db) if not b["done"]]
    if not builds:
        return []
    need: dict[int, int] = defaultdict(int)
    for st in planner._standing(db, builds):
        for t, n in st["hold"].items():
            if t in ids:
                need[t] += n
    if not need:
        return []
    have = planner._hangars(db)
    pad: dict[int, int] = defaultdict(int)
    day: dict[int, float] = defaultdict(float)
    for c in cols:
        for g in c["take"]:
            pad[g["id"]] += g["units"]
        for t, n in (c["day"]["units"] if c["day"] else {}).items():
            day[t] += n
    out = []
    for t, n in need.items():
        short = max(0, n - have.get(t, 0))
        left = max(0, short - pad.get(t, 0))
        out.append({"id": t, "name": names.get(t, str(t)), "need": n, "have": min(n, have.get(t, 0)), "pad": pad.get(t, 0), "short": short,
                    "left": left, "day": round(day.get(t, 0)), "days": left / day[t] if left and day.get(t) else None})
    return sorted(out, key=lambda x: (-bool(x["left"]), -bool(x["short"]), x["name"]))
