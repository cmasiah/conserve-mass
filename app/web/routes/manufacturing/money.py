"""Industry › Manufacturing: where the money goes: sales, fees, shipping, the price list and the shopping list."""
from app.services import mfg
from app.services import mfg_calc as calc
from app.services import mfg_supply as supply
from app.services import sde
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.web.routes.manufacturing._common import _isk_text, never_matches, rule_label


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
    costs = res.cost_lines()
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
    to_go = res.total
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
            "to_go": {"materials": res.material_cost, "jobs": res.job_cost, "bpc": res.bpc_cost, "haul": res.haul_cost, "total": to_go},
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
        def at_once(jobs: list[dict]) -> int:      # the most of these jobs running at the same moment
            marks = sorted([(j["start"], 1) for j in jobs] + [(j["end"], -1) for j in jobs], key=lambda m: (m[0], m[1]))
            n = top = 0
            for _at, step in marks:
                n += step
                top = max(top, n)
            return top
        for b in used:                     # most slots each builder runs at once, by kind
            out["mfg_slots"] += min(b.slots.get("manufacturing", 0), at_once([j for j in b.jobs if j["activity"] != "reaction"]))
            out["rx_slots"] += min(b.slots.get("reactions", 0), at_once([j for j in b.jobs if j["activity"] == "reaction"]))
    return out


def _price_list(db: Session, s: dict) -> dict:
    """The Prices tab: every price the current build uses and where it came from, and
    every price set by hand."""
    from app.models import MarketPrice
    data = mfg.project_data(mfg.draft(db))
    out: dict = {"used": [], "selling": [], "hand": []}
    st = sde.status(db)
    if data["rows"] and st.get("blueprints"):
        res = mfg.compute(db, data, compare_split=False)
        rec = mfg.recipes(db)
        none = set(res.unpriced_mats or [])           # no price at all: listed, so it can be seen and given one
        ids = {t for t in set(res.before.need) | set(res.plan.buy) | set(data["buy"]) if t in res.price} | none
        mk = {m.type_id: m for m in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids)))} if ids else {}
        labels = dict(supply.CATEGORIES)
        for t in ids:
            d = res.price_detail.get(t) or {}
            m = mk.get(t)
            out["used"].append({"type_id": t, "name": res.names.get(t, str(t)), "made": t in rec,
                                "category": labels.get(d.get("category"), "Everything else"),
                                "short": "No price" if t in none else d.get("short", ""),
                                "source": ("No Jita price, no CCP average and no fixed price: counted as 0"
                                           if t in none else d.get("source", "")),
                                "none": t in none,
                                # no market price was found: CCP's average, or nothing, stands in
                                "fallback": "no " in (d.get("source") or "") or "CCP" in (d.get("source") or ""),
                                "base": d.get("base"), "ship": d.get("ship") or 0, "price": res.price.get(t) or 0.0,
                                "jbv": m.jita_buy if m else None, "jsv": m.jita_sell if m else None,
                                "updated": m.updated_at if m else None,
                                "qty": max(res.before.need.get(t, 0), res.plan.buy.get(t, 0))})
        out["used"].sort(key=lambda r: (r["category"], r["name"]))
        out["selling"] = [{"type_id": t, "name": res.names.get(t, str(t)), **v} for t, v in res.sell.items()]
    for kind in ("sell", "bpc"):
        notes = supply.latest_notes(db, kind)
        names = mfg.names(db, set(notes))
        hist = supply.histories(db, kind, {t for t, n in notes.items() if n.value > 0}, 6)
        for t, n in notes.items():
            if n.value > 0:
                out["hand"].append({"kind": kind, "type_id": t, "name": names.get(t, str(t)), "note": n,
                                    "history": hist[t]})
    out["hand"].sort(key=lambda r: (r["kind"], r["name"]))
    return out

def _shop_sections(res: mfg.Result, buffered: dict[int, int], cat_of: dict[int, str | None]) -> list[dict]:
    """The shopping list split by material category (Minerals, Datacores, ...), each
    section its own 'Name Quantity' block for multibuy / Janice. What is bought in the
    home (Fountain) market comes first as its own section, since it is bought somewhere
    else: all of an item it covers (as far as it is listed), or the cheaper part of one."""
    order = {k: i for i, (k, _l) in enumerate(supply.CATEGORIES)}
    labels = dict(supply.CATEGORIES)
    groups: dict[str, list[int]] = {}
    there: dict[int, int] = {}                           # units bought in the home market
    for t, n in res.plan.buy.items():
        if n <= 0:
            continue
        d = res.price_detail.get(t) or {}
        sp = d.get("split")
        if sp:
            listed = (d.get("fountain") or {}).get("listed", sp["units"])
            there[t] = min(buffered[t], listed) if not sp["rest"] else min(sp["units"], buffered[t])
        if buffered[t] - there.get(t, 0) > 0:
            groups.setdefault(cat_of.get(t) or "other", []).append(t)
    out = []
    if there:
        ids = sorted(there, key=lambda t: res.names.get(t, ""))
        out.append({"key": "fountain", "label": "Fountain market", "n": len(ids),
                    "isk": sum(there[t] * res.price_detail[t]["split"]["avg"] for t in ids),
                    "text": "\n".join(f"{res.names.get(t, t)} {there[t]}" for t in ids)})
    for cat in sorted(groups, key=lambda c: order.get(c, 99)):
        ids = sorted(groups[cat], key=lambda t: res.names.get(t, ""))
        rest = {t: buffered[t] - there.get(t, 0) for t in ids}
        out.append({"key": cat, "label": labels.get(cat, "Everything else"), "n": len(ids),
                    "isk": sum(rest[t] * (res.price_detail.get(t, {}).get("split", {}).get("rest_price") or res.price.get(t, 0)) for t in ids),
                    "text": "\n".join(f"{res.names.get(t, t)} {rest[t]}" for t in ids)})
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
