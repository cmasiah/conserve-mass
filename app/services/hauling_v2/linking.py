"""Hauling v2 linking: a customer proves which EVE character they are to the Discord bot.

/login in Discord answers privately with an address on the public link page. There the
customer signs in with EVE through a second EVE application that asks for no scopes, so
the app learns the character's name and id and nothing else. The character, its
corporation and alliance are stored against the Discord account; no token is kept.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import secrets
from urllib.parse import urlencode

import httpx
import jwt
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.esi import client as esi
from app.esi import sso
from app.models import HaulDiscordUser

log = logging.getLogger(__name__)
LINK_MINUTES = 15
_run_key = secrets.token_urlsafe(48)          # used only when SESSION_SECRET isn't set: links end at a restart


class LinkError(Exception):
    pass


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(key(), salt="hv2-link")


def make_token(discord_user_id: int, discord_name: str = "") -> str:
    return _signer().dumps({"d": int(discord_user_id), "n": (discord_name or "")[:64]})


def read_token(token: str) -> tuple[int, str] | None:
    """(Discord user id, name) from a link that is genuine and under 15 minutes old."""
    try:
        data = _signer().loads(token or "", max_age=LINK_MINUTES * 60)
        return int(data["d"]), str(data.get("n") or "")
    except (BadSignature, KeyError, TypeError, ValueError):
        return None


def key() -> str:
    """The key the link page signs with (links, and the login picture's address)."""
    return get_settings().session_secret or _run_key


# ------------------------------------------------------------------ the confirm step
# Signing in with EVE proves which character is in the browser, not who is on Discord: a link
# made for one Discord account can be opened by anyone it is sent to. So the sign-in stores
# nothing. It shows "link <character> to Discord account <name>?" and the login is stored
# only when that is confirmed. The page carries a signed slip of what was proven, so the
# confirm needs no session and cannot be made up or changed.
CONFIRM_MINUTES = 10


def _slips() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(key(), salt="hv2-link-confirm")


def make_slip(discord_user_id: int, discord_name: str, character_id: int, character_name: str,
              corporation_id: int | None, alliance_id: int | None) -> str:
    return _slips().dumps({"d": int(discord_user_id), "n": discord_name, "c": int(character_id), "cn": character_name,
                           "co": corporation_id, "al": alliance_id})


def read_slip(slip: str) -> dict | None:
    try:
        data = _slips().loads(slip or "", max_age=CONFIRM_MINUTES * 60)
        return data if isinstance(data, dict) and isinstance(data.get("d"), int) and isinstance(data.get("c"), int) else None
    except BadSignature:
        return None


def authorize_url(token: str) -> str:
    """EVE sign-in with no scopes; the signed link rides along as the state."""
    s = get_settings()
    return f"{sso.AUTHORIZE_URL}?" + urlencode({"response_type": "code", "redirect_uri": s.link_callback_url,
                                                "client_id": s.link_client_id, "scope": "", "state": token})


PAUSED_KEY = "hv2:login_paused"        # set: login is switched off in Setup (no new people)


def paused() -> bool:
    from app.db import session_scope
    from app.models import Setting
    with session_scope() as db:
        row = db.get(Setting, PAUSED_KEY)
        return bool(row and row.value == "1")


def ready() -> bool:
    """Login is set up (LINK_* settings) and not switched off in Setup."""
    return get_settings().link_ready and not paused()


def login_url(discord_user_id: int, discord_name: str = "") -> str | None:
    """The address behind /login's button: EVE Online's own sign-in, with a signed 15-minute
    link riding along. None when linking isn't set up."""
    if not ready():
        return None
    return authorize_url(make_token(discord_user_id, discord_name))


def _claims(access_token: str) -> dict:
    try:
        return sso.claims_of(access_token, get_settings().link_client_id)
    except sso.SSOError as e:
        raise LinkError(str(e)) from e


async def who_signed_in(code: str) -> tuple[int, str]:
    """(character id, name) for a sign-in code. The token is read once and thrown away."""
    s = get_settings()
    basic = "Basic " + base64.b64encode(f"{s.link_client_id}:{s.link_client_secret}".encode()).decode()
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(sso.TOKEN_URL, data={"grant_type": "authorization_code", "code": code},
                                 headers={"Authorization": basic, "User-Agent": s.user_agent,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    if resp.status_code != 200:
        raise LinkError(f"EVE sign-in failed ({resp.status_code})")
    try:
        claims = await asyncio.to_thread(_claims, resp.json()["access_token"])
        return int(str(claims["sub"]).split(":")[-1]), str(claims.get("name") or "")
    except (jwt.PyJWTError, KeyError, ValueError) as e:
        raise LinkError("EVE sign-in could not be verified") from e


async def affiliation(character_id: int) -> tuple[int | None, int | None]:
    """(corporation id, alliance id) from ESI's public lookup; (None, None) if it is down."""
    try:
        rows = await esi.post("/characters/affiliation", [character_id])
    except esi.EsiError as e:
        log.info("Affiliation for %s unavailable: %s", character_id, e)
        return None, None
    row = next((r for r in rows or [] if r.get("character_id") == character_id), {})
    return row.get("corporation_id"), row.get("alliance_id")


def store(db: Session, discord_user_id: int, discord_name: str, character_id: int, character_name: str,
          corporation_id: int | None, alliance_id: int | None) -> HaulDiscordUser:
    """Remember who this Discord account proved to be. A block set earlier stays."""
    row = db.get(HaulDiscordUser, discord_user_id)
    if row is None:
        row = HaulDiscordUser(discord_user_id=discord_user_id)
        db.add(row)
    row.discord_name = discord_name or row.discord_name
    row.character_id, row.character_name = character_id, character_name
    row.corporation_id, row.alliance_id, row.linked_at = corporation_id, alliance_id, utcnow()
    db.flush()
    return row


def unlink(db: Session, discord_user_id: int) -> str | None:
    """Forget which character this Discord account proved to be, so it can run /login again
    (for another character, say). A quote block set on the account stays. Returns the
    character's name, or None when nothing was linked."""
    row = db.get(HaulDiscordUser, discord_user_id)
    if row is None or row.character_id is None:
        return None
    name = row.character_name or str(row.character_id)
    row.character_id = row.character_name = row.corporation_id = row.alliance_id = row.linked_at = None
    if not row.quotes_blocked and not row.block_message:
        db.delete(row)
    db.flush()
    return name


async def refresh_affiliations(bot=None) -> int:
    """Corporation and alliance are stored when someone logs in. People move: ask EVE where
    every linked character is now, and for each one that moved, update it and its roles (a
    character that left the alliance loses its quotes and its roles). Returns how many moved."""
    from sqlalchemy import select

    from app.db import session_scope
    from app.services.hauling_v2 import discord_sync
    with session_scope() as db:
        ids = sorted({c for c in db.scalars(select(HaulDiscordUser.character_id)
                                             .where(HaulDiscordUser.character_id.is_not(None)))})
    if not ids:
        return 0
    now: dict[int, tuple[int | None, int | None]] = {}
    try:
        for i in range(0, len(ids), 1000):
            for r in await esi.post("/characters/affiliation", ids[i:i + 1000]) or []:
                now[int(r["character_id"])] = (r.get("corporation_id"), r.get("alliance_id"))
    except (esi.EsiError, KeyError, TypeError, ValueError) as e:
        log.info("Affiliations not refreshed: %s", e)
        return 0
    moved: list[int] = []
    with session_scope() as db:
        for row in db.scalars(select(HaulDiscordUser).where(HaulDiscordUser.character_id.is_not(None))):
            got = now.get(row.character_id)
            if got is not None and got != (row.corporation_id, row.alliance_id):
                row.corporation_id, row.alliance_id = got
                moved.append(row.discord_user_id)
        db.commit()
    for uid in moved:
        await discord_sync.apply(uid, bot=bot)
    if moved:
        log.info("Linked characters that changed corporation or alliance: %d", len(moved))
    return len(moved)
