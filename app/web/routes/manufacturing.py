"""Industry › Manufacturing: the build list, its plan, saved projects and settings."""
import math
import asyncio
import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_db, session_scope, utcnow
from app.models import Location, MapSystem, MfgProject, MfgStructure
from app.security import require_csrf, require_user
from datetime import timedelta

from app.services import owner
from app.services import mfg, sde
from app.services.industry import GOLD_SLOTS
from app.services import mfg_calc as calc
from app.services import mfg_supply as supply
from app.services import mfg_explain, mfg_handover, mfg_window
from app.web.templating import flash, render

async def bind_owner(request: Request) -> None:
    """Builds and tasks belong to the account of whoever is logged in."""
    from app.services import accounts
    user = request.session.get("user") or {}
    aid = user.get("account_id") or ""
    if not aid and user.get("character_id"):
        from app.db import SessionLocal
        with SessionLocal() as db:
            aid = accounts.ensure(db, int(user["character_id"]))
            db.commit()
        request.session["user"] = {**user, "account_id": aid}
    owner.bind(aid)
    if aid and not owner._claimed:
        from app.db import SessionLocal
        with SessionLocal() as db:
            owner.claim_legacy(db, aid)


router = APIRouter(prefix="/industry/manufacturing", dependencies=[Depends(require_user), Depends(bind_owner)])
_tasks: set = set()
BASE = "/industry/manufacturing"


def _back(request: Request, tab: str = "", anchor: str = "") -> RedirectResponse | JSONResponse:
    if request.headers.get("x-requested-with") == "fetch":
        return JSONResponse({"ok": True})
    url = BASE + (f"?tab={tab}" if tab else "") + (f"#{anchor}" if anchor else "")
    return RedirectResponse(url, status_code=303)


def _int(v, default=None):
    try:
        return int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _float(v) -> float | None:
    """A number someone typed. "inf", "nan" and numbers too big to hold are not numbers here."""
    try:
        f = float(str(v).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _split_days(vals: dict, form) -> None:
    """Split-over-days settings: a number of days, or blank / 0 to turn it off."""
    for k in ("reaction_split_days", "mfg_split_days"):
        if k in form:
            v = _float(form.get(k))
            vals[k] = round(max(0.0, min(v, 30.0)), 2) if v else 0.0


def _units(v) -> int | None:
    """'10', '1,000', '2.5k', '1m' -> a whole number."""
    t = str(v or "").strip().lower().replace(",", "").replace(" ", "")
    if not t:
        return None
    mult = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}.get(t[-1], 1)
    try:
        return int(float(t[:-1] if mult != 1 else t) * mult)
    except (ValueError, OverflowError):
        return None


PRICE_MAX_AGE = timedelta(hours=1)


def _spawn(loop: asyncio.AbstractEventLoop, make_coro) -> None:
    """Start a background job on the event loop from a worker thread and keep a reference."""
    def start():
        t = loop.create_task(make_coro())
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
    loop.call_soon_threadsafe(start)


def _refresh_prices(loop: asyncio.AbstractEventLoop, ids: set[int]) -> None:
    """Fetch Jita prices in the background (after this request's writes are done)."""
    from app.services import prices
    if ids:
        _spawn(loop, lambda: prices.ensure(set(ids)))


INDEX_ACTS = ("manufacturing", "reaction", "researching_material_efficiency",
              "researching_time_efficiency", "copying", "invention")


def _ring(age_s: float | None, period_s: float) -> dict | None:
    """A freshness ring: how far through its refresh period the data is."""
    if age_s is None:
        return None
    frac = max(0.0, age_s / period_s)
    # gold: 0 until 55 min into the hour, then shifts to 1 by the hour
    gold = min(1.0, max(0.0, (frac - 55 / 60) / (5 / 60)))
    return {"age": age_s, "pct": min(frac, 1.0) * 100, "gold": gold,
            "state": "ok" if frac <= 1.1 else "warn" if frac <= 3 else "bad"}


def _freshness(db: Session, public: dict, now) -> dict:
    from datetime import datetime
    out = {}
    at = public.get("at")
    if at:
        try:
            t = datetime.fromisoformat(at)
            out["esi"] = _ring((now - (t if t.tzinfo else t.replace(tzinfo=now.tzinfo))).total_seconds(), 3600)
        except ValueError:
            pass
    lo, hi = supply.assets_synced(db)
    if hi is not None:
        hi = hi if hi.tzinfo else hi.replace(tzinfo=now.tzinfo)
        out["stock"] = _ring((now - hi).total_seconds(), 3600)
        if lo is not None:
            lo = lo if lo.tzinfo else lo.replace(tzinfo=now.tzinfo)
            out["stock"]["oldest"] = (now - lo).total_seconds()
    return out


def _money(res: mfg.Result, data: dict) -> dict:
    """Where the money goes: each product's sale (gross, fees, shipping to the market,
    net), the costs (bought, from stock at market value, job fees, copies), the profit,
    and in plain words what drives a loss."""
    units: dict[int, int] = {}
    for r in data["rows"]:
        units[r["type_id"]] = units.get(r["type_id"], 0) + r["units"]
    products = []
    for tid, n in units.items():
        sv = res.sell.get(tid) or {}
        gross = (sv.get("gross") or 0) * n
        export = (sv.get("export") or 0) * n
        net = (sv.get("net") or 0) * n
        products.append({"type_id": tid, "name": res.names.get(tid, str(tid)), "units": n,
                         "each": sv.get("gross") or 0, "gross": gross, "fees": gross - net - export,
                         "export": export, "net": net, "source": sv.get("source", ""),
                         "fee_pct": sv.get("fee_pct", 0), "priced": bool(sv.get("gross")),
                         "channel": sv.get("channel", "")})
    stock_part = max(0.0, res.material_cost_before - res.material_cost)
    costs = [("Materials to buy", res.material_cost, "at the prices on the Prices tab"),
             ("Materials from stock", stock_part, "what you already own, counted at market value"),
             ("Job fees", res.job_cost_before, "index, facility tax and SCC for every job"),
             ("Blueprint copies", res.bpc_cost_before, "the cost per run you've set")]
    total = res.total_before
    gross = sum(p["gross"] for p in products)
    net = sum(p["net"] for p in products)
    why = []
    profit = res.profit
    if profit is not None and profit < 0:
        why.append(f"Making it costs {total:,.0f} ISK; selling brings {net:,.0f} after fees and shipping.")
        drains = [(c[0], c[1]) for c in costs if c[1] > 0]
        fees = sum(p["fees"] for p in products)
        export = sum(p["export"] for p in products)
        if export:
            drains.append(("Shipping the product to the market", export))
        if fees:
            drains.append(("Market fees", fees))
        drains.sort(key=lambda x: -x[1])
        why += [f"{name}: {v:,.0f} ISK ({v / gross * 100:.0f}% of the sale)" if gross else f"{name}: {v:,.0f} ISK"
                for name, v in drains[:3]]
        if stock_part and stock_part >= -profit:
            why.append("Without counting your own stock at market value it would show a profit: "
                       "the loss is what that stock could sell for instead.")
    one = products[0] if len(products) == 1 and products[0]["units"] else None
    to_go = res.material_cost + res.job_cost + res.bpc_cost
    unit = None
    if one:
        n = one["units"]
        t = res.types.get(one["type_id"])
        unit = {"name": one["name"], "type_id": one["type_id"], "n": n, "cost": total / n,
                "materials": res.material_cost_before / n, "jobs": res.job_cost_before / n,
                "bpc": res.bpc_cost_before / n, "gross": one["each"], "net": one["net"] / n,
                "source": one["source"], "channel": one.get("channel", ""), "profit": (profit / n) if profit is not None else None,
                "m3": ((t.packaged_volume or t.volume or 0) if t else 0)}
    return {"products": products, "costs": costs, "total": total, "gross": gross, "net": net,
            "profit": profit, "why": why, "stock_part": stock_part,
            "spare": res.spare_value, "profit_spare": (profit + res.spare_value) if profit is not None else None,
            "to_go": {"materials": res.material_cost, "jobs": res.job_cost, "bpc": res.bpc_cost, "total": to_go},
            "unit": unit,
            "per_unit": {"cost": total / one["units"], "net": one["net"] / one["units"],
                         "gross": one["each"]} if one else None}


def _small_jobs(res: mfg.Result, reaction_runs: int = 250, hulls: set | None = None) -> dict[int, dict]:
    """Per blueprint: extra ISK per unit when a job is small, against the biggest job you
    can actually run: a full copy (its max runs, e.g. 40 for a capital component) or, for
    reactions, your runs-per-job setting. Each job rounds every material up on its own."""
    out = {}
    for st in res.before.steps:
        bp = st.recipe.blueprint_type_id
        if bp in out or not st.recipe.materials:
            continue
        if hulls and st.type_id in hulls:
            continue                                   # capital hulls are always 1-run copies
        upr = st.recipe.units_per_run or 1
        big = (reaction_runs if st.recipe.activity == "reaction" else st.recipe.max_runs) or 1
        if big <= 1:
            continue                                   # 1-run copies: nothing bigger to compare with
        each = lambda r: calc.material_cost(st.recipe.materials, [r], st.modifier, res.price) / (r * upr)
        base = each(big)
        if base <= 0:
            continue
        r1 = each(1) - base
        steps = [r for r in (10, 50) if r < big]
        out[bp] = {"r1": r1, "mid": [(r, each(r) - base) for r in steps], "big": big,
                   "pct1": r1 / (base + (st.fee.total / max(1, st.runs * upr) if st.fee else 0)) * 100}
    return out


def _money_market(db: Session, money: dict) -> None:
    """Per-unit card: Jita sell / buy for the one product being built."""
    from app.models import MarketPrice
    u = money.get("unit")
    if u:
        mp = db.get(MarketPrice, u["type_id"])
        u["jita_sell"] = mp.jita_sell if mp else None
        u["jita_buy"] = mp.jita_buy if mp else None


def _money_production(res: mfg.Result, sp, data: dict) -> dict:
    """Production card: how long until it's all delivered, who builds, slots and volume."""
    units: dict[int, int] = {}
    for r in data["rows"]:
        units[r["type_id"]] = units.get(r["type_id"], 0) + r["units"]
    m3 = sum(n * (((res.types.get(t).packaged_volume or res.types.get(t).volume or 0)) if res.types.get(t) else 0)
             for t, n in units.items())
    out = {"m3": m3, "mfg_jobs": sum(len(st.jobs) for st in res.plan.steps if st.recipe.activity != "reaction"),
           "rx_jobs": sum(len(st.jobs) for st in res.plan.steps if st.recipe.activity == "reaction"),
           "seconds": None, "chars": 0, "mfg_slots": 0, "rx_slots": 0}
    if sp and sp.builders:
        used = [b for b in sp.builders if b.jobs]
        out["seconds"] = sp.total_seconds
        out["chars"] = len(used)
        for b in used:                     # most slots each builder runs at once, by kind
            per: dict[tuple[int, str], int] = {}
            for j in b.jobs:
                k = (j["stage"], "rx" if j["activity"] == "reaction" else "mfg")
                per[k] = per.get(k, 0) + 1
            out["mfg_slots"] += min(b.slots.get("manufacturing", 0), max((v for (st, a), v in per.items() if a == "mfg"), default=0))
            out["rx_slots"] += min(b.slots.get("reactions", 0), max((v for (st, a), v in per.items() if a == "rx"), default=0))
    return out


