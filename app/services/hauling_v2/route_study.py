"""Hauling v2 route study: every route in Fountain, priced by the real engine, beside the
competitor.

Every pickup → drop pair of Fountain systems (both directions: the trip from home differs) is
quoted as a courier at each load class's full hold, the same way /freight quotes it: the
standalone round trip from home over the real star map and today's isotope prices, with your
fleet (or the reference Nomad), your settings and the undercut / floor rules. The competitor is
the model (their rate per m3 plus their add-ons), not the real quotes on file, so every route is
compared on the same footing; a real quote, where there is one, is kept beside it.

It takes minutes, so it runs in the background (one at a time) and the result is kept until the
next run. Rows are kept compact: [pickup, drop, ly, class, m3, price, competitor, fuel, floor,
rule, real quote or 0, and that quote's m3, direction, date and note].
"""
from __future__ import annotations

import asyncio
import logging
import statistics
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.services import jump
from app.services.hauling_v2 import competitors, pricing

log = logging.getLogger(__name__)

RESULT_KEY = "hv2:route_study"
REGION = "Fountain"
TOP = 0.10                     # the top and bottom tenth are the outliers worth asking the competitor about
_state: dict = {"running": False, "done": 0, "total": 0, "error": None}
_task: asyncio.Task | None = None
I = {k: n for n, k in enumerate(("frm", "to", "ly", "cls", "m3", "price", "comp", "fuel", "floor", "rule", "real",
                                  "real_m3", "real_dir", "real_on", "real_note"))}


def volumes(s: pricing.Settings) -> list[tuple[int, float]]:
    """(class, m3): each load class at a full hold, never past the courier limit."""
    return [(i + 1, min(limit, s.courier_max_m3)) for i, limit in enumerate(s.load_limits)]


def compute(db: Session, progress=None) -> dict:
    """Quote every Fountain route at every load class. Blocking: run it off the event loop."""
    from app.models import MapSystem
    from app.services.hauling_v2.planner import Courier, PlanError
    from app.services.hauling_v2.quoting import planner_for
    s = pricing.load_settings(db)
    blocked = set(jump.jammed(db))                     # incursions and cyno jammers: never quoted, so not studied
    every = list(db.scalars(select(MapSystem).where(MapSystem.region_name == REGION).order_by(MapSystem.name)))
    systems = [m for m in every if m.system_id not in blocked]
    if len(systems) < 2:
        raise ValueError("The star map isn't loaded: download it on Setup → Map first.")
    planner, stand_in = planner_for(db, s)
    hub = jump.find_system(db, s.comp_hub)
    real = competitors.saved_details(db)
    vols = volumes(s)
    pairs = [(a, b) for a in systems for b in systems if a.system_id != b.system_id]
    rows, skipped = [], 0
    for n, (a, b) in enumerate(pairs):
        if progress and n % 50 == 0:
            progress(n, len(pairs))
        route = pricing.Route(a.name, b.name, jump.ly(a, b), jump.ly(hub, a) if hub is not None else 0.0)
        if pricing.home_to_home(route, s):
            continue
        rq = real.get(pricing._rk(a.name, b.name))
        quoted = [round(rq.price), round(rq.m3 or 0), f"{rq.from_system} → {rq.to_system}",
                  rq.quoted_on.isoformat() if rq.quoted_on else "", rq.note or ""] if rq else [0, 0, "", "", ""]
        for cls, m3 in vols:
            try:
                plan = planner.standalone(Courier("study", a.system_id, b.system_id, m3))
            except PlanError:
                skipped += 1
                continue
            q = pricing.courier_quote(route, m3, plan.isk, s=s)     # no real quotes: the model, everywhere
            if q.refusal:
                continue
            rows.append([a.name, b.name, round(route.ly, 2), cls, m3, round(q.price), round(q.competitor),
                         round(plan.isk), round(q.floor), q.rule, *quoted])
    if progress:
        progress(len(pairs), len(pairs))
    return {"at": utcnow().isoformat(), "rows": rows, "skipped": skipped, "systems": len(systems),
            "blocked": [m.name for m in every if m.system_id in blocked],
            "stand_in": stand_in, "settings": {"undercut": s.undercut, "min_profit": s.min_profit,
                                               "comp_rate_m3": s.comp_rate_m3, "home": s.home}}


def _run_blocking() -> None:
    def progress(done: int, total: int) -> None:
        _state.update(done=done, total=total)
    try:
        with session_scope() as db:
            result = compute(db, progress)
        with session_scope() as db:
            jump._set_json(db, RESULT_KEY, result)
            db.commit()
        _state["error"] = None
    except Exception as e:  # noqa: BLE001 — shown on the page
        log.exception("Route study failed")
        _state["error"] = str(e)[:300]
    finally:
        _state["running"] = False


