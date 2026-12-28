"""What the "game" scopes add: the mining ledger page, marking one of the game's notifications
as seen, and the two buttons that reach into the running client."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.esi import client as esi
from app.security import require_csrf, require_user
from app.services import game_feeds
from app.web.templating import render

router = APIRouter(dependencies=[Depends(require_user)])
RANGES = (("7d", 7), ("30d", 30), ("90d", 90), ("all", 0))


@router.get("/wallet/mining")
def mining_page(request: Request, range: str = "30d", who: int = 0, db: Session = Depends(get_db, scope="function")):
    range = range if range in dict(RANGES) else "30d"
    view = game_feeds.mining_view(db, dict(RANGES)[range], who)
    return render(request, "wallet_mining.html", v=view, range=range, ranges=[r for r, _ in RANGES], who=who,
                  now=utcnow())


@router.post("/game/notifications/{nid}/seen")
async def notification_seen(request: Request, nid: int, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    if not game_feeds.mark_seen(db, nid):
        raise HTTPException(404)
    db.commit()
    return RedirectResponse("/#needs", status_code=303)


def _me(request: Request) -> int | None:
    return (request.session.get("user") or {}).get("character_id")


async def _send(request: Request, db: Session, scope: str, names: list[str], call, to: int | None = None) -> JSONResponse:
    if to:                                               # one character, picked by name: that client and no other
        key = "waypoint" if scope == game_feeds.SCOPE_WAYPOINT else "window"
        pilot = next((p for p in game_feeds.pilots(db) if p["id"] == to and p[key]), None)
    else:
        pilot = await game_feeds.active_pilot(db, scope, names=names, prefer=_me(request))
    db.commit()                                          # a token renewed while asking who is online
    if pilot is None:
        return JSONResponse({"ok": False, "error": "No character has granted this"}, status_code=409)
    try:
        await call(pilot["id"])
        db.commit()
    except (esi.EsiError, esi.NoValidToken) as e:
        db.commit()
        return JSONResponse({"ok": False, "error": "The game did not take it", "detail": str(e)[:120]}, status_code=502)
    return JSONResponse({"ok": True, "to": pilot["name"]})


@router.post("/game/waypoint")
async def waypoint(request: Request, db: Session = Depends(get_db, scope="function")):
    """Set the autopilot's destination in the client that is running: a haul's own pilot first
    when several are, else the one logged in last (game_feeds.active_pilot)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    dest = str(form.get("destination_id", "") or "")
    target = int(dest) if dest.isdigit() else game_feeds.system_id(db, str(form.get("system", "")))
    if not target:
        raise HTTPException(400, "Unknown destination")
    names = [n for n in str(form.get("pilots", "")).split("|") if n.strip()]
    to = str(form.get("to", "") or "")
    return await _send(request, db, game_feeds.SCOPE_WAYPOINT, names,
                       lambda cid: game_feeds.set_destination(db, cid, target), to=int(to) if to.isdigit() else None)


@router.get("/game/pilots")
def pilots(db: Session = Depends(get_db, scope="function")):
    """The characters whose autopilot can be set from here, for the map menu's list."""
    return JSONResponse({"pilots": [{"id": p["id"], "name": p["name"]} for p in game_feeds.pilots(db) if p["waypoint"]]})


@router.post("/game/market")
async def market(request: Request, db: Session = Depends(get_db, scope="function")):
    """Open an item's market window in the client that is running (game_feeds.active_pilot)."""
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    type_id = str(form.get("type_id", "") or "")
    if not type_id.isdigit():
        raise HTTPException(400, "Unknown item")
    return await _send(request, db, game_feeds.SCOPE_WINDOW, [],
                       lambda cid: game_feeds.open_market(db, cid, int(type_id)))
