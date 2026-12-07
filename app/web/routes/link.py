"""The public link page: the only part of the app meant to be reachable from the internet.
A customer who ran /link in Discord signs in with EVE here (no scopes) so the bot knows
which character they are. Nothing else about the app is shown or reachable from it."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.services.hauling_v2 import linking
from app.web.templating import templates

router = APIRouter(prefix="/link")


def _page(request: Request, **ctx):
    ctx.setdefault("state", "start")
    return templates.TemplateResponse(request, "hv2_link.html", ctx, status_code=ctx.pop("status", 200))


@router.get("")
def landing(request: Request, t: str = ""):
    if not get_settings().link_ready:
        return _page(request, state="off", status=503)
    who = linking.read_token(t)
    if who is None:
        return _page(request, state="expired", status=400)
    return _page(request, state="start", token=t, discord_name=who[1])


@router.get("/start")
def start(request: Request, t: str = ""):
    if not get_settings().link_ready or linking.read_token(t) is None:
        return _page(request, state="expired", status=400)
    return RedirectResponse(linking.authorize_url(t), status_code=303)


@router.get("/callback")
async def callback(request: Request, code: str = "", state: str = "", db: Session = Depends(get_db)):
    who = linking.read_token(state)
    if not get_settings().link_ready or who is None or not code:
        return _page(request, state="expired", status=400)
    try:
        character_id, name = await linking.who_signed_in(code)
    except linking.LinkError:
        return _page(request, state="failed", status=400)
    corp_id, alliance_id = await linking.affiliation(character_id)
    linking.store(db, who[0], who[1], character_id, name, corp_id, alliance_id)
    db.commit()
    return _page(request, state="done", character=name, character_id=character_id, discord_name=who[1])
