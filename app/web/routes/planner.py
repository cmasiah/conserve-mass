"""Industry › Build and the tools beside it, on one engine (mfg.compute): what the build
on your list costs, with what your started builds still need held back from it.

    /industry/build/<step>         the Build page (app/web/routes/workspace.py), drawn from services/build_page
    /industry/planner/reactions    Reactions: which reactions to run in your slots
    /industry/planner/window       Window: long jobs for a hub that opens once a month
    /industry/planner/finder       Finder: what else is worth building
    /industry/planner/...          the Build page's forms (add, start, update, switch, sales, targets)

The old Planner tabs (Build at /industry/planner, Plan at /industry/planner/plan) are gone;
their addresses go to the Build page.
"""
import asyncio
import json
from contextvars import ContextVar

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.security import require_csrf, require_user
from app.services import mfg, planner
from app.services import planner_jobs as pj
from app.services import mfg_calc as calc
from app.web.routes.manufacturing._common import BUILD_KEYS, _int, _units, bind_owner, too_big
from app.web.templating import flash, render

from app.services import build_page, tool_pages
from app.services.build_page import (PRICE_MAX_AGE_H, draft_data as _draft, own_reaction_runs as _own_reaction_runs,  # noqa: F401 (tests reach some here)
                                     wave_rows as _waves)

BASE = "/industry/planner"
_CAME: ContextVar[str] = ContextVar("planner_came", default="")


async def _remember_referer(request: Request) -> None:
    """Where this request came from, for _back (async, so it runs in the route's own task)."""
    _CAME.set(request.headers.get("referer") or "")


router = APIRouter(prefix=BASE, dependencies=[Depends(require_user), Depends(bind_owner), Depends(_remember_referer)])


def _back(tab: str = "", request: Request | None = None) -> RedirectResponse:
    """Back to where a save was made: the step of the Build page it came from, one of the
    tool pages (Reactions, Window, Finder) when it names one, else the Build page."""
    referer = (request.headers.get("referer") if request is not None else None) or _CAME.get()
    from app.web.routes.workspace import step_of
    if step_of(referer):
        return RedirectResponse(step_of(referer), status_code=303)
    return RedirectResponse(f"{BASE}/{tab}" if tab in ("reactions", "window", "finder") else "/industry/build", status_code=303)


# ------------------------------------------------------------------ the Build page

@router.get("")
def old_build_tab():
    """The old Planner › Build tab: Industry › Build took its place."""
    return RedirectResponse("/industry/build", status_code=308)


@router.get("/plan")
def old_plan_tab():
    return RedirectResponse("/industry/build/plan", status_code=308)


def _build_page(loop, request: Request, db: Session, template: str = "industry_build.html", extra: dict | None = None,
                more=None, lean: bool = False, all_view: bool = False):
    """A step of the Build page, drawn from the one set of figures every page about the build
    shares (build_ctx)."""
    return render(request, template, **build_page.context(loop, db, extra, more, lean, all_view=all_view))


def build_ctx(loop, request: Request, db: Session, extra: dict | None = None, more=None, lean: bool = False,
              fetch: bool = True) -> dict:
    """The Build page's figures (services/build_page.context); Home reads them too."""
    return build_page.context(loop, db, extra, more, lean, fetch)


# ------------------------------------------------------------------ the Plan page


@router.get("/item")
def item(type_id: int, db: Session = Depends(get_db, scope="function")):
    """What the add box needs to know about an item: its defaults, and for a reaction what a
    run makes and how long it takes."""
    from fastapi.responses import JSONResponse
    rec = mfg.recipes(db).get(type_id)
    if rec is None:
        raise HTTPException(404)
    _row, data = _draft(db)
    d = mfg.defaults_for(db, type_id, data)
    db.commit()
    s = mfg.settings(db)
    hub = {h.name: h for h in mfg.hub_systems(db)}.get(s["reaction_hub"] if rec.activity == "reaction" else s["build_hub"])
    fac = mfg.facility(db, hub, rec.activity, rec.family)
    one = calc.planned_time(rec, 1, d["te"], fac)
    return JSONResponse({**d, "activity": rec.activity, "per_run": rec.units_per_run, "seconds": rec.time,
                         "run_seconds": one, "per_job": s["reaction_runs"]})


