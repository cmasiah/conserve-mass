"""Hauling › Jump Planner: a plain route finder for any jump-capable ship, plus the posts
behind Setup's pilots, bonus values and star map downloads."""
import asyncio

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.esi import client as esi
from app.models import Asset, Character, JumpPilot
from app.security import require_csrf, require_user
from app.services import jf_fleet, jump_finder
from app.services import jump as svc
from app.web.routes.hauling_v2 import _hms
from app.web.templating import flash, render

router = APIRouter(prefix="/jump", dependencies=[Depends(require_user)])
_tasks: set = set()   # keep background imports alive
_bg: set = set()


def _back(anchor: str = "fleet") -> RedirectResponse:
    """Everything that was set up on the old Pilots & ships tab lives in Setup now."""
    return RedirectResponse(f"/hauling-v2/setup#{anchor}", status_code=303)


def _later(coro) -> None:
    """Run an ESI refresh after the page is sent (keeps a reference so it isn't dropped)."""
    t = asyncio.get_running_loop().create_task(coro)
    _bg.add(t)
    t.add_done_callback(_bg.discard)


def _level(v: str) -> int:
    """The skill level asked for, 0-5 (5 unless another level was picked)."""
    v = str(v).strip()
    return int(v) if v in ("0", "1", "2", "3", "4") else 5


@router.get("")
async def planner(request: Request, ship: int = 0, frm: str = "", to: str = "",
                  jdc: str = "", jfc: str = "", jf: str = "", db: Session = Depends(get_db)):
    from urllib.parse import urlencode

    from app.services.hauling_v2 import board, pricing
    status = svc.map_status(db)
    ships = jump_finder.flyable_by_any(db)
    flat = [s for group in ships.values() for s in group]
    if not any(s["type_id"] == ship for s in flat):
        ship = flat[0]["type_id"] if flat else 0
    avoid = {int(a) for a in request.query_params.getlist("avoid") if a.isdigit()}
    query = urlencode([("ship", ship), ("frm", frm), ("to", to), ("jdc", _level(jdc)), ("jfc", _level(jfc)), ("jf", _level(jf))]
                      + [("avoid", a) for a in sorted(avoid)])
    ctx = {"status": status, "ships": ships, "ship": ship, "frm": frm, "to": to,
           "catalog": bool(jump_finder.catalog(db)), "jdc": str(_level(jdc)), "jfc": str(_level(jfc)), "jf": str(_level(jf)),
           "is_jf": bool(ship) and jump_finder.class_of(db, ship) == "Jump Freighter",
           "found": None, "map": None, "gates_status": svc.gates_status(db), "avoid": [],
           "schematic_status": svc.schematic_status(db), "now": utcnow(), "hms": _hms, "ship_name": "",
           "ship_pilots": jump_finder.ship_pilots(db, [x["type_id"] for x in flat]),
           "query": query, "back": "/jump?" + query}
    if frm and to and ship and status["systems"]:
        found = await jump_finder.find(db, None, ship, frm, to, jdc=_level(jdc), jfc=_level(jfc), jf=_level(jf),
                                       avoid=avoid)
        ctx["found"] = found
        if found.error:
            flash(request, found.error, "error")
        elif found.route:
            r = found.route
            ctx["frm"], ctx["to"] = r.origin.name, r.dest.name
            prof = jump_finder.profile_for(db, None, ship, jdc=_level(jdc), jfc=_level(jfc), jf=_level(jf))
            ctx["ship_name"] = prof.ship_name
            # The same map as the Command Center: its systems, layers and the jumps in order.
            legs = [{"kind": "jump", "n": i + 1, "from_id": lg.frm.system_id, "to_id": lg.to.system_id,
                     "ly": round(lg.ly, 2), "loaded": True, "pilots": []} for i, lg in enumerate(r.legs)]
            m = board.map_payload(db, legs, [], True, pricing.load_settings(db))
            if m:
                m["range"] = round(prof.range_ly, 2)
            ctx["map"] = m
            from app.models import MapSystem
            ctx["avoid"] = [(a, (db.get(MapSystem, a).name if db.get(MapSystem, a) else str(a))) for a in sorted(avoid)]
    return render(request, "jump.html", **ctx)


@router.get("/systems")
def systems(q: str = "", db: Session = Depends(get_db)):
    """Autocomplete: systems matching what's typed, best match first (fuzzy)."""
    return JSONResponse(svc.search_systems(db, q))


@router.post("/map/gates")
async def import_gates(request: Request, csrf: str = Form("")):
    """Download the stargate connections (for the route map), in the background."""
    require_csrf(request, csrf)
    t = asyncio.get_running_loop().create_task(svc.import_gates())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    flash(request, "Downloading stargates for the map; refresh in a minute.")
    return _back("starmap")


@router.post("/map/schematic")
async def import_schematic(request: Request, csrf: str = Form("")):
    """Download the in-game 2D map layout (CCP's static data), in the background."""
    require_csrf(request, csrf)
    t = asyncio.get_running_loop().create_task(svc.import_schematic())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    flash(request, "Downloading the in-game 2D map layout; refresh in a minute, then use the 2D button on the map.")
    return _back("starmap")


