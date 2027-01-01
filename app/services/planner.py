"""Industry › Planner: the pieces the Build Planner adds on top of the Manufacturing engine.

Nothing here costs a build: mfg.compute does that for both pages. This module only
  * lays the money out as one ladder (sale, less each cost, profit),
  * draws every product and part as ONE tree (shared parts added up, with each product's
    share of them), and
  * remembers the builds you have started, so the parts and jobs they still need are
    kept out of the next plan (see reserved()).

Started builds
    Starting a build stores its jobs (item, runs, what each run set takes). From then on
    every new job you install for one of those items counts towards it. What it still
    has to install decides what it holds back:

        held(item) = what its not-yet-installed jobs take of the item
                     - what its not-yet-installed jobs will still make of the item

    so parts already built or in production are held for the jobs that use them, and parts
    it has yet to build hold nothing. A build is done when every job has been installed.
    A job cancelled in game stops counting (its runs are owed again); it is kept apart under
    "cancelled", because its fee was still paid.

Plan, commit, update
    A list is a plan until it is committed: nothing is tracked for it. Commit (start) stores
    the build with its list; the list stays on screen as that build ("build_id" on the list),
    and what the build holds is held from other lists only, never from its own (held_for).
    Purchases count from the commit, or from the day its Since date is moved to ("began").
    A committed build keeps its own list ("list"; "work" while it has changes waiting), so
    any build can be put back on the steps (list_of) while another plan is made; the plan on
    screen is set aside meanwhile (park). Changes to a committed build's list are not tracked
    until Update (update), which keeps everything counted so far.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import IndustryJob, JobHistory, MapSystem, MfgStructure, WalletTransaction
from app.services import mfg_calc as calc
from app.services import mfg, owner
from app.services import mfg_supply as supply
from app.services.jump import _get_json, change_json

STARTED_KEY = "mfg:started"          # {account id: [build, ...]}
PAST_KEY = "mfg:finished"           # {account id: [build, ...]}: released builds, newest last
PAST_KEEP = 40


# ------------------------------------------------------------------ money ladder

def ladder(res: mfg.Result, data: dict) -> dict:
    """Sale down to profit, one line per thing that takes money off, in a fixed order so the
    eye learns it. Every amount is for the whole build. The lines and the profit are the
    build's own (Result.cost_lines, sale_lines, profit): nothing is added up again here."""
    units = res.sold_units or {}
    gross = res.sell_gross + res.spare_sale          # the products, and the spare parts made to be sold
    steps = [(label, isk) for label, isk, _what in res.cost_lines()] + res.sale_lines()
    cost = sum(v for _l, v in steps)
    profit = res.profit
    hulls = sum(units.values())
    return {"sale": gross, "steps": [{"label": l, "isk": v, "pct": (v / gross * 100) if gross else 0.0}
                                     for l, v in steps if v > 0.5],
            "cost": cost, "profit": profit, "margin": (profit / cost * 100) if profit is not None and cost else None,
            "each": (profit / hulls) if profit is not None and len(units) == 1 and hulls else None,
            "units": hulls, "one_kind": len(units) == 1, "unpriced": list(res.unpriced or []),
            "unpriced_mats": list(res.unpriced_mats or []), "no_index": list(res.no_index or []),
            "to_spend": res.total}


# ------------------------------------------------------------------ one tree