@router.post("/add")
async def add(request: Request, db: Session = Depends(get_db, scope="function")):
    """Add an item. Reactions are entered in runs (the way reactor cycles are counted); the
    units they make are worked out here."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    type_id = _int(form.get("type_id"))
    rec = mfg.recipes(db).get(type_id or 0)
    if rec is None:
        flash(request, "Pick an item from the list first.", "error")
        return _back(request=request)
    row, data = _draft(db)
    n = _units(form.get("units")) or 1
    units = n * rec.units_per_run if rec.activity == "reaction" else n
    mfg.new_row(db, data, type_id, units, _int(form.get("me")), _int(form.get("te")), None,
                form.get("bpo") == "1")
    if too_big(request, db, data):
        return _back(request=request)
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request=request)


@router.post("/row/{i}")
async def edit_row(request: Request, i: int, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row, data = _draft(db)
    if not 0 <= i < len(data["rows"]):
        raise HTTPException(404)
    r = data["rows"][i]
    rec = mfg.recipes(db).get(r["type_id"])
    if form.get("delete"):
        data["rows"].pop(i)
    else:
        if "units" in form and _units(form.get("units")):
            n = _units(form.get("units"))
            r["units"] = n * rec.units_per_run if rec is not None and rec.activity == "reaction" else n
        if "me" in form:
            r["me"] = max(0, min(_int(form.get("me"), r["me"]), 10))
        if "te" in form:
            r["te"] = mfg.even_te(_int(form.get("te"), r["te"]))
        if "bpo" in form and r.get("kind") != "reaction":
            r["bpo"] = form.get("bpo") == "1"
        if r.get("kind") == "capital":
            data["capital_me"], data["capital_te"] = r["me"], r["te"]
        r["runs_per_job"] = mfg.row_runs(r) if not r.get("bpo") else None
    if too_big(request, db, data):
        return _back(request=request)
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request=request)


@router.post("/start")
async def start_build(request: Request, db: Session = Depends(get_db, scope="function")):
    """Mark the build on screen as started: what it still needs is held back from later plans."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row, data = _draft(db)
    if not data["rows"]:
        return _back()
    planner.observe(db)
    mine = planner.own(db, data)
    if mine is not None:                              # one click too many: it is committed already
        flash(request, f"This list is already committed as “{mine['name']}”.")
        return _back()
    data.update(planner.holds(db))                    # a new build holds nothing yet: every committed build counts
    res = mfg.compute(db, data, compare_split=False)
    for k in planner.HOLD_KEYS:
        data.pop(k, None)
    b = planner.start(db, str(form.get("name", "")), res, data)
    data["build_id"] = b["id"]                        # the list stays on screen, as this build
    if form.get("clear") == "1":                      # straight on to the next order: the build keeps its list
        data = {k: v for k, v in data.items() if k not in BUILD_KEYS}
        data.update(rows=[], buy=[], overrides={})
    mfg.save_project_data(row, data)
    db.commit()
    flash(request, f"“{b['name']}” is committed: its jobs, purchases and sales are tracked from now.")
    return _back()


def _step_for(request: Request, key: str) -> str:
    """The step a build (or the plan) was last looked at on in this browser, else Plan."""
    from app.web.routes.workspace import BASE as WORK, KEYS
    step = (request.session.get("build_steps") or {}).get(key)
    return f"{WORK}/{step if step in KEYS else 'plan'}"


def _current(db: Session):
    """The list on screen, the committed build it shows (if any), and that list costed."""
    row, data = _draft(db)
    mine = planner.own(db, data)
    res = None
    if data["rows"]:
        costed = dict(data, **planner.holds(db, data))
        res = mfg.compute(db, costed, compare_split=False)
    return row, data, mine, res