@router.post("/kickouts/import")
async def import_kickouts(request: Request, csrf: str = Form("")):
    """Read every NPC station's type from CCP's static data, in the background."""
    require_csrf(request, csrf)
    from app.services import kickout
    t = asyncio.get_running_loop().create_task(kickout.import_stations())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    flash(request, "Reading NPC stations from the static data; refresh in a minute.")
    return _back("lists")


@router.post("/map/import")
async def map_import(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    if svc.map_status(db).get("state") == "running":
        flash(request, "The star map is already downloading.")
    else:
        t = asyncio.get_running_loop().create_task(svc.import_map())
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
        flash(request, "Downloading the star map (one time, a few minutes). Refresh to see progress.")
    return _back("starmap")


@router.post("/pilots/add")
async def add_pilot(request: Request, csrf: str = Form(""), character_id: int = Form(0),
                    db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    char = db.get(Character, character_id)
    if char and db.get(JumpPilot, character_id) is None:
        db.add(JumpPilot(character_id=character_id))
        db.commit()
        await refresh_ships(db)
        flash(request, f"{char.name} added as a JF pilot.")
    return _back("fleet")


async def refresh_ships(db: Session) -> None:
    """Look up the four JF hulls by name, load the list of jump-capable ships, and base stats
    for every ship in use."""
    types = svc._get_json(db, "jump:jf_types", {})
    if len(types) < 4:
        try:
            res = await esi.post("/universe/ids", list(svc.RACE))
            types = {t["name"]: t["id"] for t in res.get("inventory_types", [])}
            svc._set_json(db, "jump:jf_types", types)
            db.commit()
        except esi.EsiError:
            pass
    wanted = set(types.values())
    for p in svc.profiles(db):
        if p.ship_type_id:
            wanted.add(p.ship_type_id)
    for t in wanted:
        await svc.ship_base(db, t)
    await svc.refresh_modules(db)
    await jump_finder.refresh_catalog(db)


@router.post("/pilots/refresh")
async def refresh(request: Request, csrf: str = Form(""), db: Session = Depends(get_db)):
    require_csrf(request, csrf)
    await refresh_ships(db)
    db.commit()
    await jf_fleet.refresh_live([jp.character_id for jp in db.scalars(select(JumpPilot))], force=True)
    flash(request, "Ship data and pilot locations refreshed.")
    return _back("fleet")


def _num(v: str) -> float | None:
    v = (v or "").replace(",", "").strip().lower()
    mult = 1
    if v[-1:] in ("k", "m", "b"):
        mult = {"k": 1e3, "m": 1e6, "b": 1e9}[v[-1]]
        v = v[:-1]
    try:
        return float(v) * mult if v else None
    except ValueError:
        return None


@router.post("/pilots/{character_id}")
async def save_pilot(request: Request, character_id: int, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    jp = db.get(JumpPilot, character_id)
    if jp is None:
        return _back("fleet")
    if form.get("remove"):
        db.delete(jp)
        db.commit()
        flash(request, "Removed from JF pilots.")
        return _back("fleet")
    # "" = automatic (the JF they're in, else the first owned), "i:<item>" = one owned
    # hull (its fit is read from assets), "t:<type>" = a hull type they don't own yet
    pick = str(form.get("ship", ""))
    kind, _, val = pick.partition(":")
    jp.ship_item_id = int(val) if kind == "i" and val.isdigit() else None
    jp.ship_type_id = int(val) if kind == "t" and val.isdigit() else None
    if jp.ship_item_id:
        hull = db.get(Asset, jp.ship_item_id)
        jp.ship_type_id = hull.type_id if hull else None
    if form.get("fit_mode", "auto") == "auto":
        jp.economizers = jp.expanders = jp.t2_expanders = None
    else:
        counts = [max(0, min(3, int(str(form.get(k, "0") or 0)))) for k in ("econ", "ore", "t2")]
        if sum(counts) > svc.LOW_SLOTS:
            flash(request, "A jump freighter has 3 low slots.", "error")
            return _back("fleet")
        jp.economizers, jp.expanders, jp.t2_expanders = counts
    jp.range_override = _num(str(form.get("range_override", "")))
    jp.fuel_override = _num(str(form.get("fuel_override", "")))
    jp.cargo_override = _num(str(form.get("cargo_override", "")))
    jp.max_collateral = _num(str(form.get("max_collateral", "")))
    jp.enabled = bool(form.get("enabled"))
    jp.updated_at = utcnow()
    db.commit()
    if jp.ship_type_id:
        await svc.ship_base(db, jp.ship_type_id)
    flash(request, "Pilot saved.")
    return _back("fleet")


@router.post("/bonuses")
async def save_bonuses(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    values = {}
    for k in svc.BONUS_DEFAULTS:
        v = _num(str(form.get(k, "")))
        if v is not None:
            values[k] = v if svc.BONUS_UNITS[k] != "%" else v / 100   # shown as percent
    svc.save_bonuses(db, values)
    db.commit()
    flash(request, "Bonus values saved.")
    return _back("fleet")
