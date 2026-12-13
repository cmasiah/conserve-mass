"""The public link page: the only part of the app meant to be reachable from the internet.
A customer who ran /link in Discord signs in with EVE here (no scopes) so the bot knows
which character they are. Nothing else about the app is shown or reachable from it."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app.services.hauling_v2 import linking
from app.web.templating import templates

router = APIRouter(prefix="/link")


def _page(request: Request, **ctx):
    ctx.setdefault("state", "start")
    return templates.TemplateResponse(request, "hv2_link.html", ctx, status_code=ctx.pop("status", 200))


@router.get("")
@router.get("/start")
def start(request: Request, t: str = ""):
    """An older link, or one opened by hand: straight on to EVE's sign-in."""
    if not linking.ready():
        return _page(request, state="off", status=503)
    if linking.read_token(t) is None:
        return _page(request, state="expired", status=400)
    return RedirectResponse(linking.authorize_url(t), status_code=303)


@router.get("/eve-login.png")
def banner():
    """The LOG IN with EVE Online banner the Discord bot shows (the bot can only show images
    it can reach, and only /link is reachable from outside)."""
    from pathlib import Path
    from fastapi.responses import FileResponse
    return FileResponse(Path(__file__).resolve().parents[1] / "static" / "eve-login.png", media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/card.png")
async def login_picture(u: str = "", a: str = "", s: str = ""):
    """The picture on the bot's login message (the person's Discord avatar linked to the corp).
    Public like the rest of /link, since Discord has to fetch it."""
    from fastapi import HTTPException
    from fastapi.responses import Response
    from app.services.hauling_v2 import login_card
    if not login_card.valid(u, a) or not login_card.signed(u, a, s):     # only addresses the bot made
        raise HTTPException(404)
    return Response(await login_card.card(u, a), media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


@router.get("/callback")
async def callback(request: Request, code: str = "", state: str = ""):
    who = linking.read_token(state)
    if not linking.ready() or who is None or not code:
        return _page(request, state="expired", status=400)
    try:
        character_id, name = await linking.who_signed_in(code)
    except linking.LinkError:
        return _page(request, state="failed", status=400)
    corp_id, alliance_id = await linking.affiliation(character_id)
    # Nothing is stored yet: the page asks "link this character to this Discord account?" and
    # the confirm button sends the signed slip back (see linking.make_slip).
    slip = linking.make_slip(who[0], who[1], character_id, name, corp_id, alliance_id)
    return _page(request, state="confirm", character=name, character_id=character_id, discord_name=who[1], slip=slip)


@router.post("/confirm")
async def confirm(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    p = linking.read_slip(str(form.get("slip") or ""))
    if not linking.ready() or p is None:
        return _page(request, state="expired", status=400)
    row = linking.store(db, p["d"], p["n"], p["c"], p["cn"], p["co"], p["al"])
    from app.services.hauling_v2 import discord_quotes, discord_sync, pricing
    cherry = discord_quotes.standing(db, row)[0] == pricing.TIER_CHERRY
    db.commit()
    await discord_sync.after_login(p["d"], p["cn"], cherry)      # nickname and roles in the customer server
    return _page(request, state="done", character=p["cn"], character_id=p["c"], discord_name=p["n"])