@router.post("/update")
async def update_build(request: Request, db: Session = Depends(get_db, scope="function")):
    """The committed build on screen takes the list as it is now (items added, removed, or a
    choice changed): until then those changes are not tracked."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    planner.observe(db)
    row, data, mine, res = _current(db)
    if mine is None or res is None:
        return _back()
    b = planner.update(db, mine["id"], res, data)
    db.commit()
    if b is not None:
        flash(request, f"“{b['name']}” now tracks the whole list.")
    return _back()


@router.post("/revert")
async def revert_build(request: Request, db: Session = Depends(get_db, scope="function")):
    """Drop the changes waiting for Update: the list goes back to what the build was committed with."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row, data = _draft(db)
    mine = planner.own(db, data)
    if mine is None or not mine.get("list"):
        return _back()
    mfg.save_project_data(row, {**mine["list"], "build_id": mine["id"]})
    planner.stash(db, mfg.project_data(row))          # its working copy goes too
    db.commit()
    return _back()


@router.post("/switch")
async def switch_build(request: Request, db: Session = Depends(get_db, scope="function")):
    """Put another build on the steps: a committed build (to=its id), or the plan (to=plan:
    the one set aside, else an empty list). What was on screen is kept: a committed build
    keeps its own list, with any changes waiting for Update; a plan is set aside."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    to = str(form.get("to", ""))
    row, data = _draft(db)
    mine = planner.own(db, data)
    target = next((b for b in planner.started(db) if b["id"] == to), None)
    aside = planner.parked(db)
    if (target is None and to != "plan") or (target is not None and mine is not None and target["id"] == mine["id"]) \
            or (to == "plan" and mine is None and (data["rows"] or aside is None)):
        return _back()
    if not planner.stash(db, data) and data["rows"]:  # a plan: set it aside (an empty list sets nothing aside)
        if aside is not None:                         # one is set aside already: it is kept as a project, not lost
            from app.models import MfgProject
            from app.services import owner
            now = utcnow()
            db.add(MfgProject(name=f"Plan (kept {now:%d %b %H:%M})"[:120], owner_id=owner.current(),
                              data=json.dumps(aside), created_at=now, updated_at=now))
        planner.park(db, data)
    if target is not None:
        new = {**planner.list_of(target), "build_id": target["id"]}
    else:
        new = planner.parked(db)
        planner.park(db, None)
        if new is None:                               # a fresh plan: your choices carry over, the list does not
            new = {k: v for k, v in data.items() if k not in BUILD_KEYS and not str(k).startswith("_")}
            new.update(rows=[], buy=[], overrides={})
    mfg.save_project_data(row, new)
    db.commit()
    return RedirectResponse(_step_for(request, target["id"] if target else "plan"), status_code=303)


@router.post("/began")
async def set_began(request: Request, db: Session = Depends(get_db, scope="function")):
    """The day purchases start to count for the committed build on screen (the day you took
    the job): the commit by default; this moves it."""
    from datetime import datetime, timezone
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    try:
        day = datetime.strptime(str(form.get("date", "")).strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        flash(request, "Type the day as 2026-12-20.")
        return _back()
    row, data, mine, res = _current(db)
    if mine is None:
        return _back()
    planner.set_began(db, mine["id"], min(day, utcnow()), res)
    db.commit()
    return _back()


@router.post("/started/{bid}/finish")
async def finish_build(request: Request, bid: str, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    return _end_build(request, db, bid, keep=True)


@router.post("/started/{bid}/drop")
async def drop_build(request: Request, bid: str, db: Session = Depends(get_db, scope="function")):
    """Back out of a committed build: it is taken off the builds and nothing is kept of it.
    Its list is not lost: on screen it becomes a plan again (or a saved project, when another
    plan is already set aside)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    return _end_build(request, db, bid, keep=False)