def merged_tree(res: mfg.Result, data: dict, recipes: dict | None = None) -> dict:
    """Every product on the build list and everything under them, once each.

    levels: [[tile, ...], ...] products first, then made parts by depth; buys: what is bought.
    A tile: key (its id in the tree: "f<type>" for a product, the type id for a part), type_id,
    name, kind (final | made | buy), activity, qty (needed in all, as if nothing were on
    hand), have (in stock, up to qty), used (units of that stock this build takes), short
    (still to make or buy), share {product type: its part of qty}, ins / outs (the tiles it
    is made from / goes into), set_buy (a made part set to be bought).
    qty can be more than used + running jobs + short: the rest is not needed at all, because
    the parts this item goes into are themselves already made or in stock.
    An item that is on the list AND a part of something else shows twice: as a product (what
    you asked for) and as a part (what the others take). Shares follow the recipe quantities,
    so they add up to qty (rounded per product)."""
    plan = res.before
    units: dict[int, int] = {}
    for r in data["rows"]:
        units[r["type_id"]] = units.get(r["type_id"], 0) + r["units"]
    top: dict[int, dict[int, int]] = {}             # product -> what its own jobs take
    mats: dict[int, dict[int, int]] = {}            # part -> what all its jobs take
    depth: dict[int, int] = {}
    act: dict[int, str] = {}
    for st in plan.steps:
        acc = (top if st.row is not None else mats).setdefault(st.type_id, {})
        for m, n in st.materials.items():
            acc[m] = acc.get(m, 0) + n
        if st.row is None:
            depth[st.type_id] = max(depth.get(st.type_id, 0), st.depth)
        act[st.type_id] = st.recipe.activity
    finals = list(top)
    frac: dict[int, dict[int, float]] = {}
    for f, takes in top.items():
        for m, n in takes.items():
            frac.setdefault(m, {})[f] = frac.get(m, {}).get(f, 0.0) + n
    for t in sorted(mats, key=lambda t: depth.get(t, 0)):
        mine = frac.get(t) or {}
        whole = sum(mine.values()) or 1.0
        for m, n in mats[t].items():
            acc = frac.setdefault(m, {})
            for f, part in mine.items():
                acc[f] = acc.get(f, 0.0) + n * part / whole
    for t, n in plan.need.items():                  # a list item that is bought, not made
        if t in units and t not in top:
            frac.setdefault(t, {})
    outs: dict[int, list] = {}
    for f, takes in top.items():
        for m in takes:
            outs.setdefault(m, []).append(f"f{f}")
    for t, ms in mats.items():
        for m in ms:
            outs.setdefault(m, []).append(t)
    left_after = _still_short(res)

    def tile(t: int, kind: str) -> dict:
        if kind == "final":
            qty, have, share, ins = units[t], 0, {t: units[t]}, sorted(top.get(t, []))
        else:
            qty = int(plan.demand.get(t, 0) if kind == "made" else plan.need.get(t, 0))
            have = min(qty, int(res.stock.get(t, 0)))
            f = frac.get(t) or {}
            whole = sum(f.values())
            share = {x: int(round(qty * v / whole)) for x, v in f.items() if v > 0 and whole}
            ins = sorted(mats.get(t, {}))
        det = res.price_detail.get(t) or {}
        return {"key": f"f{t}" if kind == "final" else str(t), "type_id": t, "name": res.names.get(t, f"Type {t}"),
                "kind": kind, "activity": act.get(t, ""), "qty": qty, "have": have,
                "used": int(res.plan.from_stock.get(t, 0)) if kind != "final" else 0,
                "ready": int(res.plan.more_done.get(t, 0)) if kind == "made" else 0,     # spare its build has already made
                "more": int(res.before.more.get(t, 0)),      # made on top of what the build needs ("How many")
                "spare": next((x for x in res.spare_sold or [] if x["type_id"] == t), None),   # ...and how those are sold
                # a product: what its build's own jobs made or are making is no longer short
                "short": left_after.get(t, 0) if kind != "final" else max(0, qty - int(res.plan.row_started.get(t, 0))),
                "coming": int(res.plan.from_jobs.get(t, 0)) if kind == "final" and res.plan.row_started.get(t) else 0,
                "pct": min(100, have * 100 // qty) if qty else 0, "share": share, "ins": ins,
                "outs": outs.get(t, []) if kind != "final" else [],
                "price": res.price.get(t, 0.0), "src": det.get("short") or ("Build" if kind != "buy" else "JBV"),
                "set_buy": kind == "buy" and t in (recipes or {})}

    levels: list[list[dict]] = [[tile(t, "final") for t in finals]]
    for d in range(1, max(depth.values(), default=0) + 1):
        row = [tile(t, "made") for t in mats if depth.get(t, 0) == d]
        if row:
            levels.append(sorted(row, key=lambda x: x["name"]))
    buys = sorted((tile(t, "buy") for t in plan.need), key=lambda x: (-x["qty"] * x["price"], x["name"]))
    return {"levels": levels, "buys": buys, "finals": [{"type_id": t, "name": res.names.get(t, str(t)), "units": units[t]}
                                                      for t in finals]}


def amount(n: float) -> str:
    """A number for the face of a tile: exact up to 99,999, then short (275.6K, 119.2M) so
    the amount and what is left to do both fit. The hover card always has the exact number.
    The same rule is in plan.js and planner.js (amt)."""
    n = float(n)
    for div, unit in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= max(div, 1e5):
            return f"{n / div:.1f}{unit}"
    return f"{round(n):,}"


def work_below(tiles: dict[str, dict]) -> dict[str, dict]:
    """What still has to happen under each part before it can be made, all the way down:
    {tile: {react, build: items to start; run: items only waited for}}. A part that is
    covered (in stock, or in a job already) needs nothing below it, so the trail ends there."""
    out = {}
    for key, t in tiles.items():
        if t["kind"] != "made" or not t["short"]:
            continue
        n, seen, todo = {"react": 0, "build": 0, "run": 0}, {key}, list(t["ins"])
        while todo:
            k = todo.pop()
            d = tiles.get(k)
            if d is None or k in seen or d["kind"] != "made":
                continue
            seen.add(k)
            if d["short"]:
                n["react" if d.get("act") == "reaction" else "build"] += 1
                todo += d["ins"]
            elif d.get("coming"):
                n["run"] += 1
        if any(n.values()):
            out[key] = n
    return out


def says(t: dict) -> dict:
    """What a tree tile says about its item, worked out once, here. t: a tile with kind, act, qty, have,
    used, coming, lent, short, price, src and, when known, fountain {top, listed, saves}, at, moved.

    covered: units of the whole-build need that are never needed, because the parts this
      item goes into are already made or in stock.
    state: stock (nothing left to do) | jobs (the rest is in running jobs) | buy | todo.
    face: the amount on the tile (see amount).
    says / says_part: the words beside the amount, for the whole build ("Build 20") and for
      one product's part of it ("To build").
    bar: [stock %, jobs %]: what needs nothing more, then what is being built; the gap is
      exactly what is still to buy or make.
    part: jobs are running but will not cover the need (something is still to buy or make):
      the bar's building part takes another colour, so blue always means "this finishes it".
    card: the hover card's rows [[label, value, note], ...]."""
    from app.utils import fmt_isk
    final = t["kind"] == "final"
    qty, short, coming, used, have = t["qty"], t["short"], t.get("coming", 0), t.get("used", 0), t["have"]
    ready = int(t.get("ready", 0))
    covered = 0 if final else max(0, qty - short - coming - used - ready)
    lent = min(coming, int(t.get("lent", 0)))        # of what is coming: an older build's spare
    verb = "buy" if t["kind"] == "buy" else "react" if t.get("act") == "reaction" else "build"
    if not short:
        state, whole = (("jobs", "Earlier build" if lent >= coming else "Building") if coming
                        else ("stock", "Done") if final else ("stock", "In stock"))
        part = whole
    else:
        state = "buy" if verb == "buy" else "todo"
        whole, part = f"{verb.capitalize()} {amount(short)}", f"To {verb}"
    jobs = min(100.0, coming * 100 / qty) if qty else 0.0
    stock = max(0.0, min(100.0 - jobs, (qty - short - coming) * 100 / qty)) if qty and not final else 0.0
    more = t.get("more", 0)
    # The hover: a name and a value a row, nothing beside them. (A fourth entry draws the value
    # as the tile's own badge: amber when the hub is your choice.)
    rows = [["Need", f"{qty:,}", ""]]
    if more:
        sp = t.get("spare") or {}                    # the tree's tile: {how, isk}; the model's: how, with spare_isk beside it
        how, got = (sp.get("how"), sp.get("isk")) if isinstance(sp, dict) else (sp, t.get("spare_isk"))
        sold = {"jbv": "Sold at JBV", "jsv": "Sold at JSV", "fountain": "Sold in Fountain"}.get(how)
        rows.append(["Spare", f"{more:,}", ""])
        if ready:
            rows.append(["Spare made", f"{ready:,}", ""])
        if sold:
            rows.append([sold, fmt_isk(got or 0), ""])
    if covered:
        rows.append(["Already covered", f"{covered:,}", ""])
    rows += [["In stock", f"{have:,}", ""],
             ["Building", f"{coming - lent:,}", ""],
             *([["Earlier build", f"{lent:,}", ""]] if lent else []),
             ["Still short", f"{short:,}", ""],
             ["Price each", fmt_isk(t.get("price") or 0) + (f" · {t['src']}" if t["kind"] == "buy" and t.get("src") else ""), ""]]
    if t.get("below"):
        w = t["below"]
        rows += [[label, f"{w[k]:,}", ""] for k, label in (("react", "React below"), ("build", "Build below"), ("run", "Running below")) if w[k]]
    f = t.get("fountain")
    if f and f.get("top"):
        rows.append(["Fountain market", fmt_isk(f["top"]), ""])
        if (f.get("saves") or 0) >= 1:
            rows.append(["Fountain saves", fmt_isk(f["saves"]), ""])
    if t.get("at"):
        rows.append(["Reacted in" if t.get("act") == "reaction" else "Built in", t["at"], "", "is-set" if t.get("moved") else "is-at"])
    return {"covered": covered, "state": state, "face": amount(qty), "says": whole, "says_part": part,
            "bar": [round(stock, 2), round(jobs, 2)], "part": bool(coming and short), "card": rows}


def _still_short(res: mfg.Result) -> dict[int, int]:
    """Per item: what is still to make (units) or buy, after stock and running jobs."""
    out = dict(res.plan.buy)
    for st in res.plan.steps:
        if st.row is None:
            out[st.type_id] = out.get(st.type_id, 0) + st.units_needed
    return out


# ------------------------------------------------------------------ started builds

def _all(db: Session) -> dict:
    return _get_json(db, STARTED_KEY, {}) or {}


def started(db: Session) -> list[dict]:
    """This account's started builds, oldest first."""
    return list(_all(db).get(owner.current()) or [])


def _job_steps(res: mfg.Result) -> dict[str, dict]:
    """The jobs a costed list still has to install (after stock and running jobs), by item:
    {item: {runs, per_run, takes}}."""
    steps: dict[str, dict] = {}
    for st in res.plan.steps:
        d = steps.setdefault(str(st.type_id), {"runs": 0, "per_run": st.recipe.units_per_run, "takes": {}})
        d["runs"] += st.runs
        for m, n in st.materials.items():
            d["takes"][str(m)] = d["takes"].get(str(m), 0) + n
    return steps


def _plan_of(res: mfg.Result, *, fees_paid: float = 0.0, bought: dict[int, int] | None = None) -> dict:
    """What the plan says, to hold the actual figures against later. fees_paid: what its
    counted jobs were already charged; bought: units already bought for it (they join what is
    still to buy, never past what the whole list buys), so both sides stay whole."""
    still = {int(t): int(n) for t, n in res.plan.buy.items() if n > 0}
    early = {int(t): max(0, min(int(n), int(res.before.buy.get(t, 0)) - still.get(int(t), 0)))
             for t, n in (bought or {}).items()}
    units = {t: still.get(t, 0) + early.get(t, 0) for t in set(still) | set(early) if still.get(t, 0) + early.get(t, 0) > 0}
    return {"fees": fees_paid + res.job_cost,
            # what the plan priced those units at: still to buy, and bought so far
            "buy": res.material_cost + sum(n * res.price.get(t, 0) for t, n in early.items()),
            "sale": res.sell_net, "profit": res.profit,
            # the share of a sale left after market fees and shipping out (1 for a contract sale)
            "keep": (res.sell_net / res.sell_gross) if res.sell_gross else 1.0,
            "buy_units": {str(t): n for t, n in units.items()},
            "sell_units": {str(t): int(n) for t, n in (res.sold_units or {}).items() if n > 0}}


def start(db: Session, name: str, res: mfg.Result, data: dict, now: datetime | None = None) -> dict:
    """Commit the list on screen as a build: its jobs (after stock and running jobs) and what
    the plan says on the day are stored, with the list itself, so the build can be put back
    on the steps at any time. From here on it is tracked: jobs, fees, purchases and sales."""
    items = [{"type_id": r["type_id"], "units": r["units"]} for r in data["rows"]]
    b = {"id": uuid.uuid4().hex[:10], "name": (name or "").strip()[:80] or _auto_name(res, items),
         "at": (now or utcnow()).isoformat(), "items": items, "steps": _job_steps(res), "seen": {}, "done": False,
         "plan": _plan_of(res), "list": clean(data)}
    me = owner.current()
    # one step under the write lock: a jobs sync counting jobs at this moment keeps its change, and so does this
    change_json(db, STARTED_KEY, {}, lambda everything: {**everything, me: list(everything.get(me) or []) + [b]})
    return b


def _auto_name(res: mfg.Result, items: list[dict]) -> str:
    return ", ".join(f"{i['units']}× {res.names.get(i['type_id'], i['type_id'])}" for i in items[:3]) or "Build"


def finish(db: Session, bid: str, now: datetime | None = None, keep: bool = True) -> bool:
    """End a committed build: nothing is held for it any more. Finished (keep), it moves to the
    past builds, where its plan stays beside what it really cost. Dropped (keep=False: you
    backed out of it), nothing is kept of it."""
    me = owner.current()
    if not any(b["id"] == bid for b in started(db)):
        return False
    took: list[dict] = []

    def release(everything: dict):
        gone = next((b for b in everything.get(me) or [] if b["id"] == bid), None)
        if gone is None:                         # released a moment ago by another request
            return None
        took.append(gone)                        # as it stands now: with every job counted so far
        return {**everything, me: [b for b in everything[me] if b["id"] != bid]}

    change_json(db, STARTED_KEY, {}, release)
    if not took:
        return False
    if not keep:
        return True
    closed = {**took[0], "closed": (now or utcnow()).isoformat()}
    change_json(db, PAST_KEY, {}, lambda everything: {
        **everything, me: (list(everything.get(me) or []) + [closed])[-PAST_KEEP:]})
    return True


def past(db: Session) -> list[dict]:
    """This account's released builds, newest first."""
    return list(reversed((_get_json(db, PAST_KEY, {}) or {}).get(owner.current()) or []))


def _link_jobs(db: Session, everything: dict) -> bool:
    """Write each counted job's build onto its history row (and make the row if the job was
    counted before history was kept), so the build's fees outlive the job. True when a row
    changed."""
    want = {int(k): b["id"] for builds in everything.values() for b in builds for k in _counted(b)}
    if not want:
        return False
    changed = False
    rows = {h.job_id: h for h in db.scalars(select(JobHistory).where(JobHistory.job_id.in_(list(want))))}
    for j in db.scalars(select(IndustryJob).where(IndustryJob.job_id.in_([k for k in want if k not in rows]))):
        rows[j.job_id] = h = JobHistory(
            job_id=j.job_id, owner_type=j.owner_type, owner_id=j.owner_id, installer_id=j.installer_id,
            activity_id=j.activity_id, blueprint_type_id=j.blueprint_type_id, product_type_id=j.product_type_id,
            runs=j.runs, cost=j.cost, location_id=j.location_id, facility_id=j.facility_id,
            start_date=j.start_date, end_date=j.end_date, status=j.status, first_seen_at=utcnow())
        db.add(h)
        changed = True
    for jid, h in rows.items():
        if h.build_id != want[jid]:
            h.build_id = want[jid]
            changed = True
    if changed:
        db.flush()
    return changed


def actuals(db: Session, builds: list[dict]) -> dict[str, dict]:
    """What each of these builds has really cost and brought in so far, from the job history
    and from every wallet the app reads (personal and corporation). {build id: {...}}:

    fees / jobs / cancelled: what the game charged for the jobs counted towards it (a job
      only partly for the build counts by its share of the runs), how many jobs, and how many
      more were cancelled in game (their fees are in, their runs are not).
    bought / bought_units: market buys since its list was put together (b["began"]; since it
      started for a build without one), of what it planned to buy, up to
      the planned amount of each (the oldest build takes a purchase first).
    sold / sold_units: what it builds, sold since it started, up to the units built: market
      sales, plus sales by contract or typed in by hand (build_sales).
    sold_contract / sold_contract_units / sales: the off-market part of that, and its rows.
    sold_all / profit: once every unit is sold, the actual profit: the sale as it came in,
      less the plan's cost with the job fees and the purchases swapped for what was really
      paid wherever those are complete (profit_actual says which were).

    bought_contract / bought_contract_units: the part of that bought by contract (build_buys:
      a corp mate's minerals never reach the wallet's market lines, so they are read from
      the item exchanges your characters accepted), at each item's share of the price paid.

    A purchase that is not all seen, on the market or in a contract, stays at its planned
    figure."""
    out = {b["id"]: {"fees": 0.0, "jobs": 0, "cancelled": 0, "bought": 0.0, "bought_units": 0,
                     "bought_contract": 0.0, "bought_contract_units": 0, "buys": [], "bought_by": {}, "sold": 0.0,
                     "sold_units": 0, "sold_contract": 0.0, "sold_contract_units": 0, "sales": [],
                     "sell_units": 0, "sold_all": False, "profit": None, "profit_actual": []}
           for b in builds}
    if not builds:
        return out
    ids = [int(k) for b in builds for k in _counted(b)]
    hist = {h.job_id: h for h in db.scalars(select(JobHistory).where(JobHistory.job_id.in_(ids)))} if ids else {}
    for b in builds:
        for key, (_t, runs) in _counted(b).items():      # a cancelled job's fee was paid too
            h = hist.get(int(key))
            if h is None or not h.cost:
                continue
            out[b["id"]]["fees"] += h.cost * (min(runs, h.runs or runs) / h.runs if h.runs else 1.0)
            if key in b["seen"]:
                out[b["id"]]["jobs"] += 1
            else:
                out[b["id"]]["cancelled"] += 1
    order = sorted(builds, key=lambda b: b["at"])
    types = {int(t) for b in order for k in ("buy_units", "sell_units") for t in (b.get("plan") or {}).get(k, {})}
    if not types:
        return out
    buyers = sorted(order, key=_opened)             # purchases: the build that began first takes first
    since = min(_opened(b) for b in order)
    left = {b["id"]: {"buy": {int(t): n for t, n in (b.get("plan") or {}).get("buy_units", {}).items()},
                      "sell": {int(t): n for t, n in (b.get("plan") or {}).get("sell_units", {}).items()}}
            for b in order}
    for tx in db.scalars(select(WalletTransaction).where(
            WalletTransaction.type_id.in_(types), WalletTransaction.date >= since).order_by(WalletTransaction.date)):
        qty, side = int(tx.quantity or 0), ("buy" if tx.is_buy else "sell")
        for b in (buyers if tx.is_buy else order):
            if qty <= 0:
                break
            room = left[b["id"]][side].get(tx.type_id, 0)
            opens = _opened(b) if tx.is_buy else _when(b["at"])
            if room <= 0 or _aware(tx.date) < opens or (b.get("closed") and _aware(tx.date) > _when(b["closed"])):
                continue
            take = min(qty, room)
            left[b["id"]][side][tx.type_id] = room - take
            qty -= take
            o = out[b["id"]]
            if tx.is_buy:
                o["bought"] += take * tx.unit_price
                o["bought_units"] += take
                o["bought_by"][tx.type_id] = o["bought_by"].get(tx.type_id, 0) + take
            else:
                o["sold"] += take * tx.unit_price
                o["sold_units"] += take
    _contract_buys(db, buyers, left, out, since)
    _off_market_sales(db, order, left, out)
    for b in builds:
        out[b["id"]]["unsold"] = {t: n for t, n in left[b["id"]]["sell"].items() if n > 0}   # by item: what is still its to sell
        _actual_profit(b, out[b["id"]])
    return out


def _contract_buys(db: Session, order: list[dict], left: dict, out: dict, since) -> None:
    """Materials bought by contract (build_buys: a corp mate's minerals, say) count like market
    purchases: the oldest build that planned to buy the item and still has units of it to buy
    takes them, at the share of the contract's price those units stand for."""
    from app.models import BuildBuy
    types = {t for b in order for t in left[b["id"]]["buy"]}
    if not types:
        return
    for row in db.scalars(select(BuildBuy).where(BuildBuy.type_id.in_(types), BuildBuy.date >= since).order_by(BuildBuy.date)):
        qty, each = int(row.quantity or 0), (float(row.price or 0) / row.quantity if row.quantity else 0.0)
        for b in order:
            if qty <= 0:
                break
            room = left[b["id"]]["buy"].get(row.type_id, 0)
            if room <= 0 or _aware(row.date) < _opened(b) or (b.get("closed") and _aware(row.date) > _when(b["closed"])):
                continue
            take = min(qty, room)
            left[b["id"]]["buy"][row.type_id] = room - take
            qty -= take
            o = out[b["id"]]
            o["bought"] += take * each
            o["bought_units"] += take
            o["bought_by"][int(row.type_id)] = o["bought_by"].get(int(row.type_id), 0) + take
            o["bought_contract"] += take * each
            o["bought_contract_units"] += take
            o["buys"].append({"id": row.id, "type_id": int(row.type_id), "units": take, "price": take * each})


def _off_market_sales(db: Session, order: list[dict], left: dict, out: dict) -> None:
    """Sales by contract and sales typed in by hand. One you moved goes to the build you chose,
    whole. Any other goes to the oldest build of that item that still has units to sell: a
    hull is often sold after its build was released, so a released build takes it too."""
    from sqlalchemy import or_
    from app.models import BuildSale
    from app.services.build_sales import NOT_A_SALE
    by_id = {b["id"]: b for b in order}
    types = {t for b in order for t in left[b["id"]]["sell"]}
    rows = list(db.scalars(select(BuildSale).where(or_(BuildSale.type_id.in_(types), BuildSale.build_id.in_(list(by_id))))
                           .order_by(BuildSale.date, BuildSale.id)))

    def give(b: dict, s, units: int, isk: float) -> None:
        o = out[b["id"]]
        o["sold"] += isk
        o["sold_units"] += units
        o["sold_contract"] += isk
        o["sold_contract_units"] += units
        o["sales"].append({"id": s.id, "contract_id": s.contract_id, "type_id": int(s.type_id), "units": units,
                           "isk": isk, "date": _aware(s.date).isoformat()})
        room = left[b["id"]]["sell"]
        room[int(s.type_id)] = max(0, room.get(int(s.type_id), 0) - units)

    def price_of(s) -> float:
        return float(s.price_typed if s.price_typed is not None else (s.price or 0.0))

    for s in rows:                                   # the ones you placed yourself come first
        if s.build_id and s.build_id != NOT_A_SALE and s.build_id in by_id and (s.quantity or 0) > 0:
            give(by_id[s.build_id], s, int(s.quantity), price_of(s))
    for s in rows:
        qty = int(s.quantity or 0)
        if s.build_id or qty <= 0:
            continue
        for b in order:
            if qty <= 0:
                break
            room = left[b["id"]]["sell"].get(int(s.type_id), 0)
            if room <= 0 or _aware(s.date) < _when(b["at"]):
                continue
            take = min(qty, room)
            give(b, s, take, price_of(s) * take / int(s.quantity))
            qty -= take


def _actual_profit(b: dict, o: dict) -> None:
    """The profit as it came out, once every unit the build set out to sell is sold."""
    pl = b.get("plan") or {}
    want = sum(int(n) for n in (pl.get("sell_units") or {}).values())
    o["sell_units"] = want
    o["sold_all"] = bool(want) and o["sold_units"] >= want
    if not o["sold_all"] or pl.get("sale") is None or pl.get("profit") is None:
        return
    cost = pl["sale"] - pl["profit"]                 # everything the plan counted, stock included
    if (b.get("done") or b.get("closed")) and pl.get("fees") is not None and o["jobs"]:
        cost += o["fees"] - pl["fees"]
        o["profit_actual"].append("fees")
    buy_units = sum(int(n) for n in (pl.get("buy_units") or {}).values())
    if buy_units and o["bought_units"] >= buy_units and pl.get("buy") is not None:
        cost += o["bought"] - pl["buy"]
        o["profit_actual"].append("buy")
    market = o["sold"] - o["sold_contract"]
    o["profit"] = market * float(pl.get("keep", 1.0)) + o["sold_contract"] - cost


def _opened(b: dict) -> datetime:
    """When a build's purchases start to count: when its list was put together (the buying is
    done before Start), or its start for a build that never kept that."""
    try:
        return min(_when(b["began"]), _when(b["at"])) if b.get("began") else _when(b["at"])
    except (TypeError, ValueError):
        return _when(b["at"])


def _when(text: str) -> datetime:
    d = datetime.fromisoformat(text)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def installed(b: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for t, runs in b["seen"].values():
        out[str(t)] = out.get(str(t), 0) + runs
    return out


def _counted(b: dict) -> dict:
    """Every job ever counted towards a build: the ones that still count and the cancelled ones."""
    return {**(b.get("cancelled") or {}), **b["seen"]}


CANCEL_MARGIN = timedelta(minutes=10)


def _uncount_cancelled(db: Session, everything: dict) -> bool:
    """A job the history says was cancelled (it left the game's list before its end) no longer
    counts as installed: it moves from "seen" to "cancelled" and a finished build is open
    again. A job that is listed again after all (the list came back short for one sync) leaves
    "cancelled", and observe() counts it afresh. True when something moved.

    Only a job that went clearly before its end counts as cancelled here: one that left the
    list within CANCEL_MARGIN of its end was most likely delivered on the dot, seen by a
    server whose clock runs a little behind the game's."""
    ids = {int(k) for builds in everything.values() for b in builds for k in _counted(b)}
    if not ids:
        return False
    gone = {jid for jid, closed, end in db.execute(
        select(JobHistory.job_id, JobHistory.closed_at, JobHistory.end_date).where(
            JobHistory.job_id.in_(ids), JobHistory.status == "cancelled"))
        if closed is not None and end is not None and _aware(closed) < _aware(end) - CANCEL_MARGIN}
    moved = False
    for builds in everything.values():
        for b in builds:
            was = b.get("cancelled") or {}
            for key in [k for k in b["seen"] if int(k) in gone]:
                was[key] = b["seen"].pop(key)
                b["done"] = False
                moved = True
            for key in [k for k in was if int(k) not in gone]:
                del was[key]
                moved = True
            if was:
                b["cancelled"] = was
            else:
                b.pop("cancelled", None)
    return moved


def observe(db: Session) -> bool:
    """Count installed jobs towards the started builds (every account's). A job goes to the
    oldest build that still needs the item (a part with "How many" set needs that many); its
    runs count once per account, and a job bigger than one build needs carries on to the
    next. Jobs are remembered by id, so a delivered job stays
    counted; a cancelled one stops counting. Runs with each jobs sync and when the Planner
    opens. True when something changed."""
    everything = _all(db)                 # a look first, with no lock: most of the time nothing has changed
    changed = _count_jobs(db, everything)
    if changed:
        # Something to write: do it again as one step on what is stored at this moment, so a
        # build started or released by a page meanwhile is not written over.
        everything = change_json(db, STARTED_KEY, {}, lambda now: now if _count_jobs(db, now) else None)
    linked = _link_jobs(db, everything)
    return changed or linked


def _count_jobs(db: Session, everything: dict) -> bool:
    """observe()'s work on one copy of the started builds, changed in place. True when it changed."""
    uncounted = _uncount_cancelled(db, everything)
    if not any(not b["done"] for builds in everything.values() for b in builds):
        return uncounted
    jobs = [j for j in db.scalars(select(IndustryJob).where(
        IndustryJob.activity_id.in_(list(supply.JOB_ACTIVITIES)))) if j.product_type_id]
    jobs.sort(key=lambda j: _aware(j.start_date))
    # Running jobs are dealt out afresh each time, so a better home found later gets them.
    # A delivered one stays put: what it made may be in a later job already.
    running = {str(j.job_id) for j in jobs if j.status in supply.RUNNING}
    # ...and the jobs whose output is in no hangar yet (delivered, and not read) beside them.
    making = running | {str(j.job_id) for j in supply.delivered_unseen(db)}
    stock = _hangars(db)
    changed = uncounted
    for builds in everything.values():
        before = [(dict(b["seen"]), b["done"], b.get("left")) for b in builds]
        for b in builds:
            b["seen"] = {k: v for k, v in b["seen"].items() if k not in running}
            b["done"] = False                                  # worked out again below
        have = [installed(b) for b in builds]
        placed = {k for b in builds for k in b["seen"]}
        # "How many" set on a part (make 40 where the build needs 13): the build wants that
        # many runs of it, also when the number was raised after the build was committed.
        asked = [{str(t): int(n) for t, n in (list_of(b).get("make_total") or {}).items() if n} for b in builds]

        def wants(i: int, t: str) -> int:
            d = builds[i]["steps"][t]
            return max(d["runs"], -(-asked[i].get(t, 0) // max(1, d.get("per_run", 1))))

        def live_units() -> dict[str, dict[int, int]]:
            out: dict[str, dict[int, int]] = {}
            for b in builds:
                mine = out.setdefault(b["id"], {})
                for key, (t, runs) in b["seen"].items():
                    if key in making:
                        mine[int(t)] = mine.get(int(t), 0) + int(runs) * (b["steps"].get(str(t)) or {}).get("per_run", 1)
            return out

        def deal(j, room: dict[int, int]) -> bool:
            """Whose job is it: the oldest build that still needs the item. What is left over carries on."""
            key, t, left, did = str(j.job_id), str(j.product_type_id), j.runs or 0, False
            for i in sorted(i for i, n in room.items() if n > 0):
                take = min(left, room[i])
                if take <= 0:
                    break
                builds[i]["seen"][key] = [j.product_type_id, take]
                have[i][t] = have[i].get(t, 0) + take
                left -= take
                did = True
            return did

        def open_to(j) -> list[int]:
            t = str(j.product_type_id)
            return [i for i, b in enumerate(builds) if t in b["steps"] and _aware(j.start_date) >= _when(b["at"])]
        # A finished job met for the first time: its output is in a hangar, so it is counted by the plan alone.
        for j in jobs:
            if str(j.job_id) not in running and str(j.job_id) not in placed:
                t = str(j.product_type_id)
                deal(j, {i: wants(i, t) - have[i].get(t, 0) for i in open_to(j)})
        # The rest by what each build still needs right now (standing): hulls before their
        # parts, so a part is not held for a hull whose job already took it.
        height: dict[str, int] = {}
        for b in builds:
            for n, t in enumerate(reversed(_order(b["steps"]))):
                height[t] = max(height.get(t, 0), n)
        todo = [j for j in jobs if str(j.job_id) in running]
        todo.sort(key=lambda j: (-height.get(str(j.product_type_id), 0), _aware(j.start_date)))
        stand = standing(builds, stock, live_units())
        for j in todo:
            t = j.product_type_id
            if deal(j, {i: stand[i]["left"].get(t, 0) for i in open_to(j)}):
                stand = standing(builds, stock, live_units())
        # Done: nothing left to install. (A part that came another way is not waited for.)
        for b, st in zip(builds, stand):
            b["left"] = {str(t): n for t, n in st["left"].items()}
            b["done"] = not b["left"]
        if before != [(b["seen"], b["done"], b.get("left")) for b in builds]:
            changed = True
    return changed


def progress(b: dict) -> dict:
    have, left = installed(b), b.get("left")
    total = sum(d["runs"] for d in b["steps"].values())
    if left is None:                                           # (a build not looked at since it was committed)
        left = {t: d["runs"] - have.get(t, 0) for t, d in b["steps"].items() if have.get(t, 0) < d["runs"]}
    done = sum(d["runs"] - min(d["runs"], left.get(t, 0)) for t, d in b["steps"].items())
    return {"runs": total, "installed": done, "pct": (done * 100 // total) if total else 100,
            "jobs_left": sum(1 for t in b["steps"] if left.get(t, 0) > 0)}


def held_by(b: dict) -> dict[int, int]:
    """What one started build still holds back: see the module text."""
    if b["done"]:
        return {}
    have = installed(b)
    take: dict[int, float] = {}
    make: dict[int, float] = {}
    for t, d in b["steps"].items():
        left = max(0, d["runs"] - have.get(t, 0))
        if not left or not d["runs"]:
            continue
        part = left / d["runs"]
        make[int(t)] = make.get(int(t), 0) + left * d["per_run"]
        for m, n in d["takes"].items():
            take[int(m)] = take.get(int(m), 0) + n * part
    out = {}
    for m, n in take.items():
        keep = int(-(-(n - make.get(m, 0)) // 1))            # round up
        if keep > 0:
            out[m] = keep
    return out


def _order(steps: dict) -> list[str]:
    """A build's made items, each after everything it goes into (hull before its parts)."""
    takers: dict[str, set[str]] = {t: set() for t in steps}
    for c, d in steps.items():
        for m in d["takes"]:
            if str(m) in takers and str(m) != c:
                takers[str(m)].add(c)
    out: list[str] = []
    seen: set[str] = set()

    def put(t: str) -> None:
        if t in seen:
            return
        seen.add(t)
        for c in sorted(takers[t]):
            put(c)
        out.append(t)
    for t in sorted(steps):
        put(t)
    return out


def _up(n: float) -> int:
    return int(-(-(n - 1e-9) // 1))


def standing(builds: list[dict], stock: dict[int, int], making: dict[str, dict[int, int]]) -> list[dict]:
    """Where each started build stands right now, oldest first, one entry a build:
      left  {item: runs it still has to install}
      hold  {item: units it takes out of the hangars (or an older build's spare)}
      spare {item: units it makes on top of its own need ("How many") that are not in a
             hangar yet}: a later build counts on them instead of making its own.
    The oldest build is served first. What a build still needs of a part is what the jobs
    it has yet to install take; its own running jobs cover that first, then the hangars,
    then an older build's spare, and only the rest is still to make (never more than its
    plan says). So parts that reached the hangar another way are held like any other, and
    the jobs for them are no longer waited for.
    stock: units in the watched hangars. making: {build id: {item: units its own jobs have
    yet to put in a hangar}}."""
    pool = {int(t): int(n) for t, n in stock.items()}
    lent: dict[int, int] = {}
    out = []
    for b in builds:
        me = {"left": {}, "hold": {}, "spare": {}}
        out.append(me)
        if b["done"]:
            continue
        steps, have, live = b["steps"], installed(b), dict(making.get(b["id"]) or {})
        asked = {str(t): int(n) for t, n in (list_of(b).get("make_total") or {}).items() if n}
        taken = {str(m) for d in steps.values() for m in d["takes"]}
        need: dict[str, float] = {}
        for t in _order(steps):
            d = steps[t]
            per = max(1, d.get("per_run", 1))
            left = max(0, max(d["runs"], _up(asked.get(t, 0) / per)) - have.get(t, 0))
            if t in taken:
                n = _up(need.get(t, 0))
                extra = max(0, asked.get(t, 0) - _up(sum(x["takes"].get(t, 0) for x in steps.values()))) if asked.get(t) else 0
                mine = min(n, live.get(int(t), 0))
                got = min(n - mine, pool.get(int(t), 0))
                pool[int(t)] = pool.get(int(t), 0) - got
                more = min(n - mine - got, lent.get(int(t), 0))
                lent[int(t)] = lent.get(int(t), 0) - more
                if got + more:
                    me["hold"][int(t)] = got + more
                left = min(left, _up((n - mine - got - more + extra) / per))
                if extra:
                    coming = min(extra, left * per + live.get(int(t), 0) - mine)
                    if coming > 0:
                        me["spare"][int(t)] = coming
            if left:
                me["left"][int(t)] = left
            part = left / d["runs"] if d["runs"] else 0
            for m, k in d["takes"].items():
                need[str(m)] = need.get(str(m), 0) + k * part
        for m, n in need.items():
            if m not in steps and _up(n) > 0:
                me["hold"][int(m)] = _up(n)
                pool[int(m)] = max(0, pool.get(int(m), 0) - _up(n))
        for t, n in me["spare"].items():
            lent[t] = lent.get(t, 0) + n
    return out


def _hangars(db: Session) -> dict[int, int]:
    """Units in every watched hangar, added up."""
    out: dict[int, int] = {}
    for d in supply.stock_by_site(db).values():
        for t, n in d.items():
            out[t] = out.get(t, 0) + n
    return out


def _standing(db: Session, builds: list[dict]) -> list[dict]:
    if not any(not b["done"] for b in builds):
        return [{"left": {}, "hold": {}, "spare": {}} for _ in builds]
    return standing(builds, _hangars(db), {b["id"]: _in_the_making(db, b) for b in builds})


def made_by(b: dict, unsold: dict[int, int] | None = None) -> dict[int, int]:
    """The products a committed build has in the making or made and not yet sold: what its
    installed jobs give of each item it set out to sell, less what it has sold. They are its
    own until it is finished or dropped: another build of the same hull does not count them
    as on their way. unsold: {item: units it still has to sell} (actuals); without it, nothing
    is taken as sold."""
    want = {int(t): int(n) for t, n in ((b.get("plan") or {}).get("sell_units") or {}).items()}
    if not want:
        want = {int(i["type_id"]): int(i["units"]) for i in b.get("items") or []}
    have = installed(b)
    out = {}
    for t, units in want.items():
        d = b["steps"].get(str(t))
        if not d or units <= 0:
            continue
        made = min(units, min(have.get(str(t), 0), d["runs"]) * d["per_run"])
        sold = units - (unsold or {}).get(t, units) if unsold is not None else 0
        if made - sold > 0:
            out[t] = int(made - sold)
    return out


def _ahead_of(builds: list[dict], but: str | None) -> list[dict]:
    """The builds whose holds count against a list: every one for a plan; for a committed
    build (but), only those committed before it. The oldest build is served first, so two
    builds never each hold the same stock or copies back from the other."""
    if not but:
        return list(builds)
    ids = [b["id"] for b in builds]
    return list(builds[:ids.index(but)]) if but in ids else list(builds)


def reserved(db: Session, but: str | None = None, act: dict | None = None, stand: list[dict] | None = None) -> dict[int, int]:
    """Everything this account's started builds still hold back, added up: what the jobs they
    have yet to install take out of the hangars (standing) and the products their installed
    jobs are making (made_by). but: a build to leave out (the one the list on screen belongs to: its
    stock is its own, and only builds committed before it hold anything back from it). act: actuals(db, builds) when the caller has them already."""
    builds = _ahead_of(started(db), but)
    if not builds:
        return {}
    act = act if act is not None else actuals(db, started(db) + past(db))     # (a sale goes to the oldest build, released ones too)
    stand = stand if stand is not None else _standing(db, builds)
    out: dict[int, int] = {}
    for b, st in zip(builds, stand):
        mine = dict(st["hold"])
        live = _in_the_making(db, b)                           # left out job by job instead (jobs_held)
        for t, n in made_by(b, (act.get(b["id"]) or {}).get("unsold", {})).items():
            mine[t] = mine.get(t, 0) + max(0, n - live.get(t, 0))
        for t, n in mine.items():
            if n > 0:
                out[t] = out.get(t, 0) + n
    return out


# ------------------------------------------------------------------ the list on screen and its build

PLANNING_KEY = "mfg:planning"        # {account id: list}: the plan set aside while a committed build is on screen


def clean(data: dict) -> dict:
    """A list as a build keeps it or as it is set aside: without what a page adds for its own
    use (keys starting with an underscore) and without the mark of the build it shows."""
    return {k: v for k, v in (data or {}).items() if not str(k).startswith("_") and k not in mfg.LIST_MARKS}


def own(db: Session, data: dict) -> dict | None:
    """The committed build the list on screen shows, while that build is still running."""
    bid = data.get("build_id")
    return next((b for b in started(db) if b["id"] == bid), None) if bid else None


def jobs_held(db: Session, but: str | None = None) -> dict[int, int]:
    """The jobs this account's other committed builds count as theirs: {job id: runs counted}.
    A job is its build's own whichever build is older, so it never feeds another list. but: a
    build to leave out (the one the list on screen belongs to)."""
    out: dict[int, int] = {}
    for b in started(db):
        if but and b["id"] == but:
            continue
        for key, (_t, runs) in b["seen"].items():
            out[int(key)] = out.get(int(key), 0) + int(runs)
    return out


def holds(db: Session, data: dict | None = None) -> dict:
    """What a costing is told to leave alone, as the keys mfg.compute reads: the units older
    committed builds hold (_reserved), the blueprint runs they still need (_reserved_bp) and
    every other build's own jobs (_reserved_jobs); and what the build on screen has in its
    own jobs (_own_units), which nothing held by another build is ever taken from; and what
    older builds make on top of their own need (_spare), which counts as on its way. data:
    the list on screen (its own build holds nothing against it); None for a list that is no
    build yet."""
    mine = own(db, data) if data is not None else None
    but = mine["id"] if mine else None
    live = _in_the_making(db, mine) if mine else {}
    ahead = _ahead_of(started(db), but)
    stand = _standing(db, ahead)
    spare: dict[int, int] = {}
    for st in stand:
        for t, n in st["spare"].items():
            spare[t] = spare.get(t, 0) + n
    return {"_reserved": reserved(db, but=but, stand=stand), "_reserved_bp": copies_held(db, but=but, stand=stand),
            "_reserved_jobs": jobs_held(db, but=but), "_spare": spare,
            "_own_units": live, "_own_rows": _own_rows(mine, live) if mine else {},
            "_own_parts": _own_parts(mine, live, data) if mine else {}}


def _own_rows(b: dict, live: dict[int, int]) -> dict[int, list[int]]:
    """A committed build's products its own jobs have made or are making: {item: [units in
    all, of them still in a job]}. Those are not asked for again on its steps."""
    tops = {int(r["type_id"]) for r in (b.get("list") or {}).get("rows", [])}
    out: dict[int, list[int]] = {}
    for _key, (t, runs) in b["seen"].items():
        if int(t) in tops:
            per = (b["steps"].get(str(t)) or {}).get("per_run", 1)
            out.setdefault(int(t), [0, 0])[0] += int(runs) * per
    for t, row in out.items():
        row[1] = min(row[0], live.get(t, 0))
    return out


def _own_parts(b: dict, live: dict[int, int], data: dict) -> dict[int, list[int]]:
    """A committed build's parts with a "How many" on them: {part: [units its own jobs have
    already turned out, units asked for on top of what the whole build takes]}. The spare it
    has made is not asked for a second time once its job is delivered."""
    have = installed(b)
    out: dict[int, list[int]] = {}
    for t, total in (data.get("make_total") or {}).items():
        d = b["steps"].get(str(t))
        if not d or not total:
            continue
        made = max(0, have.get(str(t), 0) * d.get("per_run", 1) - live.get(int(t), 0))
        takes = _up(sum(x["takes"].get(str(t), 0) for x in b["steps"].values()))
        if have.get(str(t)):
            out[int(t)] = [made, max(0, int(total) - takes)]
    return out


HOLD_KEYS = ("_reserved", "_reserved_bp", "_reserved_jobs", "_spare", "_own_units", "_own_rows", "_own_parts")


def _in_the_making(db: Session, b: dict) -> dict[int, int]:
    """Units of each item a build's own jobs have yet to put in a hangar: running, or delivered
    and not in a hangar read yet. They are left out of other lists job by job (jobs_held), so
    they are not held a second time as units."""
    ids = [int(k) for k in b["seen"]]
    if not ids:
        return {}
    live = set(db.scalars(select(IndustryJob.job_id).where(IndustryJob.job_id.in_(ids), IndustryJob.status.in_(supply.RUNNING))))
    live |= {j.job_id for j in supply.delivered_unseen(db)}
    out: dict[int, int] = {}
    for key, (t, runs) in b["seen"].items():
        if int(key) in live:
            per = (b["steps"].get(str(t)) or {}).get("per_run", 1)
            out[int(t)] = out.get(int(t), 0) + int(runs) * per
    return out


def copies_held(db: Session, but: str | None = None, stand: list[dict] | None = None) -> dict[int, int]:
    """Blueprint runs this account's started builds still need for jobs not yet installed, by
    product: {item: runs}. The copies for them are theirs, so another build does not count
    them as owned. but: a build to leave out (the one the list on screen belongs to)."""
    builds = _ahead_of(started(db), but)
    out: dict[int, int] = {}
    for st in (stand if stand is not None else _standing(db, builds)):
        for t, left in st["left"].items():
            out[t] = out.get(t, 0) + left
    return out


def copies_held_for(db: Session, data: dict) -> dict[int, int]:
    """copies_held, for the list on screen: its own build holds nothing against it."""
    mine = own(db, data)
    return copies_held(db, but=mine["id"] if mine else None)


def held_for(db: Session, data: dict) -> dict[int, int]:
    """What other committed builds hold back from the list on screen. The build the list itself
    shows holds nothing against it: its stock is what the list is built from."""
    mine = own(db, data)
    return reserved(db, but=mine["id"] if mine else None)


def list_of(b: dict) -> dict:
    """The list a committed build puts on the steps: its working copy when it has changes
    waiting for Update, else what was committed. (A build from before lists were kept gets
    its items back, at blueprint levels 0.)"""
    kept = b.get("work") or b.get("list")
    if kept:
        return dict(kept)
    return {"rows": [{"type_id": int(i["type_id"]), "units": int(i["units"]), "me": 0, "te": 0} for i in b.get("items") or []],
            "buy": [], "overrides": {}}


def pending(b: dict, data: dict) -> bool:
    """Whether the list on screen holds changes its build has not taken yet. (A build from
    before lists were kept has nothing to compare with: see adopt.)"""
    return bool(b.get("list")) and not mfg.same_list(data, b["list"])


def adopt(db: Session, bid: str, data: dict) -> None:
    """A build committed before builds kept their list: the list on screen, which is its own,
    becomes the list it keeps."""
    me, kept = owner.current(), clean(data)

    def put(everything: dict):
        b = next((x for x in everything.get(me) or [] if x["id"] == bid), None)
        if b is None or b.get("list"):
            return None
        b["list"] = kept
        return everything
    change_json(db, STARTED_KEY, {}, put)


def difference(b: dict, data: dict, names: dict[int, str]) -> dict:
    """What the list on screen has that its build was not committed with: {added, removed:
    [{type_id, name, units}], choices} (choices: the same items, but a choice on them changed,
    such as a part switched to Buy)."""
    def units(rows) -> dict[int, int]:
        out: dict[int, int] = {}
        for r in rows or []:
            out[int(r["type_id"])] = out.get(int(r["type_id"]), 0) + int(r.get("units") or 0)
        return out
    was, now = units((b.get("list") or {}).get("rows") or b.get("items")), units(data.get("rows"))
    line = lambda t, n: {"type_id": t, "name": names.get(t) or str(t), "units": n}      # noqa: E731
    added = [line(t, n - was.get(t, 0)) for t, n in now.items() if n > was.get(t, 0)]
    removed = [line(t, n - now.get(t, 0)) for t, n in was.items() if n > now.get(t, 0)]
    return {"added": added, "removed": removed, "choices": not added and not removed and pending(b, data)}


# The words for a list's whole-build choices, where they are named in "what changed".
_STOCK_MODES = {"watched": "Watched places", "pasted": "Pasted list only", "none": "Nothing"}
_SPARES = {"jbv": "JBV", "jsv": "JSV", "fountain": "Fountain", "keep": "Not sold"}


def changes(db: Session, was: dict, now: dict) -> list[list[str]]:
    """Every difference between two lists, one row each, as hover rows [what, from → to,
    note]: how many of each product first, then each choice made on an item (blueprint
    levels, build or buy, how many are made, who builds it and where), then the choices for
    the whole list (stock counted, characters left out). A click that takes one list for the
    other can say exactly what it changes."""
    was, now = was or {}, now or {}

    def units(d: dict) -> dict[int, int]:
        out: dict[int, int] = {}
        for r in d.get("rows") or []:
            out[int(r["type_id"])] = out.get(int(r["type_id"]), 0) + int(r.get("units") or 0)
        return out

    def ids(d: dict, k: str) -> set[int]:
        return {int(x) for x in d.get(k) or [] if str(x).lstrip("-").isdigit()}

    def per(d: dict, k: str) -> dict[int, object]:
        return {int(t): v for t, v in (d.get(k) or {}).items() if str(t).lstrip("-").isdigit()}

    def levels(d: dict) -> dict[int, tuple]:
        out: dict[int, tuple] = {}
        for r in d.get("rows") or []:
            out.setdefault(int(r["type_id"]), (int(r.get("me") or 0), int(r.get("te") or 0), bool(r.get("bpo"))))
        return out
    a, b = units(was), units(now)
    items = set(a) | set(b)
    for k in ("buy", "compressed", "compressed_off", "alchemy", "alchemy_off"):
        items |= ids(was, k) | ids(now, k)
    for k in ("overrides", "make_total", "spare_sell", "assign", "build_in", "buy_qty"):
        items |= set(per(was, k)) | set(per(now, k))
    names = mfg.names(db, items) if items else {}
    name = lambda t: names.get(t) or str(t)                                    # noqa: E731
    order = lambda ts: sorted(ts, key=lambda t: name(t).lower())               # noqa: E731
    num = lambda v: f"{int(v):,}"                                              # noqa: E731
    rows: list[list[str]] = []
    for t in order(items):                                    # how many of each product
        if a.get(t, 0) != b.get(t, 0):
            rows.append([name(t), f"{num(a.get(t, 0))} → {num(b.get(t, 0))}", f"{b.get(t, 0) - a.get(t, 0):+,}".replace("-", "−")])
    la, lb = levels(was), levels(now)
    for t in order(set(la) & set(lb)):                        # a product's own blueprint
        (m1, t1, o1), (m2, t2, o2) = la[t], lb[t]
        if m1 != m2:
            rows.append([name(t), f"ME {m1} → {m2}", ""])
        if t1 != t2:
            rows.append([name(t), f"TE {t1} → {t2}", ""])
        if o1 != o2:
            rows.append([name(t), "Copy → Original" if o2 else "Original → Copy", ""])
    ba, bb = ids(was, "buy"), ids(now, "buy")
    for t in order(ba ^ bb):                                  # build or buy
        rows.append([name(t), "Build → Buy" if t in bb else "Buy → Build", ""])
    oa, ob = per(was, "overrides"), per(now, "overrides")
    for t in order(set(oa) | set(ob)):                        # a part's blueprint and job size
        x, y = oa.get(t) or {}, ob.get(t) or {}
        for k, label in (("me", "ME"), ("te", "TE"), ("runs_per_job", "Runs a job")):
            if x.get(k) != y.get(k):
                rows.append([name(t), f"{label} {x.get(k, 'auto')} → {y.get(k, 'auto')}", ""])
        if bool(x.get("bpo")) != bool(y.get("bpo")):
            rows.append([name(t), "Copy → Original" if y.get("bpo") else "Original → Copy", ""])
    ma, mb = per(was, "make_total"), per(now, "make_total")
    for t in order(set(ma) | set(mb)):                        # made on top of the need
        if (ma.get(t) or 0) != (mb.get(t) or 0):
            rows.append([name(t), f"{num(ma[t]) if ma.get(t) else 'as needed'} → {num(mb[t]) if mb.get(t) else 'as needed'}", "made in all"])
    sa, sb = per(was, "spare_sell"), per(now, "spare_sell")
    for t in order(set(sa) | set(sb)):
        if (sa.get(t) or "jbv") != (sb.get(t) or "jbv"):
            rows.append([name(t), f"{_SPARES.get(sa.get(t) or 'jbv', '?')} → {_SPARES.get(sb.get(t) or 'jbv', '?')}", "spare sold at"])
    qa, qb = per(was, "buy_qty"), per(now, "buy_qty")
    for t in order(set(qa) | set(qb)):                        # an amount typed on the Buy step
        if qa.get(t) != qb.get(t):
            rows.append([name(t), f"{num(qa[t]) if qa.get(t) else 'worked out'} → {num(qb[t]) if qb.get(t) else 'worked out'}", "to buy"])
    for key, on, off in (("compressed", "Compressed", "Raw"), ("alchemy", "Unrefined", "Normal")):
        ca, cb = ids(was, key) - ids(was, key + "_off"), ids(now, key) - ids(now, key + "_off")
        xa, xb = ids(was, key + "_off"), ids(now, key + "_off")
        for t in order((ca ^ cb) | (xa ^ xb)):
            before = on if t in ca else off if t in xa else "Cheaper one"
            after = on if t in cb else off if t in xb else "Cheaper one"
            if before != after:
                rows.append([name(t), f"{before} → {after}", ""])
    wa, wb = per(was, "assign"), per(now, "assign")
    ia, ib = per(was, "build_in"), per(now, "build_in")
    people = ({int(x) for x in wa.values() if x} | {int(x) for x in wb.values() if x}
              | ids(was, "slot_off") | ids(now, "slot_off"))
    who: dict[int, str] = {}
    if people:
        from app.models import Character
        who = {c.character_id: c.name for c in db.scalars(select(Character).where(Character.character_id.in_(people)))}
    for t in order(set(wa) | set(wb)):                        # who builds it
        if wa.get(t) != wb.get(t):
            rows.append([name(t), f"{who.get(int(wa[t]), '?') if wa.get(t) else 'Automatic'} → {who.get(int(wb[t]), '?') if wb.get(t) else 'Automatic'}", "built by"])
    if ia != ib:                                              # where it is built
        hubs = {h.system_id: h.name for h in mfg.hub_systems(db)}
        for t in order(set(ia) | set(ib)):
            if ia.get(t) != ib.get(t):
                rows.append([name(t), f"{hubs.get(int(ia[t]), '?') if ia.get(t) else 'Usual hub'} → {hubs.get(int(ib[t]), '?') if ib.get(t) else 'Usual hub'}", "built in"])
    for c in sorted(ids(was, "slot_off") ^ ids(now, "slot_off"), key=lambda c: who.get(c, "")):
        rows.append([who.get(c, str(c)), "In → Left out" if c in ids(now, "slot_off") else "Left out → In", ""])
    ca, cb = supply.stock_choice(was), supply.stock_choice(now)
    if ca["mode"] != cb["mode"]:
        rows.append(["Stock counted", f"{_STOCK_MODES[ca['mode']]} → {_STOCK_MODES[cb['mode']]}", ""])
    if ca["off"] != cb["off"]:
        rows.append(["Places left out", f"{len(ca['off'])} → {len(cb['off'])}", ""])
    if (ca["manual"] or "").strip() != (cb["manual"] or "").strip():
        lines = lambda t: len([x for x in (t or "").splitlines() if x.strip()])    # noqa: E731
        rows.append(["Pasted list", f"{lines(ca['manual'])} → {lines(cb['manual'])}", "lines"])
    if bool(was.get("use_jobs", True)) != bool(now.get("use_jobs", True)):
        rows.append(["Running jobs", "Counted → Left out" if was.get("use_jobs", True) else "Left out → Counted", ""])
    # anything else a list can hold: named, so nothing differs without a row
    seen = {"rows", "buy", "overrides", "make_total", "spare_sell", "buy_qty", "compressed", "compressed_off", "alchemy",
            "alchemy_off", "assign", "build_in", "slot_off", "stock_mode", "stock_off", "stock_manual", "use_jobs", "project_id",
            "capital_me", "capital_te", "stockpile", "stock_home", *mfg.LIST_MARKS}
    plain = lambda v: json.dumps(v, sort_keys=True, default=str)               # noqa: E731
    for k in sorted((set(was) | set(now)) - seen):
        if not str(k).startswith("_") and plain(was.get(k)) != plain(now.get(k)):
            rows.append([str(k).replace("_", " ").capitalize(), "changed", ""])
    return rows


def stash(db: Session, data: dict) -> bool:
    """The list on screen is about to be replaced. When it shows a committed build, give it
    back to that build: as its working copy when it has changes waiting for Update. True
    when the list went to a build (so nothing else needs keeping)."""
    mine = own(db, data)
    if mine is None:
        return False
    me, kept = owner.current(), clean(data)

    def put(everything: dict):
        b = next((x for x in everything.get(me) or [] if x["id"] == mine["id"]), None)
        if b is None:
            return None
        dirty = False
        if not b.get("list"):                              # (a build from before lists were kept)
            b["list"], dirty = kept, True
        if mfg.same_list(kept, b["list"]):
            if "work" in b:
                b.pop("work")
                dirty = True
        elif b.get("work") != kept:
            b["work"], dirty = kept, True
        return everything if dirty else None
    change_json(db, STARTED_KEY, {}, put)
    return True


def parked(db: Session) -> dict | None:
    """The plan set aside while a committed build is on screen, if there is one."""
    kept = (_get_json(db, PLANNING_KEY, {}) or {}).get(owner.current())
    return kept if kept and kept.get("rows") else None


def park(db: Session, data: dict | None) -> None:
    """Set the plan on screen aside (None: nothing is set aside any more)."""
    me = owner.current()

    def put(everything: dict):
        if data and data.get("rows"):
            return {**everything, me: clean(data)}
        return {k: v for k, v in everything.items() if k != me} if me in everything else None
    change_json(db, PLANNING_KEY, {}, put)


def bought_so_far(db: Session, b: dict, res: mfg.Result) -> dict[int, int]:
    """Units of each material bought for this build since its purchases began to count, up
    to what its whole list buys, after the builds that began before it took theirs."""
    probe = {**b, "plan": {**(b.get("plan") or {}), "sell_units": {},
                           "buy_units": {str(t): int(n) for t, n in res.before.buy.items() if n > 0}}}
    others = [x for x in started(db) + past(db) if x["id"] != b["id"]]
    return dict(actuals(db, others + [probe])[b["id"]]["bought_by"])


def update(db: Session, bid: str, res: mfg.Result, data: dict, now: datetime | None = None) -> dict | None:
    """Make a committed build match the list on screen (items were added, removed or a choice
    changed). Its jobs become what is installed so far plus what the list still needs; what
    it holds follows. The plan is the whole list as priced today, with the fees paid and the
    units bought so far kept in it, so the actual figures stay comparable. Everything counted
    so far stays, and so do its name and dates. The plan it had goes into its history."""
    me = owner.current()
    mine = next((b for b in started(db) if b["id"] == bid), None)
    if mine is None:
        return None
    paid = actuals(db, [mine])[bid]["fees"]                       # read before the lock is taken
    bought = bought_so_far(db, mine, res)
    items = [{"type_id": r["type_id"], "units": r["units"]} for r in data["rows"]]
    out: list[dict] = []

    def change(everything: dict):
        b = next((x for x in everything.get(me) or [] if x["id"] == bid), None)
        if b is None:
            return None
        have = installed(b)
        steps = _job_steps(res)                                   # what is still to install
        for t, d in steps.items():
            done = have.get(t, 0)
            if done and d["runs"]:                                # ...on top of what is installed
                scale = (d["runs"] + done) / d["runs"]
                d["takes"] = {m: n * scale for m, n in d["takes"].items()}
                d["runs"] += done
        for t, done in have.items():                              # installed, and no longer needed: all done
            if done and t not in steps:
                old = b["steps"].get(t) or {}
                steps[t] = {"runs": done, "per_run": old.get("per_run", 1), "takes": old.get("takes", {})}
        was = b.get("plan") or {}
        b.setdefault("updates", []).append({
            "at": (now or utcnow()).isoformat(), "items": b.get("items") or [],
            "profit": was.get("profit"), "sale": was.get("sale")})
        b["updates"] = b["updates"][-8:]
        b["items"], b["steps"] = items, steps
        b["plan"] = _plan_of(res, fees_paid=paid, bought=bought)
        b["list"] = clean(data)
        b.pop("work", None)
        b["done"] = all(have.get(t, 0) >= d["runs"] for t, d in steps.items())
        b.pop("left", None)                                    # (worked out again at the next look)
        out.append(b)
        return everything
    change_json(db, STARTED_KEY, {}, change)
    return out[0] if out else None


def set_began(db: Session, bid: str, when: datetime, res: mfg.Result | None = None) -> bool:
    """Move the day a committed build's purchases count from (the day the job was taken). Its
    planned purchases are worked out again from that day, so what was bought before Commit
    joins what is still to buy."""
    me = owner.current()
    mine = next((b for b in started(db) if b["id"] == bid), None)
    if mine is None:
        return False
    moved = {**mine, "began": when.isoformat()}
    plan = None
    if res is not None:
        paid = actuals(db, [mine])[bid]["fees"]
        plan = _plan_of(res, fees_paid=paid, bought=bought_so_far(db, moved, res))

    def move(everything: dict):
        b = next((x for x in everything.get(me) or [] if x["id"] == bid), None)
        if b is None:
            return None
        b["began"] = when.isoformat()
        if plan is not None:                                      # the purchases only: its sale and profit stand
            b["plan"] = {**(b.get("plan") or {}), "buy": plan["buy"], "buy_units": plan["buy_units"]}
        return everything
    change_json(db, STARTED_KEY, {}, move)
    return True


# ------------------------------------------------------------------ fee check

FEE_CHECK_HOURS = 36          # only fresh jobs: the index and CCP's prices move every day


def fee_check(db: Session, now: datetime | None = None) -> dict:
    """Predicted job fee against what the game charged, for jobs installed in the last day
    and a half in a structure you have set up. {jobs, paid, predicted, off_pct, rows}; rows are
    the furthest off first. Nothing to compare: jobs = 0."""
    now = now or utcnow()
    rec = mfg.recipes(db)
    sites = {r.structure_id: r for r in db.scalars(select(MfgStructure))}
    rows = []
    jobs = [j for j in db.scalars(select(IndustryJob).where(
        IndustryJob.activity_id.in_(list(supply.JOB_ACTIVITIES)))) if j.cost and j.product_type_id in rec]
    jobs = [j for j in jobs if (now - _aware(j.start_date)).total_seconds() <= FEE_CHECK_HOURS * 3600]
    ids = {m for j in jobs for m in rec[j.product_type_id].materials}
    adjusted = mfg.adjusted_prices(db, ids) if ids else {}
    names = mfg.names(db, {j.product_type_id for j in jobs})
    for j in jobs:
        site = sites.get(j.facility_id or 0) or sites.get(j.location_id or 0)
        if site is None or not site.system_id:
            continue
        recipe = rec[j.product_type_id]
        system = db.get(MapSystem, site.system_id)
        act = "reaction" if recipe.activity == "reaction" else "manufacturing"
        idx, src = mfg.cost_index(db, site.system_id, act)
        fac = calc.Facility(mfg.structure_kind(db, site) or "NPC",
                            calc.security_band(system.security if system else None, site.system_id),
                            site.me_rig, site.te_rig, recipe.family in mfg.families(site), site.tax, idx,
                            calc.SCC_SURCHARGE, name=site.name, index_src=src)
        want = calc.job_fee(calc.eiv(recipe.materials, j.runs or 1, adjusted), fac).total
        if want <= 0:
            continue
        rows.append({"name": names.get(j.product_type_id, str(j.product_type_id)), "runs": j.runs, "paid": j.cost,
                     "predicted": want, "off_pct": (want - j.cost) / j.cost * 100, "where": site.name})
    paid = sum(r["paid"] for r in rows)
    pred = sum(r["predicted"] for r in rows)
    rows.sort(key=lambda r: -abs(r["off_pct"]))
    return {"jobs": len(rows), "paid": paid, "predicted": pred,
            "off_pct": ((pred - paid) / paid * 100) if paid else 0.0, "rows": rows[:6],
            "all": rows[:80]}                       # every receipt, for the fee check's pop-up


# ------------------------------------------------------------------ stock targets

def parse_targets(db: Session, text: str) -> tuple[dict[int, int], list[str]]:
    """Lines of "Item name 20" (a tab or spaces before the number) -> {type: keep}, and the
    lines that are not a buildable item with a number."""
    by_name = {low: tid for tid, _n, low in mfg._products(db)}
    out, bad = {}, []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        name, _sep, num = line.replace("\t", " ").rpartition(" ")
        digits = num.replace(",", "").replace(".", "")
        tid = by_name.get(name.strip().lower())
        if tid is None or not digits.isdigit():
            bad.append(line)
            continue
        out[tid] = int(digits)
    return out, bad


def targets_view(db: Session, targets: dict) -> list[dict]:
    """Items you keep on hand: what is there (every watched place), what is coming out of jobs,
    what started builds hold of it, and how many are short of the number to keep."""
    want = {int(t): int(n) for t, n in (targets or {}).items() if int(n) > 0}
    if not want:
        return []
    rec = mfg.recipes(db)
    have: dict[int, int] = {}
    for d in supply.stock_by_site(db).values():
        for t, n in d.items():
            if t in want:
                have[t] = have.get(t, 0) + n
    coming, _jobs = supply.running_jobs(db, rec, {h.system_id for h in mfg.hub_systems(db)})
    held = reserved(db)
    names = mfg.names(db, set(want))
    out = []
    for t, keep in want.items():
        free = max(0, have.get(t, 0) + coming.get(t, 0) - held.get(t, 0))
        short = max(0, keep - free)
        r = rec.get(t)
        per = r.units_per_run if r else 1
        out.append({"type_id": t, "name": names.get(t, str(t)), "keep": keep, "have": have.get(t, 0),
                    "coming": coming.get(t, 0), "held": held.get(t, 0), "short": short,
                    "reaction": bool(r and r.activity == "reaction"), "per_run": per,
                    "runs": -(-short // per) if short else 0})
    return sorted(out, key=lambda x: (-bool(x["short"]), x["name"]))


def tied_up(res, waves: list[dict], profit: float | None) -> dict | None:
    """The money this build holds from the first purchase to the sale, wave by wave. It
    starts with what you still buy, the stock it uses (at today's price: that has to be
    bought again), paid blueprint copies and jump fuel; each wave adds its job fees when it
    goes in; the sale gives all of it back. {steps: [{n, at, seconds, adds, total, pct, w}],
    start, peak, seconds, days, per_day: profit for each day the money is held, month_pct:
    that profit as a share of the peak, scaled to 30 days}. None for a build with no jobs."""
    seconds = sum(w["seconds"] for w in waves)
    if not waves or seconds <= 0:
        return None
    start = res.material_cost + res.stock_used + res.bpc_cost + res.haul_cost
    total, at, steps = start, 0.0, []
    for w in waves:
        adds = sum(r.get("fee") or 0 for r in w["rows"])
        total += adds
        steps.append({"n": w["n"], "at": at, "seconds": w["seconds"], "adds": adds, "total": total})
        at += w["seconds"]
    peak = total
    for st in steps:
        st["pct"] = round(100 * st["total"] / peak, 1) if peak else 0
        st["w"] = max(1, round(100 * st["seconds"] / seconds))
    days = seconds / 86400
    return {"steps": steps, "start": start, "peak": peak, "seconds": seconds, "days": days,
            "per_day": (profit / days) if profit is not None else None,
            "month_pct": (100 * profit / peak * 30 / days) if profit is not None and peak else None}
