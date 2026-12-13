"""Hauling v2 linking: a customer proves which EVE character they are to the Discord bot.

/login in Discord answers privately with an address on the public link page. There the
customer signs in with EVE through a second EVE application that asks for no scopes, so
the app learns the character's name and id and nothing else. The character, its
corporation and alliance are stored against the Discord account; no token is kept.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import logging
import secrets
import time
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


# ------------------------------------------------------------------ the code that finishes a login
# Signing in with EVE proves which character is in the browser, not who is on Discord: a link
# made for one Discord account can be opened by anyone it is sent to. So the sign-in only
# shows a short code, and the login is stored when that code is typed into Discord by the
# account the link was made for (/login code). Whoever opened the link has to pass it on
# knowingly; a click alone links nothing.
CODE_MINUTES = 10
CODE_TRIES = 5
_CODE_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"       # nothing that reads two ways (0/O, 1/I)
_PENDING: dict[int, dict] = {}                           # Discord user id -> the sign-in waiting for its code


def hold(discord_user_id: int, discord_name: str, character_id: int, character_name: str,
         corporation_id: int | None, alliance_id: int | None) -> str:
    """Keep a finished EVE sign-in until its code comes back from Discord. Returns the code."""
    now = time.time()
    for k in [k for k, p in _PENDING.items() if p["until"] < now]:
        del _PENDING[k]
    code = "".join(secrets.choice(_CODE_LETTERS) for _ in range(6))
    _PENDING[int(discord_user_id)] = {
        "code": code, "until": now + CODE_MINUTES * 60, "tries": 0, "discord_name": discord_name,
        "character_id": int(character_id), "character_name": character_name,
        "corporation_id": corporation_id, "alliance_id": alliance_id}
    return code


def claim(discord_user_id: int, code: str) -> dict | None:
    """The waiting sign-in of this Discord account, if the code is right and in time. A few
    wrong guesses throw it away."""
    p = _PENDING.get(int(discord_user_id))
    if p is None:
        return None
    if p["until"] < time.time():
        del _PENDING[int(discord_user_id)]
        return None
    given = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    if not hmac.compare_digest(given.encode(), p["code"].encode()):
        p["tries"] += 1
        if p["tries"] >= CODE_TRIES:
            del _PENDING[int(discord_user_id)]
        return None
    return _PENDING.pop(int(discord_user_id))


async def complete(discord_user_id: int, code: str, bot=None) -> str | None:
    """/login code: store who this Discord account proved to be, then the nickname and roles.
    Returns the character's name, or None when the code is wrong or too old."""
    p = claim(discord_user_id, code)
    if p is None:
        return None
    from app.db import session_scope
    from app.services.hauling_v2 import discord_quotes, discord_sync, pricing
    with session_scope() as db:
        row = store(db, int(discord_user_id), p["discord_name"], p["character_id"], p["character_name"],
                    p["corporation_id"], p["alliance_id"])
        cherry = discord_quotes.standing(db, row)[0] == pricing.TIER_CHERRY
        db.commit()
    await discord_sync.after_login(int(discord_user_id), p["character_name"], cherry, bot=bot)
    return p["character_name"]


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
