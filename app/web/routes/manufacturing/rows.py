"""Industry › Manufacturing: the build list: search, add and edit rows, steps, price skips, buy and stock choices."""
from app.db import get_db
from app.security import require_csrf
from app.services import mfg
from app.services import mfg_supply as supply
from app.web.templating import flash
from fastapi import Depends
from fastapi import HTTPException
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from fastapi import APIRouter
from app.web.routes.manufacturing._common import BASE, _back, _int, _units, too_big
from app.web.routes.manufacturing.plan import _count_buys

router = APIRouter()


@router.get("/search")
def search(q: str = "", db: Session = Depends(get_db, scope="function")):
    if len(q.strip()) < 2:
        return JSONResponse([])
    return JSONResponse(mfg.search(db, q))


@router.get("/defaults")
def item_defaults(type_id: int, db: Session = Depends(get_db, scope="function")):
    data = mfg.project_data(mfg.draft(db))
    d = mfg.defaults_for(db, type_id, data)
    db.commit()
    return JSONResponse(d)


@router.post("/add")
async def add(request: Request, db: Session = Depends(get_db, scope="function")):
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
    if too_big(request, db, data):
        return _back(request, anchor="list")
    mfg.save_project_data(row, data)
    db.commit()
    if fresh:                       # first item of a new build: top of the page, groups folded
        return RedirectResponse(BASE + "?fresh=1", status_code=303)
    return _back(request, anchor="list")


@router.post("/row/{i}")
async def edit_row(request: Request, i: int, db: Session = Depends(get_db, scope="function")):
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
        if r.get("kind") == "capital":
            data["capital_me"], data["capital_te"] = r["me"], r["te"]
        r["runs_per_job"] = mfg.row_runs(r)
    if too_big(request, db, data):
        return _back(request, anchor="list")
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="list")


@router.post("/bulk-add")
async def bulk_add(request: Request, db: Session = Depends(get_db, scope="function")):
    """Paste a list: one `name quantity [ME] [TE]` per line, TE 0 unless given."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    text = str(form.get("lines", ""))
    fit = mfg.fit_as_lines(text)                    # a pasted ship fit: its hull and modules, counted
    if fit:
        text = "\n".join("{} | {} | 0".format(*ln.rsplit(" ", 1)) for ln in fit.splitlines())
    rows, bad = mfg.parse_bulk(db, text)
    if fit:
        bad = [b.split(" | ")[0] for b in bad]       # the names it cannot build, as they were pasted
    row = mfg.draft(db)
    data = mfg.project_data(row)
    for tid, units, me, te in rows:
        # a fit carries no ME / TE: each item gets the ones it would get added by hand
        mfg.new_row(db, data, tid, units, None if fit else me, None if fit else te)
    if too_big(request, db, data):
        return _back(request, anchor="list")
    mfg.save_project_data(row, data)
    db.commit()
    msg = f"Added {len(rows)} item{'s' if len(rows) != 1 else ''} to the build." if rows else ""
    if bad:
        shown = "; ".join(bad[:5]) + (f" and {len(bad) - 5} more" if len(bad) > 5 else "")
        msg += (" " if msg else "") + (f"Not something you can build: {shown}." if fit else
                                       f"Couldn't read {len(bad)} line{'s' if len(bad) != 1 else ''}: {shown}. "
                                       "Each needs: Item | Quantity | ME (TE optional).")
    if msg:
        flash(request, msg, "error" if bad else "ok")
    return _back(request, anchor="list")


@router.post("/price-skip/{type_id}")
async def price_skip(request: Request, type_id: int, db: Session = Depends(get_db, scope="function")):
    """"Input later" on the hull price prompt: stop asking for this build."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row = mfg.draft(db)
    data = mfg.project_data(row)
    data["price_skip"] = sorted(set(data.get("price_skip") or []) | {type_id})
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="list")


MAKE_MORE_MAX = 100_000        # the most units "How many" will make of one part