def _price_list(db: Session, s: dict) -> dict:
    """The Prices tab: every price the current build uses and where it came from, and
    every price set by hand."""
    from app.models import MarketPrice
    data = mfg.project_data(mfg.draft(db))
    out: dict = {"used": [], "selling": [], "hand": []}
    st = sde.status(db)
    if data["rows"] and st.get("blueprints"):
        res = mfg.compute(db, data)
        rec = mfg.recipes(db)
        ids = {t for t in set(res.before.need) | set(res.plan.buy) | set(data["buy"]) if t in res.price}
        mk = {m.type_id: m for m in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids)))} if ids else {}
        labels = dict(supply.CATEGORIES)
        for t in ids:
            d = res.price_detail.get(t) or {}
            m = mk.get(t)
            out["used"].append({"type_id": t, "name": res.names.get(t, str(t)), "made": t in rec,
                                "category": labels.get(d.get("category"), "Everything else"),
                                "short": d.get("short", ""), "source": d.get("source", ""),
                                "base": d.get("base"), "ship": d.get("ship") or 0, "price": res.price[t],
                                "jbv": m.jita_buy if m else None, "jsv": m.jita_sell if m else None,
                                "updated": m.updated_at if m else None,
                                "qty": max(res.before.need.get(t, 0), res.plan.buy.get(t, 0))})
        out["used"].sort(key=lambda r: (r["category"], r["name"]))
        out["selling"] = [{"type_id": t, "name": res.names.get(t, str(t)), **v} for t, v in res.sell.items()]
    for kind in ("sell", "bpc"):
        notes = supply.latest_notes(db, kind)
        names = mfg.names(db, set(notes))
        for t, n in notes.items():
            if n.value > 0:
                out["hand"].append({"kind": kind, "type_id": t, "name": names.get(t, str(t)), "note": n,
                                    "history": supply.history(db, kind, t, 6)})
    out["hand"].sort(key=lambda r: (r["kind"], r["name"]))
    out["market"] = supply.market(s)
    return out


def _isk_amount(text: str) -> float | None:
    t = (text or "").strip().lower().replace(",", "").replace("isk", "")
    mult = {"k": 1e3, "m": 1e6, "b": 1e9}.get(t[-1:], 1)
    try:
        v = float(t[:-1] if mult != 1 else t) * mult
    except ValueError:
        return None
    return v if v > 0 and math.isfinite(v) else None


def _shop_sections(res: mfg.Result, buffered: dict[int, int], cat_of: dict[int, str | None]) -> list[dict]:
    """The shopping list split by material category (Minerals, Datacores, ...), each
    section its own 'Name Quantity' block for multibuy / Janice."""
    order = {k: i for i, (k, _l) in enumerate(supply.CATEGORIES)}
    labels = dict(supply.CATEGORIES)
    groups: dict[str, list[int]] = {}
    for t, n in res.plan.buy.items():
        if n > 0:
            groups.setdefault(cat_of.get(t) or "other", []).append(t)
    out = []
    for cat in sorted(groups, key=lambda c: order.get(c, 99)):
        ids = sorted(groups[cat], key=lambda t: res.names.get(t, ""))
        out.append({"key": cat, "label": labels.get(cat, "Everything else"), "n": len(ids),
                    "isk": sum(buffered[t] * res.price.get(t, 0) for t in ids),
                    "text": "\n".join(f"{res.names.get(t, t)} {buffered[t]}" for t in ids)})
    return out


def _price_ctx(db: Session, data: dict) -> dict:
    """What the price settings (Settings tab and the Build page drawer) need."""
    rec = mfg.recipes(db)
    bought = {t for t in mfg.tree_types(rec, data["rows"]) if t not in rec or t in set(data["buy"])}
    counts: dict[str, int] = {}
    for c in supply.categories_for(db, bought).values():
        counts[c] = counts.get(c, 0) + 1
    s = mfg.settings(db)
    srcs = s.get("item_sources") or {}
    src_names = mfg.names(db, {int(k) for k in srcs if str(k).isdigit()})
    return {"categories": supply.CATEGORIES, "source_choices": supply.SOURCE_CHOICES,
            "cat_defaults": supply.CATEGORY_DEFAULTS, "cat_counts": counts, "max_markets": supply.MAX_MARKETS,
            "never_lines": "\n".join(rule_label(db, e) for e in s.get("never_build") or []),
            "never_hits": never_matches(db, s.get("never_build") or []),
            "fixed_lines": "\n".join(f"{rule_label(db, e)} {_isk_text(v)}" for e, v in (s.get("fixed_buy") or {}).items()),
            "item_src_rows": sorted(((int(k), src_names.get(int(k), k), v) for k, v in srcs.items() if str(k).isdigit()),
                                    key=lambda x: str(x[1]))}


def _isk_text(v: float) -> str:
    for div, suf in ((1e9, "b"), (1e6, "m"), (1e3, "k")):
        if v >= div:
            return f"{v / div:g}{suf}"
    return f"{v:g}"


@router.get("")
async def page(request: Request, tab: str = "build", db: Session = Depends(get_db)):
    # All the database work and the rendering run in a worker thread so the page never
    # stalls the event loop (other requests and background jobs keep moving).
    loop = asyncio.get_running_loop()
    return await run_in_threadpool(_page, loop, request, tab, db)