def _end_build(request: Request, db: Session, bid: str, keep: bool):
    name = build_page.end_build(db, bid, keep)
    if name is None:
        raise HTTPException(404)
    db.commit()
    flash(request, f"{name} finished: it is under Past builds on the Sell step." if keep else f"{name} dropped.")
    return _back()


# ------------------------------------------------------------------ sales off the market

@router.post("/sales/add")
async def add_sale(request: Request, db: Session = Depends(get_db, scope="function")):
    """A sale the app never saw: an item one of your builds makes, the units and what was paid."""
    from app.services import build_sales
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    type_id, units, price = _int(form.get("type_id")), _int(form.get("units")) or 1, _f(form.get("price"))
    mine = {int(t) for b in planner.started(db) + planner.past(db) for t in ((b.get("plan") or {}).get("sell_units") or {})}
    if type_id not in mine or price <= 0:
        flash(request, "Pick an item one of your builds makes and type what it sold for.", "error")
        return _back()
    build = str(form.get("build", "") or "")
    build_sales.add(db, type_id, units, price, build_id=build if build not in ("", "auto") else None)
    db.commit()
    return _back()


@router.post("/sales/{sid}")
async def change_sale(request: Request, sid: int, db: Session = Depends(get_db, scope="function")):
    """Move a sale to another build (or back to automatic, or off every build), or retype its
    price. An empty price puts the contract's own figure back."""
    from app.services import build_sales
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    build = form.get("build")
    if build is not None:
        build = str(build)
        mine = {b["id"] for b in planner.started(db) + planner.past(db)}
        if build not in ("auto", build_sales.NOT_A_SALE) and build not in mine:
            raise HTTPException(404)
    typed = form.get("price")
    blank = typed is not None and not str(typed).strip()
    if not build_sales.change(db, sid, build=build, price=None if typed is None or blank else _f(typed),
                              reset_price=blank):
        raise HTTPException(404)
    db.commit()
    return _back()


@router.post("/sales/{sid}/remove")
async def remove_sale(request: Request, sid: int, db: Session = Depends(get_db, scope="function")):
    from app.services import build_sales
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    if not build_sales.remove(db, sid):
        raise HTTPException(404)
    db.commit()
    return _back()


# ------------------------------------------------------------------ Reactions

def _f(v, default=0.0) -> float:
    from app.utils import parse_amount
    try:
        x = parse_amount(str(v)) if str(v).strip() else None
    except Exception:  # noqa: BLE001
        x = None
    return float(x) if x is not None else default


@router.post("/targets/build")
async def build_targets(request: Request, db: Session = Depends(get_db, scope="function")):
    """Stock to keep: put what is short of it on the build list, one line per item you can
    make (reactions in whole runs). What you cannot make stays for the buy list."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    row, data = _draft(db)
    rec = mfg.recipes(db)
    listed = {r["type_id"] for r in data["rows"]}
    added = 0
    for t in planner.targets_view(db, pj.settings(db)["targets"]):
        if not t["short"] or t["type_id"] not in rec or t["type_id"] in listed:
            continue
        units = t["runs"] * t["per_run"] if t["reaction"] else t["short"]
        mfg.new_row(db, data, t["type_id"], units)
        added += 1
    if added and not too_big(request, db, data):
        mfg.save_project_data(row, data)
        db.commit()
        flash(request, f"Added {added} item{'s' if added != 1 else ''} you are short of to the build list.")
    elif not added:
        flash(request, "Nothing you can make is short of what you keep.")
    return _back(request=request)


@router.post("/targets")
async def set_targets(request: Request, db: Session = Depends(get_db, scope="function")):
    """Items to keep on hand. A pasted list ("Item name 20" per line) is added to what is there;
    one item with keep 0 is dropped."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    targets = dict(pj.settings(db)["targets"])
    if form.get("type_id"):
        tid, keep = _int(form.get("type_id")), int(_f(form.get("keep")))
        if not tid:
            raise HTTPException(400)
        if keep > 0:
            targets[str(tid)] = keep
        else:
            targets.pop(str(tid), None)
    else:
        got, bad = planner.parse_targets(db, str(form.get("text", "")))
        targets.update({str(t): n for t, n in got.items()})
        if bad:
            flash(request, "Not a buildable item with a number: " + "; ".join(bad[:5]), "error")
    pj.save_settings(db, {"targets": {t: n for t, n in targets.items() if n > 0}})
    db.commit()
    return _back()


