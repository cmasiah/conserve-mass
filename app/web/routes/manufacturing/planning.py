"""Industry › Manufacturing: planning choices: hauling, tasks, slots, assignments, hubs, the window, build-in, notes."""
from app.db import get_db
from app.db import session_scope
from app.db import utcnow
from app.security import require_csrf
from app.services import mfg
from app.services import mfg_supply as supply
from app.services import owner
from app.utils import parse_amount
from app.web.templating import flash
from fastapi import Depends
from fastapi import Form
from fastapi import HTTPException
from fastapi import Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from fastapi import APIRouter
from app.web.routes.manufacturing._common import BASE, BUILD_KEYS, _back, _int, _mine

router = APIRouter()


@router.post("/haul")
def set_haul(request: Request, csrf: str = Form(""), haul: str = Form("0"),
             db: Session = Depends(get_db, scope="function")):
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
               db: Session = Depends(get_db, scope="function")):
    """Hide (or show again) the haul plan for this build."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    data["haul_hidden"] = hidden == "1"
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="haul")


@router.post("/haul/buy")
async def haul_buy(request: Request, db: Session = Depends(get_db, scope="function")):
    """Buy instead of hauling: leave these items where they are (one place) and buy that much
    more, or (on=0) count them again. Kept with the build, per item and place."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    site = _int(form.get("site_id"))
    types = {v for v in (_int(x) for x in form.getlist("type_id")) if v}
    if not site or not types:
        return _back(request, anchor="haul")
    row = mfg.draft(db)
    data = mfg.project_data(row)
    chosen = {str(t): [int(x) for x in v] for t, v in (data.get("no_haul") or {}).items()}
    for t in types:
        at = set(chosen.get(str(t), []))
        (at.add if str(form.get("on", "1")) == "1" else at.discard)(site)
        if at:
            chosen[str(t)] = sorted(at)
        else:
            chosen.pop(str(t), None)
    data["no_haul"] = chosen
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request, anchor="haul")


@router.post("/tasks-clear")
def clear_all_tasks(request: Request, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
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
              db: Session = Depends(get_db, scope="function")):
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
              on: str = Form(""), db: Session = Depends(get_db, scope="function")):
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
               db: Session = Depends(get_db, scope="function")):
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
                    db: Session = Depends(get_db, scope="function")):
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
                     db: Session = Depends(get_db, scope="function")):
    """Mark a hub as a monthly window: compared for planning, never built in."""
    require_csrf(request, csrf)
    cur = set(mfg.settings(db).get("planning_hubs") or [])
    (cur.add if on == "1" else cur.discard)(name)
    mfg.save_settings(db, {"planning_hubs": sorted(cur)})
    db.commit()
    return _back(request, "settings", "hubs")


@router.post("/hubs/supers")
def set_super_hub(request: Request, csrf: str = Form(""), name: str = Form(""), on: str = Form(""),
                  db: Session = Depends(get_db, scope="function")):
    """Mark a hub as where supercarriers and titans are built (the final hull only)."""
    require_csrf(request, csrf)
    # The alliance has one place for them: switching one on switches any other off.
    mfg.save_settings(db, {"super_hubs": [name] if on == "1" and name else []})
    db.commit()
    return _back(request, "settings", "hubs")


@router.post("/window")
async def set_window(request: Request, db: Session = Depends(get_db, scope="function")):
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
            res = mfg.compute(db, {**data, "window": {}}, compare_split=False)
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
def reset_build_in(request: Request, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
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
                 db: Session = Depends(get_db, scope="function")):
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
                   db: Session = Depends(get_db, scope="function")):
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
                db: Session = Depends(get_db, scope="function")):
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
             db: Session = Depends(get_db, scope="function")):
    """Set a product's sell price or a blueprint copy's cost per run by hand (kept with
    history). An empty value goes back to the market price / no copy cost."""
    require_csrf(request, csrf)
    if kind not in ("sell", "bpc") or not type_id:
        raise HTTPException(400)
    v = parse_amount(value) if str(value).strip() else 0.0
    if v is None:
        flash(request, "That isn't a price (try 1.25b, 350m or 2,500,000).", "error")
        return _back(request)
    supply.add_note(db, kind, type_id, max(0.0, v), note.strip() or ("back to market price" if not v and kind == "sell" else ""))
    db.commit()
    if back == "prices":
        return _back(request, "prices", "price-hand")
    return _back(request, anchor="sell" if kind == "sell" else "blueprints")