def _page(loop: asyncio.AbstractEventLoop, request: Request, tab: str, db: Session):
    tab = tab if tab in ("build", "settings", "prices") else "build"
    s = mfg.settings(db)
    st = sde.status(db)
    ctx = {"tab": tab, "s": s, "sde": st, "public": mfg.public_status(db), "now": utcnow(),
           "calc": calc, "families": mfg.MFG_FAMILIES, "rfamilies": mfg.REACTION_FAMILIES}
    hubs = mfg.hub_systems(db)
    ctx["hubs"] = hubs
    ctx["hub_index"] = {h.system_id: {a: mfg.cost_index(db, h.system_id, a)[0] for a in INDEX_ACTS}
                        for h in hubs}
    ctx["fresh"] = _freshness(db, ctx["public"], ctx["now"])
    if tab == "settings":
        ctx.update(_price_ctx(db, mfg.project_data(mfg.draft(db))))
        ctx["price_sources"] = supply.PRICE_SOURCES
        ctx["home_market_name"] = supply.home_market(db, s)[1]
        ctx["buy_sources"] = supply.BUY_SOURCES
        ctx["sell_modes"] = supply.SELL_MODES
        db.commit()
        ctx["hub_rows"] = [{"system": h, "structures": mfg.structures(db, h.system_id),
                            "candidates": mfg.candidates(db, h.system_id),
                            "index": {a: mfg.cost_index(db, h.system_id, a)
                                      for a in ("manufacturing", "reaction")}}
                           for h in hubs]
        ctx["kinds"] = {r.structure_id: mfg.structure_kind(db, r) for h in ctx["hub_rows"]
                        for r in h["structures"]}
        ctx["structure_families"] = {r.structure_id: mfg.families(r) for h in ctx["hub_rows"]
                                     for r in h["structures"]}
        return render(request, "manufacturing.html", **ctx)
    if tab == "prices":
        ctx.update(_price_list(db, s))
        db.commit()
        return render(request, "manufacturing.html", **ctx)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    ctx["data"] = data
    ctx["projects"] = list(db.scalars(select(MfgProject).where(MfgProject.is_draft.is_(False), MfgProject.owner_id == owner.current())
                                      .order_by(MfgProject.updated_at.desc())))
    ctx["stockpiles"] = supply.stockpiles(db)
    ctx["stock_choice"] = supply.stock_choice(data)
    from app.models import MfgTask
    if supply.close_arrived_tasks(db):
        db.flush()
    stale: set[int] = set()
    deep: set[int] = set()
    if data["rows"] and st.get("blueprints"):
        res = mfg.compute(db, data)
        ctx["res"] = res
        ctx["row_names"] = mfg.names(db, {r["type_id"] for r in data["rows"]})
        ctx["tree"] = _tree(db, res, data)
        ctx["finals"] = _finals(res, data, ctx["row_names"], mfg.recipes(db), ctx["tree"], s)
        ctx["build_order"] = _build_order(res)
        ctx.update(_price_ctx(db, data))
        ctx["buy_rows"] = _buy_rows(db, res)
        ctx["sell_history"] = {t: supply.history(db, "sell", t, 8) for t in res.sell}
        ctx["bpc_history"] = {t: supply.history(db, "bpc", t, 8)
                              for t in {st.type_id for st in res.before.steps
                                        if not st.bpo and st.recipe.activity == "manufacturing"}}
        skip = set(data.get("price_skip") or [])
        ctx["price_ask"] = next((r["type_id"] for r in data["rows"]
                                 if r.get("kind") == "capital" and r["type_id"] not in skip
                                 and res.sell.get(r["type_id"]) and res.sell[r["type_id"]]["note"] is None), None)
        ctx["money"] = _money(res, data)
        ctx["cost_x"] = mfg_explain.explain(res, data)
        units: dict[int, int] = {}
        for r in data["rows"]:
            if r.get("enabled", True):
                units[r["type_id"]] = units.get(r["type_id"], 0) + r["units"]
        ctx["export_total"] = sum(n * ((res.sell.get(t) or {}).get("export") or 0) for t, n in units.items())
        pct = float(s.get("buy_buffer_pct", 15) or 0)
        ctx["buffer_pct"] = pct
        grp = supply.groups_for(db, set(res.plan.buy))
        cat_of = {t: (res.price_detail.get(t) or {}).get("category") for t in res.plan.buy}
        ctx["buffered"] = {t: mfg.buffered(n, pct, supply.round_rule(cat_of[t], grp.get(t)))
                           for t, n in res.plan.buy.items()}
        ctx["buffer_isk"] = sum((ctx["buffered"][t] - n) * res.price.get(t, 0) for t, n in res.plan.buy.items())
        ctx["shop_sections"] = _shop_sections(res, ctx["buffered"], cat_of)
        ctx["shopping"] = "\n\n".join(sec["text"] for sec in ctx["shop_sections"])
        # The bare minimum: exactly what the build uses, no extra, no rounding.
        ctx["shopping_exact"] = "\n".join(f"{res.names.get(t, t)} {n}" for t, n in sorted(
            res.plan.buy.items(), key=lambda kv: res.names.get(kv[0], "")) if n > 0)
        ctx["fee_pct"] = supply.sell_fee_pct(s)
        ctx["sale_channels"] = supply.SALE_CHANNELS
        ctx["home_name"] = supply.home_market(db, s)[1]
        ctx["market"] = supply.market(s)
        ctx["sell_modes"] = supply.SELL_MODES
        from app.services import mfg_slots
        ctx["slots"] = mfg_slots.plan_slots(
            db, res.plan, res.names, set(data.get("slot_off") or []),
            {st.type_id for st in res.plan.steps if mfg.is_t2(res.types.get(st.type_id))},
            reserve=bool(s.get("slot_reserve", True)),
            prefer=_prefer(res, data, s))
        if res.split_cmp and res.split_cmp["changed"]:
            base = res.split_cmp["base"]
            ctx["split_base_slots"] = mfg_slots.plan_slots(
                db, base.plan, base.names, set(data.get("slot_off") or []),
                {st.type_id for st in base.plan.steps if mfg.is_t2(base.types.get(st.type_id))},
                reserve=bool(s.get("slot_reserve", True)), prefer=_prefer(base, data, s))
        ctx["buy_list"] = _buy_list(db, res, data, ctx["slots"], s)
        ctx["handover"] = mfg_handover.plan(db, res, ctx["slots"])
        for m in ctx["handover"]["moves"]:
            m["how"] = mfg_handover.how(m)
        _money_market(db, ctx["money"])
        ctx["bp_small"] = _small_jobs(res, int(s.get("reaction_runs") or 250),
                                    {r["type_id"] for r in data["rows"] if r.get("kind") == "capital" and not r.get("bpo")})
        cmp_rows = mfg.hub_compare(db, res, data)
        ctx["hub_cmp"] = {c["type_id"]: c for c in cmp_rows}
        ctx["plan_view"] = _plan_view(res, ctx["slots"], ctx["build_order"], ctx["hub_cmp"], mfg.recipes(db),
                                      _picks(data, s),
                                      supply.groups_for(db, set(res.plan.buy) | {st.type_id for st in res.plan.steps}))
        ctx["job_sheet"] = _job_sheet(res, ctx["slots"])
        hub_names = {h.system_id: h.name for h in mfg.hub_systems(db)}
        ctx["where_moved"] = [{"type_id": t, "name": res.names.get(t, str(t)), "hub": hub_names.get(sid, "?")}
                              for t, sid in (res.build_in or {}).items()]
        ctx["sprint"] = []
        where = []
        for c in cmp_rows:
            if not (c["best"] or c["plan"] or c["moved"]):
                continue
            home = c.get("home")
            r = {"type_id": c["type_id"], "name": c["name"], "runs": c["runs"], "made": c["made"],
                 "now": c["best"], "now_save": -c["best"]["delta"] if c["best"] else 0.0, "plan": c["plan"],
                 "moved": hub_names.get(c["moved"]) if c["moved"] else None,
                 "home_name": home["name"] if home else "",
                 "moved_save": max(0.0, home["delta"]) if (c["moved"] and home) else 0.0}
            if c["plan"]:
                per_run = c["made"] / c["runs"] if c["runs"] else 1
                units = c["plan"]["runs_30d"] * per_run
                r["plan_each"] = -c["plan"]["delta"] / c["made"]
                r["plan_units"] = int(units)
                r["plan_job"] = r["plan_each"] * units
                r["plan_capital"] = c["plan"]["cost"] / c["made"] * units
            where.append(r)
        where.sort(key=lambda r: (not r["moved"], -max(r["now_save"], r.get("plan_job", 0))))
        ctx["where_rows"] = where[:12] + [r for r in where[12:] if r["moved"]]
        ctx["where_tot"] = {"now": sum(r["now_save"] for r in where), "moved": sum(r["moved_save"] for r in where), "plan_job": sum(r.get("plan_job", 0) for r in where),
                            "plan_capital": sum(r.get("plan_capital", 0) for r in where),
                            "plan_hub": next((r["plan"]["name"] for r in where if r["plan"]), None)}
        ctx["money_prod"] = _money_production(res, ctx["slots"], data)
        # Window build (a hub open only in a short window, e.g. L-A5XP).
        plan_hubs = [h for h in mfg.hub_systems(db) if h.name in (s.get("planning_hubs") or [])]
        win_hub = (res.window or {}).get("hub") or (plan_hubs[0].system_id if plan_hubs else None)
        ctx["window_hubs"] = sorted([h for h in mfg.hub_systems(db) if h.name not in (s.get("super_hubs") or [])], key=lambda h: (h.name not in (s.get("planning_hubs") or []), h.name))
        ctx["window_hub"] = win_hub
        ctx["window_cands"] = mfg_window.candidates(res, cmp_rows, win_hub) if win_hub else []
        ctx["window"] = mfg_window.plan(res, ctx["slots"], ctx.get("handover"), cmp_rows,
                                        hub_names.get(win_hub, "the window hub"),
                                        ctx.get("home_label") or "home", coverage=res.coverage) if res.window else None
        stale = supply.unpriced(db, res.all_ids, PRICE_MAX_AGE)
        gas_both = {x for o in res.gas for x in (o["raw"], o["compressed"])}       # compared: both need their book
        deep = supply.depth_wanted(db, set(res.before.need) | set(res.plan.buy) | gas_both, s)
        deep |= supply.books_wanted(db, {t for t, v in res.sell.items()             # products sold on the market
                                         if v.get("channel") not in ("contract", "jbv")})
        ctx["pricing"] = bool(stale or deep)
        if res.build_site:
            info = supply.site_info(db, {res.build_site}).get(res.build_site, {})
            ctx["home_label"] = info.get("name") or "the build structure"
            ctx["home_system"] = info.get("system", "")
            if res.react_site:
                ctx["react_label"] = supply.site_info(db, {res.react_site})[res.react_site]["name"]
    res = ctx.get("res")
    if res is not None:
        from app.services import mfg_tasks
        proj = next((p for p in ctx["projects"] if p.id == data.get("project_id")), None)
        scope_ = (proj.id if proj else None, proj.name if proj else mfg_tasks.UNSAVED)
        mfg_tasks.prune(db)
        buy = [{"type_id": t, "name": res.names.get(t, str(t)), "qty": ctx["buffered"][t]}
               for t, n in sorted(res.plan.buy.items(), key=lambda kv: res.names.get(kv[0], "")) if n > 0]
        bp_missing = [d for d in res.coverage if d["status"] not in ("original", "covered")]
        bp_names = mfg.names(db, {d["blueprint_type_id"] for d in bp_missing})
        bps = [{"type_id": d["blueprint_type_id"], "name": bp_names.get(d["blueprint_type_id"], str(d["blueprint_type_id"])),
                "qty": d["short_runs"]} for d in bp_missing]
        mfg_tasks.sync_plan_tasks(db, scope_, buy,
                                  res.material_cost + (ctx.get("buffer_isk") or 0), bps)
        held_at: dict[int, dict[int, int]] = {}
        for (_w, site_id), d in supply.stock_by_site(db).items():
            acc = held_at.setdefault(site_id, {})
            for k, v in d.items():
                acc[k] = acc.get(k, 0) + v
        mfg_tasks.sync_move_tasks(db, scope_, [h for h in res.hauls if not h.get("suggest")],
                                  (ctx.get("handover") or {}).get("moves") or [], held_at)
        db.flush()
    # Tasks belong to the build on screen: another project's (or an emptied list's) stay out of sight.
    from sqlalchemy import and_, or_
    from app.services import mfg_tasks as _mt
    pid = next((p.id for p in ctx["projects"] if p.id == data.get("project_id")), None)
    # Yours for this build, plus the corp-wide restock tasks (no project).
    tasks = list(db.scalars(select(MfgTask).where(or_(
        and_(*_mt.scope(pid)) if data["rows"] else False, MfgTask.project == ""))
        .order_by(MfgTask.status.desc(), MfgTask.created_at.desc())))
    kind_order = {"shop": 0, "bp": 1, "haul": 2, "hand": 3}
    ctx["tasks_open"] = sorted((t for t in tasks if t.status == "open"), key=lambda t: kind_order.get(t.kind, 9))
    ctx["tasks_done"] = [t for t in tasks if t.status == "done"][:10]
    ctx["task_items"] = {t.id: json.loads(t.items or "[]") for t in tasks}
    ctx["local_ship"] = supply.local_ship
    db.commit()
    _refresh_prices(loop, stale)
    if data["rows"] and st.get("blueprints") and ctx.get("res") is not None and deep:
        _spawn(loop, lambda: supply.ensure_depth(deep))
    if data["rows"] and ctx.get("res") is not None:
        from app.services import market as market_svc
        ids = {r["type_id"] for r in data["rows"]}
        _spawn(loop, lambda: market_svc.refresh_home_market(ids))
    return render(request, "manufacturing.html", **ctx)


GOES_INTO_LIST = 3       # name up to this many products; more are grouped by their kind


def _goes_into(uses: list[int], names: dict, groups: dict) -> dict:
    """'Goes into': the products by name when there are a few, else by kind
    ('15 Capital Construction Components'), with every name for the hover."""
    full = [names.get(u, str(u)) for u in uses]
    if len(uses) <= GOES_INTO_LIST:
        return {"short": full, "all": full}
    kinds: dict[str, int] = {}
    for u in uses:
        g = groups.get(u) or "Other"
        kinds[g] = kinds.get(g, 0) + 1
    short = [f"{n} {g}" for g, n in sorted(kinds.items(), key=lambda kv: -kv[1])]
    return {"short": short, "all": sorted(full)}


def _buy_rows(db: Session, res: mfg.Result) -> list[dict]:
    """Everything bought or taken from stock: needed, on hand, coming, to build or buy."""
    p, before = res.plan, res.before
    ids = set(p.need) | set(p.buy) | set(p.from_stock) | set(p.from_jobs)
    all_uses = {u for t in ids for u in (p.uses.get(t, set()) | before.uses.get(t, set()))}
    groups = supply.groups_for(db, all_uses)
    # Gas bought compressed: the compressed row needs what's bought (raw ÷ yield), and the
    # raw row only shows the part stock covers.
    swapped = {o["raw"]: o for o in res.gas if o.get("use")}
    comp_of = {o["compressed"]: o for o in swapped.values()}
    out = []
    for t in ids:
        made = t in before.demand
        # What this plan needs (after stock shrank the jobs above it), not the bare plan's.
        need = p.demand.get(t, 0) if made else p.need.get(t, 0)
        if t in swapped:
            need = p.from_stock.get(t, 0) + p.from_jobs.get(t, 0)
            if not need:
                continue
        if t in comp_of:
            need = max(need, comp_of[t]["need_c"])
        if made and not (p.from_stock.get(t) or p.from_jobs.get(t)):
            continue                     # made items only show here when stock covers some
        pr = res.price.get(t, 0)
        stock, jobs = p.from_stock.get(t, 0), p.from_jobs.get(t, 0)
        uses = sorted(p.uses.get(t, set()) | before.uses.get(t, set()))
        build = max(0, need - stock - jobs) if made else 0
        buy = p.buy.get(t, 0)
        out.append({"type_id": t, "need": need, "stock": stock, "jobs": jobs,
                    "have": res.stock.get(t, 0), "left": max(0, res.stock.get(t, 0) - stock),
                    "used_pct": (100 * stock / res.stock[t]) if stock and res.stock.get(t) else 0,
                    "buy": buy, "price": pr, "made": made,
                    "build": build, "covered": stock + jobs >= need,
                    "compressed": t in comp_of,
                    "status": "buy" if buy else "build" if build else "stock",
                    "detail": res.price_detail.get(t), "uses": uses,
                    "goes": _goes_into(uses, res.names, groups)})
    return sorted(out, key=lambda r: (-(r["buy"] * r["price"]), -(r["need"] * r["price"])))