@router.post("/step/{type_id}")
async def edit_step(request: Request, type_id: int, db: Session = Depends(get_db, scope="function")):
    """An intermediate: build or buy it, its ME/TE, copy or original, runs per job."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row = mfg.draft(db)
    data = mfg.project_data(row)
    if form.get("cycle"):
        _cycle(db, data, type_id)
    if form.get("price"):
        _cycle(db, data, type_id, price_only=True)
    if str(form.get("source", "")) in supply.ITEM_SOURCES + ("auto",):
        _set_source(db, data, type_id, str(form.get("source")))
    if "buy" in form:
        buy = set(data["buy"])
        if form.get("buy") == "1" and type_id not in buy:
            _count_buys(db, [type_id])
        (buy.add if form.get("buy") == "1" else buy.discard)(type_id)
        data["buy"] = sorted(buy)
    if str(form.get("price_at", "")) in supply.ITEM_CYCLE + ("auto",):
        # The price a part would be bought at, without switching it to Buy (Build or buy's own list).
        srcs = dict(mfg.settings(db).get("item_sources") or {})
        if form.get("price_at") == "auto":
            srcs.pop(str(type_id), None)
        else:
            srcs[str(type_id)] = str(form.get("price_at"))
        mfg.save_settings(db, {"item_sources": srcs})
    if str(form.get("spare", "")) in mfg.SPARE_SELL:
        # How the units made on top of the need are sold: at Jita buy, on the market, or kept.
        data["spare_sell"] = {**(data.get("spare_sell") or {}), str(type_id): str(form.get("spare"))}
    if "make" in form:
        # "How many": make this part up to a number, more than the build needs; empty goes back.
        n = min(_int(form.get("make")) or 0, MAKE_MORE_MAX)
        made = dict(data.get("make_total") or {})
        if n > 0:
            made[str(type_id)] = n
        else:
            made.pop(str(type_id), None)
        data["make_total"] = made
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
    if "runs_per_job" in form and too_big(request, db, data):
        return _back(request, anchor="plan")
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="plan")


def _set_source(db: Session, data: dict, type_id: int, src: str) -> None:
    """Price one item a set way (JBV, market depth, depth + shipping) in one go, where the
    per-item button steps through them. A made item is switched to buy; the price choice is
    kept for the item (every build), build-or-buy is this build's."""
    s = mfg.settings(db)
    srcs = dict(s.get("item_sources") or {})
    if src == "auto":                   # back to its category's price, and Fountain when that is cheaper
        srcs.pop(str(type_id), None)
        mfg.save_settings(db, {"item_sources": srcs})
        return
    srcs[str(type_id)] = src
    if type_id in mfg.recipes(db):
        group = supply.groups_for(db, {type_id}).get(type_id, "")
        never = supply.rule_hit(s.get("never_build") or [], type_id, group,
                                mfg.names(db, {type_id}).get(type_id, ""))
        buy = set(data["buy"])
        if not never and type_id not in buy:
            _count_buys(db, [type_id])
            buy.add(type_id)
            data["buy"] = sorted(buy)
    mfg.save_settings(db, {"item_sources": srcs})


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

@router.post("/sale-channel")
async def sale_channel(request: Request, db: Session = Depends(get_db, scope="function")):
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


@router.post("/buy-qty")
async def buy_qty(request: Request, db: Session = Depends(get_db, scope="function")):
    """The Buy step: buy this many of an item instead of the worked-out amount (the build's
    need plus the extra, rounded). Empty or 0 goes back to the worked-out amount; clear=1
    does that for every item (typed amounts do not follow the extra %)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row = mfg.draft(db)
    data = mfg.project_data(row)
    typed = {str(k): int(v) for k, v in (data.get("buy_qty") or {}).items()}
    tid, qty = _int(form.get("type_id")), _int(form.get("qty"), 0) or 0
    if form.get("clear") == "1":                   # every typed amount: back to the worked-out ones
        typed = {}
    elif tid:
        if 0 < qty <= MAKE_MORE_MAX * 100_000:
            typed[str(tid)] = qty
        else:
            typed.pop(str(tid), None)
    data["buy_qty"] = typed
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="buy")


@router.post("/buy-bulk")
async def buy_bulk(request: Request, db: Session = Depends(get_db, scope="function")):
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
async def set_stock(request: Request, db: Session = Depends(get_db, scope="function")):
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
