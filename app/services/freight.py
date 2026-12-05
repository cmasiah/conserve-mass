"""The /freight and /freight_bulk quotes: parse what a person typed, check it, and price it with
the same planner-driven engine the Haul planner uses. Pure of Discord so it can be tested."""
from __future__ import annotations

import math
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import MapSystem
from app.services import jf_pricing

REGION = "Fountain"
MAX_M3 = 340_000                 # one jump freighter hold
SANITY_BULK_M3 = 50_000_000      # bulk has no real cap; this only stops a typo (an extra zero or three) from hanging the planner
CORP = "Conserve Mass"
EXPIRES, DAYS_TO_COMPLETE = "1 week", "7 days"
_SUFFIX = {"k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}


def parse_amount(text) -> float | None:
    """'340,000', '340,000.00', '340k', '123,345,678.00', '123m', '12b', '49.865.600' -> number."""
    t = re.sub(r"(isk|m3|m³|\s)", "", str(text or "").lower())
    if not t:
        return None
    mult = 1.0
    if t[-1] in _SUFFIX:
        mult, t = _SUFFIX[t[-1]], t[:-1]
    if not re.fullmatch(r"[\d.,]+", t):
        return None
    dots, commas = t.count("."), t.count(",")
    if dots and commas:                                       # the last separator is the decimal point
        dec = "." if t.rfind(".") > t.rfind(",") else ","
        t = t.replace("," if dec == "." else ".", "").replace(dec, ".")
    elif commas:                                              # 1,234 / 1,234,567 are thousands; 1,5 is a decimal
        t = t.replace(",", "") if commas > 1 or len(t.split(",")[1]) == 3 else t.replace(",", ".")
    elif dots > 1 or (dots == 1 and len(t.split(".")[1]) == 3 and mult == 1):   # 49.865.600 / 340.000
        t = t.replace(".", "")
    try:
        v = float(t) * mult
    except ValueError:
        return None
    return v if v >= 0 else None


def fountain_system(db: Session, name: str) -> MapSystem | None:
    n = (name or "").strip()
    if not n:
        return None
    return db.scalars(select(MapSystem).where(func.lower(MapSystem.name) == n.lower(),
                                              MapSystem.region_name == REGION)).first()


def fountain_names(db: Session, prefix: str = "", limit: int = 25) -> list[str]:
    stmt = select(MapSystem.name).where(MapSystem.region_name == REGION)
    if prefix.strip():
        stmt = stmt.where(func.lower(MapSystem.name).like(prefix.strip().lower() + "%"))
    return list(db.scalars(stmt.order_by(MapSystem.name).limit(limit)))


def fleet(db: Session) -> list | None:
    """The JFs you have set up: enabled pilots whose ship and skills the app can read. None if there
    are none, which prices with the reference Nomads instead."""
    from app.services import jump as jsvc
    crew = [p for p in jsvc.profiles(db, enabled_only=True) if p.ready]
    return crew or None


def crew_used(plan: dict | None) -> list[dict]:
    """The pilots the plan actually flies: ship, jumps, and isotopes burned (with the isotope's name)."""
    from app.services.jump import ISOTOPES
    who: dict[int, dict] = {}
    for tr in (plan or {}).get("trips", []):
        for j in tr.get("jfs") or []:
            who.setdefault(j["id"], {"pilot": j["pilot"], "ship": j.get("ship") or "JF", "jumps": 0,
                                     "isotopes": 0, "isotope": ""})
        for st in tr.get("steps", []):
            if st.get("kind") != "jump":
                continue
            for cid, units in (st.get("fuel") or {}).items():
                w = who.get(cid)
                if w is None:
                    continue
                w["jumps"] += 1
                w["isotopes"] += int(round(units))
                w["isotope"] = ISOTOPES.get((st.get("fuel_types") or {}).get(cid), w["isotope"] or "isotopes")
    return [w for w in who.values() if w["jumps"]]


def quote(db: Session, kind: str, pickup: str, destination: str, volume, collateral=None,
          pilots: list | None = None) -> dict:
    """kind 'courier' or 'bulk'. Returns the customer-facing numbers, or {'error': ...}."""
    bulk = kind == "bulk"
    a, b = fountain_system(db, pickup), fountain_system(db, destination)
    if a is None:
        return {"error": f"“{pickup}” isn't a Fountain system. Pick one from the list."}
    if b is None:
        return {"error": f"“{destination}” isn't a Fountain system. Pick one from the list."}
    m3 = parse_amount(volume)
    if not m3 or m3 <= 0:
        return {"error": "Volume must be a number, like 340,000 or 340k."}
    if not bulk and m3 > MAX_M3:
        return {"error": f"A courier is at most {MAX_M3:,.0f} m³; use /freight_bulk for more."}
    if bulk and m3 > SANITY_BULK_M3:
        return {"error": f"That's over {SANITY_BULK_M3:,.0f} m³ — check the volume."}
    coll = 0.0
    if not bulk:
        coll = parse_amount(collateral) if str(collateral or "").strip() else 0.0
        if coll is None:
            return {"error": "Collateral must be a number, like 123,345,678.00, 123m or 12b."}
    out = jf_pricing.quote_jobs(db, [(a.name, b.name, m3)], pilots=pilots, collateral_isk=coll,
                                contract_type="bulk" if bulk else "courier")
    if out is None:
        return {"error": "Pricing is switched off."}
    if out.get("error"):
        return {"error": out["error"]}
    q = out["quote"]
    reward = math.ceil(q["finalQuoteIsk"])
    fee = math.ceil(q.get("collateralFeeIsk") or 0)
    ly = 0.0
    if out.get("plan"):
        pk = jf_pricing.from_plan(out["plan"])[1]
        ly = max((p.loaded_ly for p in pk), default=0.0)
    disp = q.get("display") or {}
    return {"kind": kind, "pickup": a.name, "destination": b.name, "volume": m3, "collateral": coll,
            "ly": ly, "reward": reward, "collateral_fee": fee,
            "rate": (reward - fee) / m3,
            "list_price": math.ceil(disp["listPriceIsk"]) if disp else 0,
            "discount_pct": round(disp["discountPct"]) if disp else 0,
            "undercut_pct": round(jf_pricing.UNDERCUT * 100) if jf_pricing.FLAG_ANCHOR in q["flags"] else 0,
            "corp": CORP, "expires": EXPIRES, "days": DAYS_TO_COMPLETE,
            "internal": {"cost": q["totalTripCostIsk"], "profit": q["estimatedNetProfitIsk"],
                         "flags": q["flags"], "hulls": q.get("activeHullCount"),
                         "crew": crew_used(out.get("plan"))}}