def _tree(db: Session, res: mfg.Result, data: dict) -> list[dict]:
    """The production tree: each product once (identical build-list rows merged),
    made items nested, and raw materials gathered per category under each item."""
    rec = mfg.recipes(db)
    steps = {s.type_id: s for s in res.plan.steps if s.row is None}
    buy = set(data["buy"])
    labels = dict(supply.CATEGORIES)
    order = {k: i for i, (k, _l) in enumerate(supply.CATEGORIES)}

    def base(type_id: int, qty: int) -> dict:
        pr = res.price.get(type_id, 0)
        det = res.price_detail.get(type_id) or {}
        return {"type_id": type_id, "name": res.names.get(type_id, f"Type {type_id}"), "qty": qty,
                "have": res.stock.get(type_id, 0), "stock": res.plan.from_stock.get(type_id, 0),
                "jobs": res.plan.from_jobs.get(type_id, 0), "price": pr, "short": det.get("short") or "",
                "to_buy": res.plan.buy.get(type_id, 0),
                "made": type_id in rec, "buy_choice": type_id in buy or type_id in (res.never or set()),
                "never": type_id in (res.never or set()), "fixed": bool(det.get("fixed")),
                "always": type_id in (res.always or set())}

    mods: dict[str, float] = {}
    for st in res.before.steps:
        mods.setdefault(st.recipe.activity, st.modifier)

    def node(type_id: int, qty: int, seen: frozenset, step=None, mats=None, runs=None, njobs=None) -> dict:
        step = step or steps.get(type_id)
        n = base(type_id, qty)
        kids, raw = [], {}
        use = (mats or step.materials) if step is not None else None
        if use is None and type_id in rec and type_id not in seen and qty > 0:
            # Bought or already in stock, so the plan makes none: still show what one would take.
            rc = rec[type_id]
            use = calc.job_materials(rc.materials, [max(1, math.ceil(qty / max(1, rc.units_per_run)))],
                                     mods.get(rc.activity, 0.9))
        if use is not None and type_id not in seen:
            for tid, q in sorted(use.items(), key=lambda kv: res.names.get(kv[0], "")):
                if tid in rec or tid in steps:
                    kids.append(node(tid, q, seen | {type_id}))
                else:
                    leaf = base(tid, q)
                    leaf["isk"] = q * leaf["price"]
                    leaf["ok"] = leaf["to_buy"] == 0 and bool(leaf["stock"] or leaf["jobs"])
                    if leaf["ok"]:
                        leaf["isk"] = 0.0
                    cat = (res.price_detail.get(tid) or {}).get("category") or "other"
                    raw.setdefault(cat, []).append(leaf)
        to_make = step.units_needed if step is not None else 0
        covered_all = (step is None and n["to_buy"] == 0 and
                       (type_id in res.plan.demand or not n["made"] or n["stock"] or n["jobs"]))
        n.update(step=step, children=kids, to_make=to_make, ok=covered_all,
                 raw=[{"key": c, "label": labels.get(c, c), "items": items,
                       "isk": sum(i["isk"] for i in items)}
                      for c, items in sorted(raw.items(), key=lambda kv: order.get(kv[0], 99))],
                 runs=runs if runs is not None else (step.runs if step else 0),
                 njobs=njobs if njobs is not None else (len(step.jobs) if step else 0),
                 covered=step is None and type_id in res.plan.demand,
                 isk=0 if step is not None or type_id in res.plan.demand else qty * n["price"])
        return n

    tops: dict[int, dict] = {}
    for s in res.plan.steps:
        if s.row is None:
            continue
        t = tops.setdefault(s.type_id, {"qty": 0, "mats": {}, "step": s, "runs": 0, "njobs": 0, "rows": 0})
        t["qty"] += s.units_needed
        t["runs"] += s.runs
        t["njobs"] += len(s.jobs)
        t["rows"] += 1
        for m, q in s.materials.items():
            t["mats"][m] = t["mats"].get(m, 0) + q
    out = []
    for tid, t in tops.items():
        n = node(tid, t["qty"], frozenset(), t["step"], t["mats"], t["runs"], t["njobs"])
        n["rows"] = t["rows"]
        out.append(n)
    return out


def _buy_tips(det: dict, item_set: bool) -> tuple[str, str]:
    """Hover texts for a bought tile: (what the $ says: where the price comes from, market
    depth), (what the ship badge says: how shipping was worked out)."""
    from app.utils import fmt_isk
    if not det or not det.get("base"):
        return "", ""
    lines = [det.get("source") or "Price", f"Price each: {fmt_isk(det['base'])}"]
    d = det.get("depth")
    if d:
        lines.append(f"Cheapest sell order {fmt_isk(d['top'])}, worst one needed {fmt_isk(d['worst'])}")
        lines.append(f"{d['orders']} order{'s' if d['orders'] != 1 else ''} used, {d['listed']:,} units listed")
        if d.get("short"):
            lines.append("Not enough listed for the amount needed: the rest is priced at the worst order")
    if det.get("ship"):
        lines.append(f"Plus shipping {fmt_isk(det['ship'])} = {fmt_isk(det['base'] + det['ship'])} each")
    label = dict(supply.CATEGORIES).get(det.get("category") or "other", "its")
    ship_tip = ""
    if det.get("ship"):
        ship_tip = "\n".join([
            "Shipping from Jita is added to the price",
            f"{fmt_isk(det['base'])} + {fmt_isk(det['ship'])} shipping = {fmt_isk(det['base'] + det['ship'])} each",
            f"Shipping = {det.get('volume') or 0:,.2f} m³ × {det.get('ship_m3') or 0:,.0f} ISK/m³ "
            f"+ {det.get('ship_coll') or 0:g}% of the price (collateral)",
            ("You set this item to depth + shipping" if item_set else
             f"It follows the {label} setting (Settings › Buying)"),
            "To buy it locally instead, use ↻ on the tile to switch to JBV"])
    return "\n".join(lines), ship_tip


