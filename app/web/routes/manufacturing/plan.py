"""Industry › Manufacturing: the plan views: the build tree, buy list, finals, build order, job sheet and scale check."""
from app.services import mfg
from app.services import mfg_calc as calc
from app.services import mfg_supply as supply
from app.services.industry import GOLD_SLOTS
from sqlalchemy.orm import Session
import math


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

    # A part met again (the same item, the same amount) is the same node: worked out once and
    # shared, so a deep build doesn't repeat its fuel blocks under every reaction.
    memo: dict[tuple[int, int], dict] = {}
    cuts = [0]                                   # branches stopped short because an item contains itself

    def node(type_id: int, qty: int, seen: frozenset, step=None, mats=None, runs=None, njobs=None) -> dict:
        plain = step is None and mats is None and runs is None and njobs is None
        if plain and (type_id, qty) in memo:
            return memo[type_id, qty]
        cut0 = cuts[0]
        if type_id in seen:
            cuts[0] += 1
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
        if plain and cuts[0] == cut0:            # whole underneath: the same wherever it is met
            memo[type_id, qty] = n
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
            settings: dict | None = None, blocks: list | None = None) -> list[dict]:
    """One group per final product (identical build-list rows merged): the product as a tile,
    then every part it needs, added up for the whole quantity. A tile says how many are
    needed, how much of that is already in stock, and whether it is set to be bought.
    `blocks` is filled with the drill-down's store: each distinct set of parts once, a tile's
    "block" saying which one is under it."""
    blocks = blocks if blocks is not None else []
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

    def settle(t: dict) -> dict:
        """Done only once it's in stock: a part that running jobs still have to deliver is
        "building", not ticked off."""
        if t["full"] and t["have"] < t["qty"] and t["building"]:
            t["full"] = False
            t["bpct"] = 100
        return t

    made: dict[int, dict] = {}                   # tree node -> its tile: a shared branch comes out once
    kinds: dict[tuple, int] = {}

    def block(kids: list[dict]) -> int | None:
        """What a node needs, as the drill-down's store holds it: one block per distinct set
        of parts, however many places in the tree need exactly that."""
        if not kids:
            return None
        sig = tuple((k["type_id"], k["qty"], k["raw"], k["full"], k["building"], k.get("block")) for k in kids)
        if sig not in kinds:
            kinds[sig] = len(blocks)
            blocks.append(kids)
        return kinds[sig]

    def chain(n: dict, key: str = "") -> dict:
        """A node and everything under it: made parts first, then the raw materials. Under
        the product's own parts a tile has no path of its own: the page works it out from
        where it was opened."""
        if not key and id(n) in made:
            return made[id(n)]
        t = settle(tile(n["type_id"], n["qty"], n["name"], key,
                        full=n["ok"] or (n["qty"] > 0 and n["have"] >= n["qty"])))
        t["kids"] = [chain(c) for c in n["children"]]
        for g in n["raw"]:
            for it in g["items"]:
                t["kids"].append(settle(tile(it["type_id"], it["qty"], it["name"], "", True,
                                             full=it["ok"] or (it["qty"] > 0 and it["have"] >= it["qty"]))))
        t["block"] = block(t["kids"])
        if not key:
            made[id(n)] = t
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
        # its own parts are on the page by their path, so a click opens exactly that branch
        f["kids"] = [{**k, "key": f"{tid}-{k['type_id']}"} for k in f.get("kids") or []]
        building = min(res.plan.from_jobs.get(tid, 0), max(0, a["qty"] - f["have"]))
        f.update(qty=a["qty"], rows=a["rows"], full=a["qty"] > 0 and f["have"] >= a["qty"], building=building,
                 bpct=min(100, (f["have"] + building) * 100 // a["qty"]) if a["qty"] else 0)
        settle(f)
        progress(f)
        f.setdefault("block", None)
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


def _job_spans(sp) -> dict[int, dict]:
    """Per item, from the slot plan: when its first job starts and its last one ends (seconds
    from now), and how many of its jobs found a slot."""
    out: dict[int, dict] = {}
    for b in (sp.builders if sp else []):
        for j in b.jobs:
            e = out.setdefault(j["type_id"], {"start": j["start"], "end": j["end"], "jobs": 0})
            e["start"], e["end"], e["jobs"] = min(e["start"], j["start"]), max(e["end"], j["end"]), e["jobs"] + 1
    return out


def _timed(items: list[dict], spans: dict[int, dict]) -> tuple[list[dict], float]:
    """A wave's items and the wave itself, timed by the slot plan: an item takes from its
    first job starting to its last ending across everyone's slots, and the wave from the
    first of those to the last. An item the slot plan could not place in full keeps its jobs
    run one after another (what `seconds` held before: one slot for the item)."""
    out, lo, hi, rest = [], None, None, 0.0
    for it in items:
        sp = spans.get(it["type_id"])
        if sp and sp["jobs"] >= it["jobs"]:
            out.append({**it, "seconds": sp["end"] - sp["start"], "one_slot": it["seconds"]})
            lo = sp["start"] if lo is None else min(lo, sp["start"])
            hi = sp["end"] if hi is None else max(hi, sp["end"])
        else:
            out.append({**it, "one_slot": it["seconds"]})
            rest = max(rest, it["seconds"])
    return out, max((hi - lo) if lo is not None else 0.0, rest)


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
    spans = _job_spans(sp)
    for n, items in enumerate(order, 1):
        items, seconds = _timed(items, spans)
        waves.append({"n": n, "seconds": seconds,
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
    # Items waiting on parts still in production: how many can start first, and when all can.
    waits: dict[int, list[float]] = {}
    names: dict[int, str] = {}
    for b in (sp.builders if sp else []):
        for j in b.jobs:
            if j.get("wait", 0) > 0:
                waits.setdefault(j["type_id"], []).append(j["wait"])
                names[j["type_id"]] = j["name"]
    runs_of: dict[int, int] = {}
    for b in (sp.builders if sp else []):
        for j in b.jobs:
            runs_of[j["type_id"]] = runs_of.get(j["type_id"], 0) + int(j.get("runs") or 0)
    waiting = []
    for t, ws in waits.items():
        of = njobs.get(t, len(ws))
        ws = sorted(ws) + [0.0] * (of - len(ws))           # jobs with nothing to wait for
        ws.sort()
        first = ws[0]
        waiting.append({"type_id": t, "name": names[t], "of": of, "first": first, "runs": runs_of.get(t, 0),
                        "first_n": sum(1 for w in ws if w <= first + 60), "all": ws[-1]})
    waiting.sort(key=lambda w: w["name"])
    return {"people": people, "count": sum(len(pe["jobs"]) for pe in people), "text": "\n\n".join(pe["text"] for pe in people),
            "unassigned": list(sp.unassigned) if sp else [], "waiting": waiting}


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
    one = mfg.compute(db, data, compare_split=False)
    d2 = copy.deepcopy(data)
    for r in d2["rows"]:
        r["units"] = r["units"] * 2
    two = mfg.compute(db, d2, compare_split=False)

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
