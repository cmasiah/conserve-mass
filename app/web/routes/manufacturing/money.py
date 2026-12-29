"""Industry › Manufacturing: where the money goes: sales, fees, shipping, the price list and the shopping list."""
from app.services import mfg
from app.services import mfg_supply as supply
from app.services import sde
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.web.routes.manufacturing._common import _isk_text, never_matches, rule_label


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