def _finals(res: mfg.Result, data: dict, names: dict, rec: dict, tree: list[dict] | None = None,
            settings: dict | None = None) -> list[dict]:
    """One group per final product (identical build-list rows merged): the product as a tile,
    then every part it needs, added up for the whole quantity. A tile says how many are
    needed, how much of that is already in stock, and whether it is set to be bought."""
    buy, never = set(data["buy"]), set(res.never or ())
    agg: dict[int, dict] = {}
    for r in data["rows"]:
        a = agg.setdefault(r["type_id"], {"qty": 0, "rows": 0})
        a["qty"] += r["units"]
        a["rows"] += 1
    nodes = {n["type_id"]: n for n in (tree or [])}

    def tile(tid: int, qty: int, name: str | None = None, key: str = "", raw: bool = False, **extra) -> dict:
        have = res.stock.get(tid, 0)
        det = res.price_detail.get(tid) or {}
        short = det.get("short") or "JBV"
        price_tip, ship_tip = _buy_tips(det, str(tid) in ((settings or {}).get("item_sources") or {}))
        # Running jobs (when they count): what's on its way, up to what stock leaves short.
        building = min(res.plan.from_jobs.get(tid, 0), max(0, qty - have)) if qty else 0
        return {"type_id": tid, "name": name or names.get(tid) or res.names.get(tid, f"Type {tid}"), "qty": qty,
                "have": have, "pct": min(100, have * 100 // qty) if qty else 0, "full": qty > 0 and have >= qty,
                "building": building, "bpct": min(100, (have + building) * 100 // qty) if qty else 0,
                "made": tid in rec, "never": tid in never, "buy": raw or tid in buy or tid in never,
                "price": res.price.get(tid, 0), "short": short, "fixed": bool(det.get("fixed")),
                "imported": short.endswith("ship"), "src": short.replace("ship", "Ship"),
                "price_tip": price_tip, "ship_tip": ship_tip, "key": key, "raw": raw, **extra}

    def chain(n: dict, key: str) -> dict:
        """A node and everything under it: made parts first, then the raw materials, each
        keyed by its path so a click can open exactly that branch."""
        t = tile(n["type_id"], n["qty"], n["name"], key, full=n["ok"] or (n["qty"] > 0 and n["have"] >= n["qty"]))
        t["kids"] = [chain(c, f"{key}-{c['type_id']}") for c in n["children"]]
        for g in n["raw"]:
            for it in g["items"]:
                t["kids"].append(tile(it["type_id"], it["qty"], it["name"], f"{key}-{it['type_id']}", True,
                                      full=it["ok"] or (it["qty"] > 0 and it["have"] >= it["qty"])))
        return t

    def settle(t: dict) -> dict:
        """Done only once it's in stock: a part that running jobs still have to deliver is
        "building", not ticked off."""
        if t["full"] and t["have"] < t["qty"] and t["building"]:
            t["full"] = False
            t["bpct"] = 100
        for k in t.get("kids") or []:
            settle(k)
        return t

    def progress(f: dict) -> None:
        """The product at the top fills as its parts are sourced (in stock) and built: each part
        weighs what it's worth, so the plates count for more than the odd mineral."""
        kids = f.get("kids") or []
        if not kids:
            return
        w = [(max(1.0, k["qty"] * (res.price.get(k["type_id"], 0) or 0)), k) for k in kids if k["qty"]]
        tot = sum(x for x, _k in w) or 1.0
        have = sum(x * min(1.0, k["have"] / k["qty"]) for x, k in w) / tot
        both = sum(x * min(1.0, (k["have"] + k["building"]) / k["qty"]) for x, k in w) / tot
        f["pct"] = max(f["pct"], int(have * 100))
        f["bpct"] = max(f["bpct"], f["pct"], int(both * 100))

    out = []
    for tid, a in agg.items():
        n = nodes.get(tid)
        f = chain(n, str(tid)) if n else tile(tid, a["qty"], key=str(tid))
        building = min(res.plan.from_jobs.get(tid, 0), max(0, a["qty"] - f["have"]))
        f.update(qty=a["qty"], rows=a["rows"], full=a["qty"] > 0 and f["have"] >= a["qty"], building=building,
                 bpct=min(100, (f["have"] + building) * 100 // a["qty"]) if a["qty"] else 0)
        settle(f)
        progress(f)
        f.setdefault("kids", [])
        f["parts"] = [k for k in f["kids"] if not k["raw"]]
        f["raw_n"] = sum(1 for k in f["kids"] if k["raw"])
        out.append(f)
    return out


def _build_order(res: mfg.Result) -> list[list[dict]]:
    """Stages to start jobs in: stage 1 needs nothing made, each later stage needs
    something from an earlier one (so Safeguards come before what they go into)."""
    steps = {}
    for st in res.plan.steps:
        steps.setdefault(st.type_id, []).append(st)
    stage: dict[int, int] = {}

    def level(t: int, seen: frozenset = frozenset()) -> int:
        if t in stage:
            return stage[t]
        if t in seen:
            return 1
        kids = {m for st in steps[t] for m in st.materials if m in steps}
        stage[t] = 1 + max((level(k, seen | {t}) for k in kids), default=0)
        return stage[t]

    for t in steps:
        level(t)
    out: list[list[dict]] = [[] for _ in range(max(stage.values(), default=0))]
    for t, sts in steps.items():
        needs = sorted({m for st in sts for m in st.materials if m in steps}, key=lambda m: res.names.get(m, ""))
        out[stage[t] - 1].append({
            "type_id": t, "name": res.names.get(t, str(t)), "runs": sum(st.runs for st in sts),
            "jobs": sum(len(st.jobs) for st in sts), "where": sts[0].facility.name,
            "activity": sts[0].recipe.activity, "seconds": max(st.seconds for st in sts),
            "top": any(st.row is not None for st in sts), "needs": [res.names.get(m, str(m)) for m in needs]})
    for lst in out:
        lst.sort(key=lambda x: (x["activity"] != "reaction", x["name"]))
    return out


def _picks(data: dict, s: dict) -> dict[str, int]:
    """Who you chose for each item: the choices kept from earlier builds, then this build's."""
    return {**(s.get("builder_picks") or {}), **(data.get("assign") or {})}


def _prefer(res: mfg.Result, data: dict, s: dict | None = None) -> dict[int, list[int]]:
    """Who gets each item's jobs first: the characters holding its materials, then whoever
    you picked for it by hand (that wins)."""
    prefer = {t: [c["character_id"] for c in cs] for t, cs in (res.hangar_leads or {}).items()}
    for k, v in _picks(data, s or {}).items():
        prefer[int(k)] = [int(v)]
    return prefer


def _plan_view(res: mfg.Result, sp, order: list[list[dict]], hub_cmp: dict, rec: dict,
               assign: dict | None = None, groups: dict[int, str] | None = None) -> dict:
    """The plan: one row per item (build or buy), the build in waves, and a card per
    character who was given jobs."""
    wave_of = {it["type_id"]: n for n, items in enumerate(order, 1) for it in items}
    who: dict[int, dict[int, dict]] = {}
    for b in (sp.builders if sp else []):
        for j in b.jobs:
            e = who.setdefault(j["type_id"], {}).setdefault(
                b.character.character_id, {"id": b.character.character_id, "name": b.character.name, "home": b.home, "jobs": 0})
            e["jobs"] += 1
            e["stocked"] = e.get("stocked", False) or bool(j.get("stocked"))
    rows: dict[int, dict] = {}
    for st in res.plan.steps:
        r = rows.setdefault(st.type_id, {"type_id": st.type_id, "name": res.names.get(st.type_id, str(st.type_id)),
                                         "runs": 0, "njobs": 0, "seconds": 0.0, "top": False, "buy": False,
                                         "where": st.facility.name, "activity": st.recipe.activity, "qty": 0,
                                         "never": st.type_id in (res.never or set())})
        r["runs"] += st.runs
        r["njobs"] += len(st.jobs)
        r["qty"] += st.units_needed
        r["seconds"] = max(r["seconds"], st.seconds)
        r["top"] = r["top"] or st.row is not None
    why = {u["type_id"]: u["why"] for u in (sp.unassigned if sp else [])}
    leads = res.hangar_leads or {}
    for tid, r in rows.items():
        top = (leads.get(tid) or [None])[0]
        r.update(why=why.get(tid, ""), lead=({"name": top["name"], "hub": top["hub"], "cover": round(top["cover"] * 100),
                                              "auto": tid in (res.auto_in or set())} if top else None))
        picked = (assign or {}).get(str(tid))
        able = set(sp.can_do.get(tid, [])) if sp else set()
        r["picked"] = picked
        r["options"] = [{"id": b.character.character_id, "name": b.character.name, "home": b.home,
                         "on": b.character.character_id in {c["id"] for c in who.get(tid, {}).values()}}
                        for b in (sp.builders if sp else []) if b.character.character_id in able]
        r.update(wave=wave_of.get(tid, 0), chars=sorted(who.get(tid, {}).values(), key=lambda c: (not c["home"], c["name"])),
                 hub=hub_cmp.get(tid))
    for tid, qty in res.plan.buy.items():          # made items that are being bought instead
        if tid in rec and tid not in rows:
            rows[tid] = {"type_id": tid, "name": res.names.get(tid, str(tid)), "runs": 0, "njobs": 0, "seconds": 0.0,
                         "top": False, "buy": True, "where": "", "activity": "manufacturing", "qty": qty, "wave": 99,
                         "chars": [], "hub": None, "never": tid in (res.never or set())}
    waves = []
    for n, items in enumerate(order, 1):
        waves.append({"n": n, "seconds": max((it["seconds"] for it in items), default=0),
                      "jobs": sum(it["jobs"] for it in items),
                      "items": [{**it, "chars": rows[it["type_id"]]["chars"]} for it in items]})
    cards = []
    for b in (sp.builders if sp else []):
        if not b.jobs:
            continue
        dots = []
        for cat, label in (("manufacturing", "Manufacturing"), ("reactions", "Reactions")):
            cap = b.capacity.get(cat, 0) or b.slots.get(cat, 0)
            if not cap:
                continue
            act = "manufacturing" if cat == "manufacturing" else "reaction"
            mine = [j for j in b.jobs if j["activity"] == act]
            planned = min(len(mine), b.slots.get(cat, 0))
            busy = min(b.busy.get(cat, 0), cap)
            kept = 1 if (cat in b.reserve and not any(j.get("kept") for j in mine)) else 0
            kinds = (["busy"] * busy + ["used"] * planned)[:cap]
            kinds += ["kept"] * min(kept, cap - len(kinds))
            kinds += ["free"] * (cap - len(kinds))
            dots.append({"label": label, "kinds": kinds, "planned": len(mine), "short": 0 < cap < GOLD_SLOTS})
        cards.append({"id": b.character.character_id, "name": b.character.name, "home": b.home, "jobs": len(b.jobs),
                      "busy_until": max(j["end"] for j in b.jobs), "dots": dots, "implants": b.relevant_implants()})
    total = sp.total_seconds if sp else sum(w["seconds"] for w in waves)
    # Items by their game group. Order never depends on build-or-buy (a row you switch stays
    # where it is): groups A-Z, items A-Z inside them.
    by_group: dict[str, list[dict]] = {}
    for r in rows.values():
        r["group"] = (groups or {}).get(r["type_id"]) or "Other"
        by_group.setdefault(r["group"], []).append(r)
    grouped = []
    for name in sorted(by_group, key=str.lower):
        items = sorted(by_group[name], key=lambda r: r["name"].lower())
        built = [r for r in items if not r["buy"]]
        # Who could take the whole group: each character with the items they can build.
        who_can: dict[int, dict] = {}
        for r in built:
            for o in r.get("options", []):
                e = who_can.setdefault(o["id"], {"id": o["id"], "name": o["name"], "home": o["home"], "ids": []})
                e["ids"].append(r["type_id"])
        grouped.append({"name": name, "rows": items, "n": len(items), "n_buy": len(items) - len(built),
                        "runs": sum(r["runs"] for r in built), "njobs": sum(r["njobs"] for r in built),
                        "ids": [r["type_id"] for r in built],
                        "who": sorted(who_can.values(), key=lambda e: (not e["home"], e["name"]))})
    return {"rows": sorted(rows.values(), key=lambda r: (r["wave"], r["name"])), "groups": grouped,
            "waves": waves, "cards": cards,
            "total": total, "unused": (len(sp.builders) - len(cards)) if sp else 0}


def _job_sheet(res: mfg.Result, sp) -> dict:
    """The manual: for each character, every job to install in the order to start it:
    item, runs, where, how long, and when it can start (after earlier waves finish)."""
    where: dict[int, str] = {}
    njobs: dict[int, int] = {}
    for st in res.plan.steps:
        where[st.type_id] = st.facility.name
        njobs[st.type_id] = njobs.get(st.type_id, 0) + len(st.jobs)
    seen: dict[int, int] = {}
    people = []
    for b in (sp.builders if sp else []):
        if not b.jobs:
            continue
        lines = []
        for j in sorted(b.jobs, key=lambda j: (j["start"], j["name"])):
            seen[j["type_id"]] = seen.get(j["type_id"], 0) + 1
            lines.append({"type_id": j["type_id"], "name": j["name"], "runs": j["runs"],
                          "activity": j["activity"], "where": where.get(j["type_id"], ""),
                          "seconds": j["seconds"], "start": j["start"], "end": j["end"],
                          "nth": seen[j["type_id"]], "of": njobs.get(j["type_id"], 1)})
        people.append({"id": b.character.character_id, "name": b.character.name, "home": b.home,
                       "jobs": lines, "runs": sum(l["runs"] for l in lines)})
    for pe in people:
        text = [pe["name"]]
        for n, l in enumerate(pe["jobs"], 1):
            part = f" (job {l['nth']} of {l['of']})" if l["of"] > 1 else ""
            text.append(f"{n}. {'React' if l['activity'] == 'reaction' else 'Build'} {l['name']}: {l['runs']:,} run"
                        f"{'s' if l['runs'] != 1 else ''}{part} at {l['where']}")
        pe["text"] = "\n".join(text)
    return {"people": people, "count": sum(len(pe["jobs"]) for pe in people), "text": "\n\n".join(pe["text"] for pe in people),
            "unassigned": list(sp.unassigned) if sp else []}


COMMON_BUY_SWITCHES = 3        # switched to buy by hand this often = "you usually buy this"


def _buy_list(db: Session, res: mfg.Result, data: dict, sp, s: dict) -> list[dict]:
    """The Buy list: made parts in the build that no character can build, plus the ones you
    keep switching to buy by hand. [{type_id, name, buy, why}] by name."""
    buy = set(data["buy"])
    rec = mfg.recipes(db)
    tops = {st.type_id for st in res.plan.steps if st.row is not None}
    ids = ({st.type_id for st in res.before.steps} | (buy & set(res.all_ids))) - tops
    counts = s.get("buy_counts") or {}
    nobody = sp.nobody if sp is not None else set()
    out = []
    for t in ids:
        if t not in rec:
            continue
        if t in nobody:
            why = "No character can build it"
        elif int(counts.get(str(t)) or 0) >= COMMON_BUY_SWITCHES:
            why = f"You usually buy it (switched {int(counts[str(t)])}×)"
        else:
            continue
        out.append({"type_id": t, "name": res.names.get(t, str(t)), "buy": t in buy, "why": why})
    return sorted(out, key=lambda x: (x["why"][:2] != "No", x["name"]))


def _count_buys(db: Session, ids) -> None:
    """Remember that these items were switched to buy by hand."""
    counts = dict(mfg.settings(db).get("buy_counts") or {})
    for t in ids:
        counts[str(t)] = int(counts.get(str(t)) or 0) + 1
    mfg.save_settings(db, {"buy_counts": counts})


def scale_check(db: Session, data: dict) -> dict:
    """Cost the build as entered and with every quantity doubled, item by item: where does
    two cost less than twice one? Bought materials at their price, made items by their job
    fees, plus spares (made but not used, which count for nothing)."""
    import copy
    one = mfg.compute(db, data)
    d2 = copy.deepcopy(data)
    for r in d2["rows"]:
        r["units"] = r["units"] * 2
    two = mfg.compute(db, d2)

    def costs(res: mfg.Result) -> dict[int, float]:
        out: dict[int, float] = {}
        for t, n in res.before.buy.items():
            out[t] = out.get(t, 0) + n * res.price.get(t, 0)
        for st in res.before.steps:
            if st.fee:
                out[st.type_id] = out.get(st.type_id, 0) + st.fee.total
        return out
    c1, c2 = costs(one), costs(two)
    spare1 = {st.type_id: st.excess for st in one.before.steps if st.row is None and st.excess}
    rows = []
    for t in set(c1) | set(c2):
        saved = 2 * c1.get(t, 0) - c2.get(t, 0)
        if abs(saved) < 1:
            continue
        why = ("made in whole runs: one build leaves " + f"{spare1[t]:,}" + " spare") if t in spare1 else \
              ("price changes with the amount bought" if abs(one.price.get(t, 0) - two.price.get(t, 0)) > 1e-6
               else "rounding per job")
        rows.append({"type_id": t, "name": one.names.get(t, str(t)), "one": c1.get(t, 0), "two": c2.get(t, 0),
                     "saved": saved, "why": why})
    rows.sort(key=lambda r: -r["saved"])
    total = 2 * one.total_before - two.total_before
    return {"rows": rows[:25], "more": max(0, len(rows) - 25), "total": total,
            "one": one.total_before, "two": two.total_before,
            "profit1": one.profit, "profit2": two.profit}


@router.get("/scale-check")
def scale_check_view(request: Request, db: Session = Depends(get_db)):
    data = mfg.project_data(mfg.draft(db))
    from app.web.templating import templates          # not render(): it would eat a flash
    sc = scale_check(db, data) if data["rows"] else None
    return templates.TemplateResponse(request, "partials/mfg_scale.html", {"sc": sc})


@router.get("/freshness")
def freshness(db: Session = Depends(get_db)):
    """The ESI & Stockpile bar: age of the staler of the two, so the bar can cycle on its own."""
    f = _freshness(db, mfg.public_status(db), utcnow())
    worst = max((r for r in (f.get("esi"), f.get("stock")) if r), key=lambda r: r["age"], default=None)
    return JSONResponse({"age": int(worst["age"]) if worst else None,
                         "state": worst["state"] if worst else "none"})


@router.get("/search")
def search(q: str = "", db: Session = Depends(get_db)):
    if len(q.strip()) < 2:
        return JSONResponse([])
    return JSONResponse(mfg.search(db, q))


@router.get("/defaults")
def item_defaults(type_id: int, db: Session = Depends(get_db)):
    data = mfg.project_data(mfg.draft(db))
    d = mfg.defaults_for(db, type_id, data)
    db.commit()
    return JSONResponse(d)


@router.post("/add")
async def add(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    type_id = _int(form.get("type_id"))
    if not type_id or type_id not in mfg.recipes(db):
        flash(request, "Pick an item from the list first.", "error")
        return _back(request)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    fresh = not data.get("rows")
    mfg.new_row(db, data, type_id, _units(form.get("units")) or 1, _int(form.get("me")),
                _int(form.get("te")), _int(form.get("max_runs")), form.get("bpo") == "1")
    mfg.save_project_data(row, data)
    db.commit()
    if fresh:                       # first item of a new build: top of the page, groups folded
        return RedirectResponse(BASE + "?fresh=1", status_code=303)
    return _back(request, anchor="list")


@router.post("/row/{i}")
async def edit_row(request: Request, i: int, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row = mfg.draft(db)
    data = mfg.project_data(row)
    if not 0 <= i < len(data["rows"]):
        raise HTTPException(404)
    r = data["rows"][i]
    if form.get("delete"):
        data["rows"].pop(i)
    elif form.get("clone"):
        data["rows"].insert(i + 1, dict(r))
    else:
        if "units" in form:
            r["units"] = _units(form.get("units")) or r["units"]
        if "me" in form:
            r["me"] = max(0, min(_int(form.get("me"), r["me"]), 10))
        if "te" in form:
            r["te"] = mfg.even_te(_int(form.get("te"), r["te"]))
        if "bpo" in form:
            r["bpo"] = form.get("bpo") == "1"
            if r["bpo"]:
                r["runs_per_job"] = None          # an original runs everything in one job
        if "runs_per_job" in form:
            r["runs_per_job"] = _int(form.get("runs_per_job")) or None
        if "enabled" in form:
            r["enabled"] = form.get("enabled") == "1"
        if r.get("kind") == "capital":
            data["capital_me"], data["capital_te"] = r["me"], r["te"]
        r["runs_per_job"] = mfg.row_runs(r)
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="list")


@router.post("/bulk-add")
async def bulk_add(request: Request, db: Session = Depends(get_db)):
    """Paste a list: one `name quantity [ME] [TE]` per line, TE 0 unless given."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    rows, bad = mfg.parse_bulk(db, str(form.get("lines", "")))
    row = mfg.draft(db)
    data = mfg.project_data(row)
    for tid, units, me, te in rows:
        mfg.new_row(db, data, tid, units, me, te)
    mfg.save_project_data(row, data)
    db.commit()
    msg = f"Added {len(rows)} item{'s' if len(rows) != 1 else ''} to the build." if rows else ""
    if bad:
        shown = "; ".join(bad[:5]) + (f" and {len(bad) - 5} more" if len(bad) > 5 else "")
        msg += (" " if msg else "") + (f"Couldn't read {len(bad)} line{'s' if len(bad) != 1 else ''}: {shown}. "
                                       "Each needs: Item | Quantity | ME (TE optional).")
    if msg:
        flash(request, msg, "error" if bad else "ok")
    return _back(request, anchor="list")


@router.post("/price-skip/{type_id}")
async def price_skip(request: Request, type_id: int, db: Session = Depends(get_db)):
    """"Input later" on the hull price prompt: stop asking for this build."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row = mfg.draft(db)
    data = mfg.project_data(row)
    data["price_skip"] = sorted(set(data.get("price_skip") or []) | {type_id})
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="list")


@router.post("/step/{type_id}")
async def edit_step(request: Request, type_id: int, db: Session = Depends(get_db)):
    """An intermediate: build or buy it, its ME/TE, copy or original, runs per job."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row = mfg.draft(db)
    data = mfg.project_data(row)
    if form.get("cycle"):
        _cycle(db, data, type_id)
    if form.get("price"):
        _cycle(db, data, type_id, price_only=True)
    if "buy" in form:
        buy = set(data["buy"])
        if form.get("buy") == "1" and type_id not in buy:
            _count_buys(db, [type_id])
        (buy.add if form.get("buy") == "1" else buy.discard)(type_id)
        data["buy"] = sorted(buy)
    ov = data["overrides"].get(str(type_id), {})
    for k in ("me", "te", "runs_per_job"):
        if k in form:
            v = _int(form.get(k))
            if v is None:
                ov.pop(k, None)
            else:
                ov[k] = max(0, min(v, 10 if k == "me" else 20 if k == "te" else 10_000_000))
    if "bpo" in form:
        ov["bpo"] = form.get("bpo") == "1"
    if ov:
        data["overrides"][str(type_id)] = ov
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="plan")


def _cycle(db: Session, data: dict, type_id: int, price_only: bool = False) -> None:
    """The per-item button on the production tree: Build → Buy at JBV → Buy by market
    depth → Buy by depth + shipping → Build. Raw materials cycle the three buy prices.
    The price choice is kept for the item (every build); build-or-buy is this build's."""
    s = mfg.settings(db)
    srcs = dict(s.get("item_sources") or {})
    made = type_id in mfg.recipes(db)
    group = supply.groups_for(db, {type_id}).get(type_id, "")
    never = supply.rule_hit(s.get("never_build") or [], type_id, group,
                            mfg.names(db, {type_id}).get(type_id, ""))
    buy = set(data["buy"])
    cat = supply.categories_for(db, {type_id}).get(type_id)
    cur = srcs.get(str(type_id)) or supply.source_for(s, cat)[0] + ("+ship" if supply.source_for(s, cat)[1] else "")
    states = ([] if (not made or never or price_only) else [None]) + list(supply.ITEM_CYCLE)
    if made and not never and type_id not in buy and not price_only:
        i = 0
    else:
        i = states.index(cur) if cur in states else (len(states) - 1)
    nxt = states[(i + 1) % len(states)]
    if nxt is None:
        buy.discard(type_id)
    else:
        srcs[str(type_id)] = nxt
        if made and not never:
            if type_id not in buy:
                _count_buys(db, [type_id])
            buy.add(type_id)
    data["buy"] = sorted(buy)
    mfg.save_settings(db, {"item_sources": srcs})


def _resolve_rule(db: Session, name: str) -> str | None:
    """An item or group name (any case) -> a rule entry: the group name, or "t<type id>"."""
    from app.models import SdeGroup, SdeType
    n = " ".join(name.split())
    if not n:
        return None
    tries = [n.lower()] + ([n.lower()[:-1]] if len(n) > 3 and n.lower().endswith("s") else [])
    for low in tries:                       # "Fuel Blocks" finds the "Fuel Block" group
        g = db.scalar(select(SdeGroup.name).where(func.lower(SdeGroup.name) == low))
        if g:
            return g
        t = db.scalar(select(SdeType.type_id).where(func.lower(SdeType.name) == low))
        if t:
            return f"t{t}"
    return None


def never_matches(db: Session, entries) -> list[dict]:
    """Per Never-build entry: its label and how many buildable items it covers."""
    hits = supply.rule_matches(list(entries or []), mfg.recipe_labels(db))
    for h in hits:
        h["label"] = rule_label(db, h["entry"])
    return hits


def rule_label(db: Session, entry: str) -> str:
    if entry.startswith("t") and entry[1:].isdigit():
        return mfg.names(db, {int(entry[1:])}).get(int(entry[1:]), entry)
    return entry


@router.post("/sale-channel")
async def sale_channel(request: Request, db: Session = Depends(get_db)):
    """How a product is sold (contract / Fountain / Jita / best of the two), kept per item."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    tid, ch = _int(form.get("type_id")), str(form.get("channel", ""))
    if not tid or ch not in supply.SALE_CHANNELS:
        raise HTTPException(400)
    chans = dict(mfg.settings(db).get("sale_channels") or {})
    chans[str(tid)] = ch
    mfg.save_settings(db, {"sale_channels": chans})
    db.commit()
    return _back(request, anchor="sell")


@router.post("/buy-bulk")
async def buy_bulk(request: Request, db: Session = Depends(get_db)):
    """Switch many made items to buy or build at once (`ids`), or clear every buy."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row = mfg.draft(db)
    data = mfg.project_data(row)
    if form.get("clear"):
        data["buy"] = []
    else:
        ids = {int(x) for v in form.getlist("ids") for x in str(v).split(",") if x.strip().isdigit()}
        buy = set(data["buy"])
        data["buy"] = sorted(buy | ids if form.get("buy") == "1" else buy - ids)
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="plan")


@router.post("/stock")
async def set_stock(request: Request, db: Session = Depends(get_db)):
    """What covers this build: watched places (some switched off), pasted items, or
    nothing; where it's built; and whether running jobs count."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row = mfg.draft(db)
    data = mfg.project_data(row)
    cur = supply.stock_choice(data)
    mode = str(form.get("stock_mode", cur["mode"]))
    data["stock_mode"] = mode if mode in ("watched", "pasted", "none") else "watched"
    if "places" in form:                       # the place list was on the page
        shown = {int(x) for x in str(form.get("places")).split(",") if x.isdigit()}
        on = {int(x) for x in form.getlist("place") if str(x).isdigit()}
        data["stock_off"] = sorted((cur["off"] - shown) | (shown - on))
    else:
        data["stock_off"] = sorted(cur["off"])
    if "react_site" in form:
        h = str(form.get("react_site"))
        data["react_site"] = int(h) if h.isdigit() else None
    if "build_site" in form:
        h = str(form.get("build_site"))
        data["build_site"] = int(h) if h.isdigit() else None
        data["stock_home"] = None
    elif "stock_home" in form:                  # an old form: a watched place
        h = str(form.get("stock_home"))
        data["stock_home"] = int(h) if h.isdigit() else None
        data["build_site"] = None
    else:
        data["stock_home"] = cur["home"]
        data["build_site"] = cur.get("site")
    if "stock_manual" in form:
        data["stock_manual"] = str(form.get("stock_manual"))[:20000]
    else:
        data["stock_manual"] = cur["manual"]
    if "use_jobs" in form:
        data["use_jobs"] = form.get("use_jobs") == "1"
    data.pop("stockpile", None)
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="stock")


@router.post("/haul")
def set_haul(request: Request, csrf: str = Form(""), haul: str = Form("0"),
             db: Session = Depends(get_db)):
    """Use what's in the other watched places (hauled to the build stockpile) before buying."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    data["haul"] = haul == "1"
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="haul")


@router.post("/haul/hide")
def hide_hauls(request: Request, csrf: str = Form(""), hidden: str = Form("1"),
               db: Session = Depends(get_db)):
    """Hide (or show again) the haul plan for this build."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    data["haul_hidden"] = hidden == "1"
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="haul")


@router.post("/tasks-clear")
def clear_all_tasks(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    """Clear every open task at once (override)."""
    from app.services import mfg_tasks
    require_csrf(request, csrf)
    data = mfg.project_data(mfg.draft(db))
    proj = _mine(db, data.get("project_id"))
    n = mfg_tasks.clear_all(db, proj.id if proj else None)
    db.commit()
    if not n:
        flash(request, "No open tasks.", "error")
    return _back(request)


@router.post("/tasks/{tid}")
def edit_task(request: Request, tid: int, csrf: str = Form(""), action: str = Form(""),
              db: Session = Depends(get_db)):
    from app.models import MfgTask
    require_csrf(request, csrf)
    t = db.get(MfgTask, tid)
    if t is None or (t.project != "" and t.owner_id != owner.current()):
        raise HTTPException(404)
    if action == "delete":
        db.delete(t)
    elif action in ("done", "clear"):
        t.status, t.done_at, t.done_how = "done", utcnow(), "by hand" if action == "done" else "cleared"
    elif action == "open":
        t.status, t.done_at, t.done_how = "open", None, ""
    db.commit()
    return _back(request)


@router.post("/slots")
def set_slots(request: Request, csrf: str = Form(""), character_id: int = Form(0),
              on: str = Form(""), db: Session = Depends(get_db)):
    """Who builds this one (leave characters out), and whether busy slots count."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    off = set(data.get("slot_off") or [])
    if character_id:
        (off.discard if on == "1" else off.add)(character_id)
    data["slot_off"] = sorted(off)
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="plan")


@router.post("/assign")
def set_assign(request: Request, csrf: str = Form(""), type_id: int = Form(0), character_id: str = Form(""),
               db: Session = Depends(get_db)):
    """Give an item's jobs to this character (or back to automatic with an empty character)."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    picks = dict(data.get("assign") or {})
    kept = dict(mfg.settings(db).get("builder_picks") or {})
    if character_id.isdigit():
        picks[str(type_id)] = kept[str(type_id)] = int(character_id)     # kept for later builds too
    else:
        picks.pop(str(type_id), None)
        kept.pop(str(type_id), None)
    data["assign"] = picks
    mfg.save_settings(db, {"builder_picks": kept})
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="plan")


@router.post("/assign-bulk")
def set_assign_bulk(request: Request, csrf: str = Form(""), ids: str = Form(""), character_id: str = Form(""),
                    db: Session = Depends(get_db)):
    """Give a whole group of items to one character: `ids` are the items they can build."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    picks = dict(data.get("assign") or {})
    kept = dict(mfg.settings(db).get("builder_picks") or {})
    for t in (x for x in ids.split(",") if x.strip().isdigit()):
        if character_id.isdigit():
            picks[t] = kept[t] = int(character_id)
        else:
            picks.pop(t, None)
            kept.pop(t, None)
    data["assign"] = picks
    mfg.save_settings(db, {"builder_picks": kept})
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="plan")