@router.get("/reactions")
async def reactions_page(request: Request, db: Session = Depends(get_db, scope="function")):
    loop = asyncio.get_running_loop()
    return render(request, "planner_reactions.html", **await run_in_threadpool(tool_pages.reactions, loop, db))


@router.post("/settings")
async def save_planner_settings(request: Request, db: Session = Depends(get_db, scope="function")):
    """Only the fields a form sends are changed."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    vals: dict = {}
    for k in ("rx_slots", "rx_runs", "rx_slots_other", "rx_runs_other", "rx_max_inputs", "win_slots", "win_me", "win_te",
              "find_me", "find_te"):
        if k in form and _int(form.get(k)) is not None:
            vals[k] = max(0, min(_int(form.get(k)), 100_000))
    for k in ("rx_budget", "win_budget"):
        if k in form:
            vals[k] = max(0.0, _f(form.get(k)))
    for k, lo, hi in (("vol_share", 0.1, 100.0), ("win_days", 1.0, 60.0)):
        if k in form and _f(form.get(k), -1) > 0:
            vals[k] = max(lo, min(_f(form.get(k)), hi))
    if form.get("rx_mode") in ("auto", "buy", "chain"):
        vals["rx_mode"] = form.get("rx_mode")
    if "win_groups" in form:
        vals["win_groups"] = [g for g in form.getlist("win_groups") if g][:40]
    if "find_group" in form:
        vals["find_group"] = "|".join(pj.find_choice(str(form.get("find_group")))[:60])[:4000]
    if "win_hub" in form:
        vals["win_hub"] = str(form.get("win_hub"))[:40]
    if "rx_hub" in form:
        vals["rx_hub"] = str(form.get("rx_hub"))[:40]
    for k in ("rx_runs", "rx_runs_other"):
        if k in vals:
            vals[k] = max(1, vals[k])
    pj.save_settings(db, vals)
    db.commit()
    return _back(str(form.get("back", "")) if form.get("back") in ("reactions", "window", "finder") else "")


@router.post("/cap")
async def set_cap(request: Request, db: Session = Depends(get_db, scope="function")):
    """How many of an item corp takes per cycle at JBV (blank: no cap set)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    tid = _int(form.get("type_id"))
    if not tid:
        raise HTTPException(400)
    caps = dict(pj.settings(db)["caps"])
    raw = str(form.get("units", "")).strip()
    if raw == "":
        caps.pop(str(tid), None)
    else:
        caps[str(tid)] = max(0, int(_f(raw)))
    pj.save_settings(db, {"caps": caps})
    db.commit()
    return _back(str(form.get("back", "")) if form.get("back") in ("reactions", "window", "finder") else "")


# ------------------------------------------------------------------ Window and Finder

@router.get("/window")
async def window_page(request: Request, db: Session = Depends(get_db, scope="function")):
    loop = asyncio.get_running_loop()
    return render(request, "planner_window.html", **await run_in_threadpool(tool_pages.window, loop, db))


@router.get("/finder/search")
def finder_search(q: str = "", db: Session = Depends(get_db, scope="function")):
    """Groups and items matching what is typed in the Finder's search box."""
    return pj.find_search(db, q[:60])


@router.get("/finder")
async def finder_page(request: Request, db: Session = Depends(get_db, scope="function")):
    loop = asyncio.get_running_loop()
    return render(request, "planner_finder.html", **await run_in_threadpool(tool_pages.finder, loop, db))