@router.post("/note/undo")
def undo_note(request: Request, csrf: str = Form(""), kind: str = Form(""), type_id: int = Form(0),
              db: Session = Depends(get_db, scope="function")):
    """Take back the newest hand-set price, so the one before it (or the market) counts again."""
    require_csrf(request, csrf)
    hist = supply.history(db, kind, type_id, 1)
    if hist:
        db.delete(hist[0])
        db.commit()
    return _back(request, "prices", "price-hand")


@router.post("/note/purge")
def purge_note(request: Request, csrf: str = Form(""), kind: str = Form(""), type_id: int = Form(0),
               db: Session = Depends(get_db, scope="function")):
    """Delete every hand-set price (and its history) for one item."""
    require_csrf(request, csrf)
    from sqlalchemy import delete
    from app.models import MfgPriceNote
    if kind in ("sell", "bpc") and type_id:
        db.execute(delete(MfgPriceNote).where(MfgPriceNote.kind == kind, MfgPriceNote.type_id == type_id))
        db.commit()
    return _back(request, "prices", "price-hand")


@router.post("/prices/refresh")
async def refresh_prices(request: Request, db: Session = Depends(get_db, scope="function")):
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

@router.post("/clear")
def clear(request: Request, csrf: str = Form(""), db: Session = Depends(get_db, scope="function")):
    """New build: empty the build list and what belongs to it; keep your choices."""
    require_csrf(request, csrf)
    from app.services import mfg_tasks
    row = mfg.draft(db)
    from app.web.routes.manufacturing._common import keep_unsaved
    kept = keep_unsaved(db, row)               # a list with changes no project holds is saved first
    data = mfg.project_data(row)
    cur = _mine(db, data.get("project_id"))
    mfg_tasks.clear_all(db, cur.id if cur else None, "build cleared")
    for k in BUILD_KEYS:
        data.pop(k, None)
    data.update(rows=[], buy=[], overrides={})
    mfg.save_project_data(row, data)
    db.commit()
    if kept:
        from app.web.templating import flash
        flash(request, f"New build. The list you had is kept as “{kept}”.")
    from app.web.routes.workspace import step_of
    if step_of(request.headers.get("referer") or ""):      # from the Build page: stay on it
        return RedirectResponse("/industry/build/plan", status_code=303)
    return RedirectResponse(BASE + "?fresh=1", status_code=303)


@router.post("/hubs")
def set_hubs(request: Request, csrf: str = Form(""), build_hub: str = Form(""),
             reaction_hub: str = Form(""), all_here: str = Form(""), products_in: str = Form(""),
             db: Session = Depends(get_db, scope="function")):
    """Where this build's jobs run. all_here: every item is built in the build system again
    (the moves to other hubs are undone), for "build it all in this hub". products_in (a
    system id): every product on the build list is built there, every part in the build
    system."""
    require_csrf(request, csrf)
    row = mfg.draft(db)
    data = mfg.project_data(row)
    if build_hub and build_hub in {h.name for h in mfg.hub_systems(db)}:
        data["build_hub"] = build_hub
        if all_here:
            data["build_in"] = {}
    there = _int(products_in)
    if there and there in {h.system_id for h in mfg.hub_systems(db)}:
        data["build_in"] = {str(r["type_id"]): there for r in data["rows"]}
    if reaction_hub:
        data["reaction_hub"] = reaction_hub
    mfg.save_project_data(row, data)
    db.commit()
    return _back(request)