@router.post("/hubs/planning")
def set_planning_hub(request: Request, csrf: str = Form(""), name: str = Form(""), on: str = Form(""),
                     db: Session = Depends(get_db)):
    """Mark a hub as a monthly window: compared for planning, never built in."""
    require_csrf(request, csrf)
    cur = set(mfg.settings(db).get("planning_hubs") or [])
    (cur.add if on == "1" else cur.discard)(name)
    mfg.save_settings(db, {"planning_hubs": sorted(cur)})
    db.commit()
    return _back(request, "settings", "hubs")


@router.post("/hubs/supers")
def set_super_hub(request: Request, csrf: str = Form(""), name: str = Form(""), on: str = Form(""),
                  db: Session = Depends(get_db)):
    """Mark a hub as where supercarriers and titans are built (the final hull only)."""
    require_csrf(request, csrf)
    # The alliance has one place for them: switching one on switches any other off.
    mfg.save_settings(db, {"super_hubs": [name] if on == "1" and name else []})
    db.commit()
    return _back(request, "settings", "hubs")


@router.post("/window")
async def set_window(request: Request, db: Session = Depends(get_db)):
    """Window build: hub, opening time and the items that run there (or switch it off)."""
    form = await request.form()
    require_csrf(request, form.get("csrf", ""))
    row = mfg.draft(db)
    data = mfg.project_data(row)
    action = form.get("action", "save")
    if action == "off":
        data["window"] = {}
    else:
        w = dict(data.get("window") or {})
        hub = form.get("hub", "")
        if hub.isdigit():
            if w.get("hub") and int(hub) != int(w["hub"]):
                w["items"] = []
            w["hub"] = int(hub)
        if "at" in form:
            w["at"] = (form.get("at") or "").strip()
        if action == "items":
            w["items"] = sorted({int(x) for x in form.getlist("item") if str(x).isdigit()})
        elif action in ("top", "top1", "all"):
            res = mfg.compute(db, {**data, "window": {}})
            fin = {st.type_id for st in res.before.steps if st.row is not None}
            mf = [st for st in res.before.steps if st.recipe.activity == "manufacturing"]
            pick = {st.type_id for st in mf if st.type_id in fin or (action == "top1" and st.depth <= 1)
                    or action == "all"}
            w["items"] = sorted(pick)
        data["window"] = w
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="window")