def start() -> bool:
    """Start a run in the background. False when one is already running."""
    global _task
    if _state["running"]:
        return False
    _state.update(running=True, done=0, total=0, error=None)
    _task = asyncio.get_running_loop().create_task(asyncio.to_thread(_run_blocking))
    return True


def state() -> dict:
    return dict(_state)


def result(db: Session) -> dict | None:
    return jump._get_json(db, RESULT_KEY, None)


# ------------------------------------------------------------------ reading a result

def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, max(0, int(round(q * (len(values) - 1)))))]


def summary(res: dict, cls: int | None = None) -> dict:
    """The study at one load class (the fullest by default): how your ISK/m3 is spread, how
    often you sit on the floor, how you compare with the competitor, the margin over fuel, and
    the top and bottom tenth of routes by your ISK/m3."""
    rows = res.get("rows") or []
    classes = sorted({r[I["cls"]] for r in rows})
    cls = cls if cls in classes else (classes[-1] if classes else None)
    mine = [r for r in rows if r[I["cls"]] == cls]
    per = [r[I["price"]] / r[I["m3"]] for r in mine]
    comp = [r[I["comp"]] / r[I["m3"]] for r in mine]
    margin = [r[I["price"]] - r[I["fuel"]] for r in mine]
    n = len(mine)
    order = sorted(mine, key=lambda r: r[I["price"]] / r[I["m3"]])
    k = max(1, int(round(n * TOP))) if n else 0

    def view(r: list) -> dict:
        return {"frm": r[I["frm"]], "to": r[I["to"]], "ly": r[I["ly"]], "m3": r[I["m3"]], "price": r[I["price"]],
                "isk_m3": r[I["price"]] / r[I["m3"]], "comp": r[I["comp"]], "comp_m3": r[I["comp"]] / r[I["m3"]],
                "fuel": r[I["fuel"]], "margin": r[I["price"]] - r[I["fuel"]], "rule": r[I["rule"]],
                "real": r[I["real"]], "real_m3": r[I["real_m3"]] if len(r) > I["real_m3"] else 0,
                "real_dir": r[I["real_dir"]] if len(r) > I["real_dir"] else "", "vs": (r[I["price"]] / r[I["comp"]] - 1) if r[I["comp"]] else None}
    buckets: dict[int, int] = {}
    for v in per:
        b = int(v // 10 * 10)
        buckets[b] = buckets.get(b, 0) + 1
    return {
        "classes": classes, "cls": cls, "n": n, "m3": mine[0][I["m3"]] if mine else 0,
        "median": statistics.median(per) if per else 0.0, "p10": _pct(per, .1), "p90": _pct(per, .9),
        "comp_median": statistics.median(comp) if comp else 0.0,
        "floor_share": sum(1 for r in mine if r[I["rule"]] in (pricing.RULE_FLOOR, pricing.RULE_LIFTED)) / n if n else 0.0,
        "under_comp": sum(1 for r in mine if r[I["price"]] < r[I["comp"]]) / n if n else 0.0,
        "losing": sum(1 for m in margin if m < 0), "min_margin": min(margin) if margin else 0.0,
        "near_target": sum(1 for v in per if 140 <= v <= 160) / n if n else 0.0,
        "low": [view(r) for r in order[:k]], "high": [view(r) for r in reversed(order[-k:])] if k else [],
        "buckets": sorted(buckets.items()),
        "at": datetime.fromisoformat(res["at"]) if res.get("at") else None,
        "stand_in": res.get("stand_in"), "skipped": res.get("skipped", 0), "systems": res.get("systems", 0),
        "blocked": res.get("blocked") or [],
    }


def csv_text(res: dict) -> str:
    """Every route at every load class. The real competitor quote (where there is one) comes
    with the load it was quoted at, its ISK/m3, which way it was asked, when, and its note: a
    price alone can't be compared. Studies run before those were kept leave them blank."""
    import csv
    import io
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["pickup", "drop", "ly", "load class", "m3", "your price", "your isk/m3", "competitor (model)",
                "competitor isk/m3", "fuel", "floor", "rule", "real competitor quote", "real quote m3",
                "real quote isk/m3", "real quote asked as", "real quote date", "real quote note"])
    for r in res.get("rows") or []:
        r = list(r) + [0, 0, "", "", ""][max(0, len(r) - 11):]               # older studies: no quote details
        real, real_m3 = r[I["real"]], r[I["real_m3"]]
        w.writerow([r[I["frm"]], r[I["to"]], r[I["ly"]], r[I["cls"]], f"{r[I['m3']]:.0f}", r[I["price"]],
                    f"{r[I['price']] / r[I['m3']]:.1f}", r[I["comp"]], f"{r[I['comp']] / r[I['m3']]:.1f}",
                    r[I["fuel"]], r[I["floor"]], r[I["rule"]], real or "", real_m3 or "",
                    f"{real / real_m3:.1f}" if real and real_m3 else "", r[I["real_dir"]], r[I["real_on"]], r[I["real_note"]]])
    return out.getvalue()