@router.post("/build-in/reset")
def reset_build_in(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    """Undo every move: everything is built in the default hub again."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    data["build_in"] = {}
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="plan")


@router.post("/build-in")
def set_build_in(request: Request, csrf: str = Form(""), type_id: int = Form(0), system_id: str = Form(""),
                 db: Session = Depends(get_db)):
    """Build this item in another hub (or back in the default one)."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    moves = dict(data.get("build_in") or {})
    if system_id.isdigit():
        sup = {h.system_id for h in mfg.hub_systems(db) if h.name in (mfg.settings(db).get("super_hubs") or [])}
        if int(system_id) in sup and not mfg.is_super(db, type_id):
            return _back(request, anchor="plan")      # only supers and titans may go to the alliance hub
        moves[str(type_id)] = int(system_id)
    else:
        moves[str(type_id)] = 0            # "stay in the default hub": a choice, so nothing auto-moves it
    data["build_in"] = moves
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="plan")


@router.post("/compressed")
def set_compressed(request: Request, csrf: str = Form(""), type_id: int = Form(0), on: str = Form(""),
                   db: Session = Depends(get_db)):
    """Buy this gas compressed (and decompress it) instead of raw."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    chosen = set(data.get("compressed") or [])
    raw = set(data.get("compressed_off") or [])            # raw picked over a cheaper compressed
    (chosen.add if on == "1" else chosen.discard)(type_id)
    (raw.discard if on == "1" else raw.add)(type_id)
    data["compressed"], data["compressed_off"] = sorted(chosen), sorted(raw)
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="gas")


@router.post("/alchemy")
def set_alchemy(request: Request, csrf: str = Form(""), type_id: int = Form(0), on: str = Form(""),
                db: Session = Depends(get_db)):
    """Make this reaction product the unrefined way (alchemy) instead."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    chosen = set(data.get("alchemy") or [])
    normal = set(data.get("alchemy_off") or [])            # normal picked over a cheaper unrefined
    (chosen.add if on == "1" else chosen.discard)(type_id)
    (normal.discard if on == "1" else normal.add)(type_id)
    data["alchemy"], data["alchemy_off"] = sorted(chosen), sorted(normal)
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="alchemy")


@router.post("/note")
def add_note(request: Request, csrf: str = Form(""), kind: str = Form(""), type_id: int = Form(0),
             value: str = Form(""), note: str = Form(""), back: str = Form(""),
             db: Session = Depends(get_db)):
    """Set a product's sell price or a blueprint copy's cost per run by hand (kept with
    history). An empty value goes back to the market price / no copy cost."""
    require_csrf(request, csrf)
    if kind not in ("sell", "bpc") or not type_id:
        raise HTTPException(400)
    txt = str(value).strip().lower().replace(",", "").replace(" ", "").replace("isk", "")
    mult = {"k": 1e3, "m": 1e6, "b": 1e9}.get(txt[-1:], 1)
    try:
        v = float(txt[:-1] if mult != 1 else txt) * mult if txt else 0.0
        if not math.isfinite(v):
            raise ValueError(txt)
    except ValueError:
        flash(request, "That isn't a price (try 1.25b, 350m or 2,500,000).", "error")
        return _back(request)
    supply.add_note(db, kind, type_id, max(0.0, v), note.strip() or ("back to market price" if not v and kind == "sell" else ""))
    db.commit()
    if back == "prices":
        return _back(request, "prices", "price-hand")
    return _back(request, anchor="sell" if kind == "sell" else "blueprints")


@router.post("/note/undo")
def undo_note(request: Request, csrf: str = Form(""), kind: str = Form(""), type_id: int = Form(0),
              db: Session = Depends(get_db)):
    """Take back the newest hand-set price, so the one before it (or the market) counts again."""
    require_csrf(request, csrf)
    hist = supply.history(db, kind, type_id, 1)
    if hist:
        db.delete(hist[0])
        db.commit()
    return _back(request, "prices", "price-hand")


@router.post("/note/purge")
def purge_note(request: Request, csrf: str = Form(""), kind: str = Form(""), type_id: int = Form(0),
               db: Session = Depends(get_db)):
    """Delete every hand-set price (and its history) for one item."""
    require_csrf(request, csrf)
    from sqlalchemy import delete
    from app.models import MfgPriceNote
    if kind in ("sell", "bpc") and type_id:
        db.execute(delete(MfgPriceNote).where(MfgPriceNote.kind == kind, MfgPriceNote.type_id == type_id))
        db.commit()
    return _back(request, "prices", "price-hand")


@router.post("/prices/refresh")
async def refresh_prices(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    data = mfg.project_data(mfg.draft(db))
    ids = mfg.tree_types(mfg.recipes(db), data["rows"])
    db.commit()
    from app.services import prices
    await prices.ensure(ids | {r["type_id"] for r in data["rows"]}, force=True)
    with session_scope() as db2:
        rec = mfg.recipes(db2)
        both = ids | {c for t, c in mfg.compressed_variants(db2).items() if t in ids}
        deep = supply.depth_types(db2, {t for t in both if t not in rec}, mfg.settings(db2))
    deep |= {r["type_id"] for r in data["rows"]}        # the products' own books set their Jita selling price
    if deep:
        await supply.ensure_depth(deep, force=True)
    return _back(request, anchor="buy")


# What a new build starts without; everything else (stock choice, hubs, hauling,
# capital ME/TE...) carries over.
BUILD_KEYS = ("rows", "buy", "overrides", "project_id", "price_skip", "slot_off",
              "tasks", "assign")


def _mine(db: Session, pid) -> MfgProject | None:
    """A saved project, only if it's yours."""
    p = db.get(MfgProject, int(pid)) if pid else None
    return p if p is not None and p.owner_id == owner.current() else None


@router.post("/clear")
def clear(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    """New build: empty the build list and what belongs to it; keep your choices."""
    require_csrf(request, csrf)
    from app.services import mfg_tasks
    row = mfg.draft(db)
    data = mfg.project_data(row)
    cur = _mine(db, data.get("project_id"))
    mfg_tasks.clear_all(db, cur.id if cur else None, "build cleared")
    for k in BUILD_KEYS:
        data.pop(k, None)
    data.update(rows=[], buy=[], overrides={})
    mfg.save_project_data(row, data)
    db.commit()
    return RedirectResponse(BASE + "?fresh=1", status_code=303)


@router.post("/hubs")
def set_hubs(request: Request, csrf: str = Form(""), build_hub: str = Form(""),
             reaction_hub: str = Form(""), db: Session = Depends(get_db)):
    """Where this build's jobs run."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    if build_hub:
        data["build_hub"] = build_hub
    if reaction_hub:
        data["reaction_hub"] = reaction_hub
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request)


# ------------------------------------------------------------------ projects

@router.post("/projects/save")
def save_project(request: Request, csrf: str = Form(""), name: str = Form(""),
                 description: str = Form(""), project_id: int = Form(0),
                 db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    d = mfg.draft(db)
    from app.services import mfg_tasks
    target = _mine(db, project_id)
    fresh = target is None or target.is_draft
    if fresh:
        target = MfgProject(name=(name.strip() or "Untitled build")[:120], created_at=utcnow(),
                            owner_id=owner.current())
        db.add(target)
    else:
        target.name = (name.strip() or target.name)[:120]
    target.description = description.strip()
    target.data = d.data
    target.updated_at = utcnow()
    db.flush()
    if fresh:
        mfg_tasks.adopt_unsaved(db, target.id, target.name)
    else:
        mfg_tasks.rename(db, target.id, target.name)
    data = mfg.project_data(d)
    data["project_id"] = target.id
    mfg.save_project_data(d, data)
    db.commit()
    flash(request, f"Saved “{target.name}”.")
    return _back(request)


@router.post("/projects/{pid}/load")
def load_project(request: Request, pid: int, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    p = _mine(db, pid)
    if p is None or p.is_draft:
        raise HTTPException(404)
    d = mfg.draft(db)
    data = mfg.project_data(p)
    data["project_id"] = p.id
    mfg.save_project_data(d, data)
    db.commit()
    flash(request, f"Loaded “{p.name}”. Changes stay here until you save.")
    return _back(request)


@router.post("/projects/{pid}/delete")
def delete_project(request: Request, pid: int, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    p = _mine(db, pid)
    if p is not None and not p.is_draft:
        from app.models import MfgTask
        for t in db.scalars(select(MfgTask).where(MfgTask.project_id == p.id, MfgTask.owner_id == owner.current())):
            db.delete(t)
        db.delete(p)
        db.commit()
        flash(request, f"Deleted “{p.name}”.")
    return _back(request)


# ------------------------------------------------------------------ settings

@router.post("/settings")
async def save_settings(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    vals = {}
    for k in ("me", "te", "capital_me", "capital_te", "reaction_runs"):
        v = _int(form.get(k))
        if v is not None:
            vals[k] = max(0, v)
    vals["me"] = min(vals.get("me", 10), 10)
    vals["capital_me"] = min(vals.get("capital_me", 0), 10)
    vals["te"] = min(vals.get("te", 20), 20)
    vals["capital_te"] = min(vals.get("capital_te", 0), 20)
    vals["reaction_runs"] = max(1, vals.get("reaction_runs", 250))
    _split_days(vals, form)
    if "slot_reserve_shown" in form:
        vals["slot_reserve"] = form.get("slot_reserve") == "1"
    hubs = [h.strip() for h in str(form.get("hubs", "")).replace(",", "\n").splitlines() if h.strip()]
    if hubs:
        vals["hubs"] = hubs[:8]
    for k in ("build_hub", "reaction_hub"):
        if form.get(k):
            vals[k] = str(form.get(k))
    over = {}
    for key, v in form.items():
        if key.startswith("idx_") and str(v).strip():
            f = _float(v)
            if f is not None:
                over[key[4:]] = f
    vals["index_overrides"] = over
    mfg.save_settings(db, vals)
    db.commit()
    flash(request, "Manufacturing settings saved.")
    return _back(request, "settings")


@router.post("/settings/prices")
async def save_price_settings(request: Request, db: Session = Depends(get_db)):
    """Buying (price source per material group, shipping per hub) and selling (markets,
    fees, how you sell)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    vals = {}
    bad: list[str] = []
    if form.get("price_source") in supply.BUY_SOURCES:
        vals["price_source"] = str(form.get("price_source"))
    cats = {}
    for key, _label in supply.CATEGORIES:
        v = str(form.get("cs_" + key, ""))
        if v in supply.SOURCE_CHOICES and v != supply.CATEGORY_DEFAULTS.get(key, "buy"):
            cats[key] = v
    if any(k.startswith("cs_") for k in form.keys()):
        vals["cat_sources"] = cats

    def rate(prefix):
        return {"isk_m3": _float(form.get(prefix + "_m3")) or 0.0,
                "collateral_pct": _float(form.get(prefix + "_coll")) or 0.0,
                "discount_pct": _float(form.get(prefix + "_disc")) or 0.0}
    if "imp_m3" in form:
        vals["import"] = rate("imp")
        vals["export_same"] = form.get("export_same") == "1"
        if not vals["export_same"]:
            vals["export"] = rate("exp")
    markets = []
    for i in range(supply.MAX_MARKETS + 1):
        name = str(form.get(f"mk_name_{i}", "")).strip()
        if name:
            markets.append({"name": name[:40], "broker": _float(form.get(f"mk_broker_{i}")) or 0.0,
                            "tax": _float(form.get(f"mk_tax_{i}")) or 0.0})
    if markets:
        vals["markets"] = markets[:supply.MAX_MARKETS]
    if "home_market" in form:
        from app.models import Location
        txt = str(form.get("home_market", "")).strip()
        loc = None
        if txt.isdigit():
            loc = db.get(Location, int(txt))
        elif txt:
            loc = db.scalar(select(Location).where(Location.name.like(f"%{txt}%")).order_by(Location.name))
        if loc is not None:
            vals["home_market"] = {"location_id": loc.location_id, "name": loc.name or str(loc.location_id)}
        elif txt.isdigit():
            vals["home_market"] = {"location_id": int(txt), "name": txt}
        elif not txt:
            vals["home_market"] = {}
        else:
            bad.append(f"{txt} (no structure by that name; paste its ID)")
    if form.get("sell_market"):
        vals["sell_market"] = str(form.get("sell_market"))
    if form.get("sell_mode") in supply.SELL_MODES:
        vals["sell_mode"] = str(form.get("sell_mode"))
    if "buy_buffer_pct" in form:
        vals["buy_buffer_pct"] = max(0.0, min(_float(form.get("buy_buffer_pct")) or 0.0, 200.0))
    cur = mfg.settings(db)
    known = {rule_label(db, e): e for e in list(cur.get("never_build") or []) + list((cur.get("fixed_buy") or {}))}
    if "never_build" in form:
        entries = []
        for line in str(form.get("never_build")).splitlines():
            e = _resolve_rule(db, line) or known.get(line.strip())
            if e:
                entries.append(e)
            elif line.strip():                  # kept, and flagged as matching nothing
                entries.append(" ".join(line.split()))
        vals["never_build"] = list(dict.fromkeys(entries))
    if "fixed_buy" in form:
        fixed = {}
        for line in str(form.get("fixed_buy")).splitlines():
            line = line.strip()
            if not line:
                continue
            name, _, price = line.rpartition(" ")
            e, v = _resolve_rule(db, name) or known.get(name.strip()), _isk_amount(price)
            if e and v:
                fixed[e] = v
            else:
                bad.append(line)
        vals["fixed_buy"] = fixed
    if form.get("item_src_clear"):
        srcs = dict(mfg.settings(db).get("item_sources") or {})
        srcs.pop(str(form.get("item_src_clear")), None)
        vals["item_sources"] = srcs
    if bad:
        flash(request, "Not an item or group: " + "; ".join(bad[:5]) + ". The rest was saved.", "error")
    for k, lo, hi in (("decompress_yield", 1, 100), ("alchemy_yield", 1, 100)):
        v = _float(form.get(k))
        if v is not None:
            vals[k] = max(lo, min(v, hi))
    if form.get("sell_source") in supply.PRICE_SOURCES:
        vals["sell_source"] = str(form.get("sell_source"))
    for k in ("auto_compressed_gas", "auto_unrefined"):        # on / off buttons
        if k in form:
            vals[k] = str(form.get(k)) == "1"
    if "reaction_runs" in form and _int(form.get("reaction_runs")):
        vals["reaction_runs"] = max(1, min(_int(form.get("reaction_runs")), 10000))
    _split_days(vals, form)
    mfg.save_settings(db, vals)
    db.commit()
    if not bad:
        flash(request, "Prices and fees saved.")
    if form.get("back") == "build":
        return _back(request, anchor="plan")
    return _back(request, "settings", "prices")


@router.post("/structures/add")
async def add_structure(request: Request, db: Session = Depends(get_db)):
    """Add a known structure (from your assets / jobs), one by its ID, or describe one."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    sid = _int(form.get("structure_id"))
    if form.get("manual"):
        system = db.scalar(select(MapSystem).where(MapSystem.name == str(form.get("system", ""))))
        kind = str(form.get("kind", "Sotiyo"))
        tid = next((t for t, n in mfg.structure_type_ids(db).items() if n == kind), None)
        if system is None or tid is None:
            flash(request, "Pick a system and a structure type.", "error")
            return _back(request, "settings")
        if sid is None:
            used = [s.structure_id for s in mfg.structures(db) if s.structure_id < 0]
            sid = min(used + [0]) - 1                # made up: negative ids
        name = str(form.get("name") or f"{system.name} {kind}")
        mfg.add_structure(db, sid, name, tid, system.system_id, by_hand=True)
    else:
        loc = db.get(Location, sid) if sid else None
        if loc is None or not loc.name:
            if sid:
                from app.esi import resolver
                loc = await resolver.resolve_location(db, sid, None, source="manufacturing settings")
            if loc is None or not loc.name:
                flash(request, "Couldn't look that structure up (no character has docking access, or the ID is wrong). Add it by hand instead.", "error")
                db.commit()
                return _back(request, "settings")
        mfg.add_structure(db, loc.location_id, loc.name, loc.type_id, loc.system_id)
    db.commit()
    return _back(request, "settings", "hubs")


@router.post("/structures/{sid}")
async def edit_structure(request: Request, sid: int, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row = db.get(MfgStructure, sid)
    if row is None:
        raise HTTPException(404)
    if form.get("delete"):
        db.delete(row)
    elif form.get("pin"):
        mfg.pin(db, sid, str(form.get("pin")))
    else:
        tax = _float(form.get("tax", row.tax))
        if tax is not None:
            row.tax = max(0.0, min(tax, 100.0))
        for k in ("me_rig", "te_rig"):
            if form.get(k) in calc.RIGS:
                setattr(row, k, str(form.get(k)))
        if form.get("research_rig") in calc.RESEARCH_RIGS:
            row.research_rig = str(form.get("research_rig"))
        fams = form.getlist("families")
        row.rig_families = json.dumps(sorted(fams)) if fams or form.get("families_sent") else row.rig_families
    db.commit()
    return _back(request, "settings", "hubs")


@router.post("/refresh")
async def refresh(request: Request, csrf: str = Form(""), what: str = Form("public")):
    require_csrf(request, csrf)
    loop = asyncio.get_running_loop()
    t = loop.create_task(sde.import_sde(force=True) if what == "sde" else mfg.refresh_public())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    flash(request, "Downloading CCP's blueprint data (a minute or two). Refresh to see progress."
          if what == "sde" else "Fetching cost indices and adjusted prices; refresh in a few seconds.")
    return _back(request, "settings")
