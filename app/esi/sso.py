"""EVE SSO (OAuth2 v2): authorize URL, code exchange, refresh, JWT validation."""
import asyncio
import base64
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
import jwt
from jwt import PyJWKClient

from app.config import get_settings
from app.db import release_write_lock

log = logging.getLogger(__name__)

AUTHORIZE_URL = "https://login.eveonline.com/v2/oauth/authorize"
TOKEN_URL = "https://login.eveonline.com/v2/oauth/token"
JWKS_URL = "https://login.eveonline.com/oauth/jwks"
ISSUERS = ("https://login.eveonline.com", "login.eveonline.com")

# Scope sets, by who's linking (EVE shows the list on its consent page):
#   courier   the contract poller: corp contracts + structure names.
#   personal  "Member": any character, any corp, no roles needed: only its OWN skills, jobs,
#             blueprints and assets. For alts and members outside Conserve Mass.
#   industry  "Director+": personal + corp jobs/blueprints/assets/divisions
#             + courier. Corp scopes only return data if the character has the roles.
COURIER_SCOPES = [
    "esi-contracts.read_corporation_contracts.v1",
    "esi-universe.read_structures.v1",
]
PERSONAL_SCOPES = [
    "esi-skills.read_skills.v1",
    "esi-skills.read_skillqueue.v1",
    "esi-industry.read_character_jobs.v1",
    "esi-characters.read_blueprints.v1",
    "esi-assets.read_assets.v1",
    "esi-universe.read_structures.v1",      # names of structures its jobs/assets sit in
]
# Implants, jump clones (Characters › Implants). Optional: EVE rejects the whole login with
# "invalid_scope" unless they're also ticked on the app at developers.eveonline.com, so
# they're only asked for on an "with implants" link, or once one such link has worked.
CLONE_SCOPES = [
    "esi-clones.read_implants.v1",
    "esi-clones.read_clones.v1",
]
# Wallet, market orders and planets (profit tracking, Market › Orders, PI). Optional the same
# way as the implants scopes, with their own switch: asked for once a "with wallet & PI"
# link has worked (which proves they're ticked on the EVE app).
MORE_SCOPES = [
    "esi-wallet.read_character_wallet.v1",
    "esi-markets.read_character_orders.v1",
    "esi-planets.manage_planets.v1",
]
MORE_CORP_SCOPES = [
    "esi-wallet.read_corporation_wallets.v1",
    "esi-markets.read_corporation_orders.v1",
    "esi-markets.structure_markets.v1",
]
MORE_OK_KEY = "sso:more_scopes_ok"
# Where a JF pilot is and what they're flying (Jump planner: start from the JF's location).
# Optional the same way: asked for on a "share location" link, or once one has worked.
LOCATION_SCOPES = [
    "esi-location.read_location.v1",
    "esi-location.read_ship_type.v1",
    "esi-location.read_online.v1",
]
LOC_OK_KEY = "sso:location_scopes_ok"
# A JF pilot's jump fatigue (Command Center). Never asked for by default: a scope that isn't
# ticked on the EVE developer app makes every sign-in fail. Asked for on a "fatigue" link,
# and from then on once one such sign-in has worked.
FATIGUE_SCOPE = "esi-characters.read_fatigue.v1"
FAT_OK_KEY = "sso:fatigue_scope_ok"
# In-game buttons ("Set destination", "Open in market"), the game's own notifications and a
# character's mining ledger. Never asked for by default, like fatigue: a scope that isn't
# ticked on the EVE developer app makes every sign-in fail. Asked for when the Add characters
# panel's box is ticked, and from then on once one such sign-in has worked.
GAME_SCOPES = [
    "esi-ui.open_window.v1",
    "esi-ui.write_waypoint.v1",
    "esi-characters.read_notifications.v1",
    "esi-industry.read_character_mining.v1",
]
GAME_OK_KEY = "sso:game_scopes_ok"
CORP_INDUSTRY_SCOPES = [
    "esi-industry.read_corporation_jobs.v1",
    "esi-assets.read_corporation_assets.v1",
    "esi-corporations.read_blueprints.v1",
    "esi-corporations.read_divisions.v1",   # corp hangar division names
]
INDUSTRY_SCOPES = [s for s in PERSONAL_SCOPES if s not in COURIER_SCOPES] + CORP_INDUSTRY_SCOPES
# Cherry Orchard: a character's own item-exchange contracts (what they've posted and what
# was accepted come off the Cherry stock). Added on top of whatever the token already has.
CONTRACT_CHAR_SCOPES = ["esi-contracts.read_character_contracts.v1"]
SCOPE_PROFILES = {
    "contracts": CONTRACT_CHAR_SCOPES,
    "courier": COURIER_SCOPES,
    "personal": PERSONAL_SCOPES,
    "industry": COURIER_SCOPES + INDUSTRY_SCOPES,
    "login": [],
}
CLONE_PROFILES = ("personal", "industry")
CLONES_OK_KEY = "sso:clone_scopes_ok"   # set once a login has actually granted them


# The optional groups, in the order shown on the Characters page. Each is asked for on
# every Member / Director+ link once it's switched on there (or a login has granted it),
# which is only safe when it's also ticked on the EVE developer app.
OPTIONAL_GROUPS = [
    ("clones", "Implants & jump clones", CLONES_OK_KEY),
    ("more", "Wallet, market orders & planets", MORE_OK_KEY),
    ("loc", "JF pilot location & ship", LOC_OK_KEY),
]


def group_scopes(key: str, profile: str = "industry") -> list[str]:
    return {"clones": CLONE_SCOPES, "more": more_scopes(profile), "loc": LOCATION_SCOPES}[key]


def enabled_groups(db) -> dict[str, bool]:
    """Which optional groups every link asks for (Characters page switches)."""
    from app.models import Setting
    return {key: db.get(Setting, ok) is not None for key, _label, ok in OPTIONAL_GROUPS}


def more_scopes(profile: str) -> list[str]:
    return MORE_SCOPES + (MORE_CORP_SCOPES if profile == "industry" else [])


def scopes_for(profile: str, clones: bool = False, more: bool = False,
               loc: bool = False) -> list[str]:
    scopes = list(SCOPE_PROFILES.get(profile, COURIER_SCOPES))
    if clones and profile in CLONE_PROFILES:
        scopes += [s for s in CLONE_SCOPES if s not in scopes]
    if more and profile in CLONE_PROFILES:
        scopes += [s for s in more_scopes(profile) if s not in scopes]
    if loc and profile in CLONE_PROFILES:
        scopes += [s for s in LOCATION_SCOPES if s not in scopes]
    return scopes


# What the "Add characters" panel lists, with a plain-words reason for each permission. Member
# is everything about the character itself, always on by default; Director+ adds the corp
# ones (they only return data if the character has the roles). Each can be unticked there.
MEMBER_CATALOG = [
    ("Skills & queue", [
        ("esi-skills.read_skills.v1", "Trained skills, job slots and bonuses"),
        ("esi-skills.read_skillqueue.v1", "Skill queue and its timing")]),
    ("Industry & blueprints", [
        ("esi-industry.read_character_jobs.v1", "Its running industry jobs"),
        ("esi-characters.read_blueprints.v1", "Its blueprints")]),
    ("Assets", [
        ("esi-assets.read_assets.v1", "Its assets and where they are"),
        ("esi-universe.read_structures.v1", "Names of the structures they sit in")]),
    ("Implants & jump clones", [
        ("esi-clones.read_implants.v1", "Implants plugged in"),
        ("esi-clones.read_clones.v1", "Jump clones and the jump timer")]),
    ("Wallet, market orders & planets", [
        ("esi-wallet.read_character_wallet.v1", "Wallet balance and profit tracking"),
        ("esi-markets.read_character_orders.v1", "Its market orders"),
        ("esi-planets.manage_planets.v1", "Planetary colonies and extractor timers")]),
    ("Location & ship", [
        ("esi-location.read_location.v1", "Where it is, for jump plans"),
        ("esi-location.read_ship_type.v1", "The ship it's flying"),
        ("esi-location.read_online.v1", "Whether it's online")]),
]
DIRECTOR_CATALOG = [
    ("Corp contracts", [
        ("esi-contracts.read_corporation_contracts.v1", "The corp's courier and bulk contracts")]),
    ("Corp industry", [
        ("esi-industry.read_corporation_jobs.v1", "Corp industry jobs"),
        ("esi-assets.read_corporation_assets.v1", "Corp hangars and containers"),
        ("esi-corporations.read_blueprints.v1", "Corp blueprints"),
        ("esi-corporations.read_divisions.v1", "Names of the corp's hangar divisions")]),
    ("Corp wallet & markets", [
        ("esi-wallet.read_corporation_wallets.v1", "Corp wallet divisions"),
        ("esi-markets.read_corporation_orders.v1", "Corp market orders"),
        ("esi-markets.structure_markets.v1", "Prices in structure markets")]),
]
PROFILE_CATALOG = {"personal": MEMBER_CATALOG, "industry": MEMBER_CATALOG + DIRECTOR_CATALOG}


def full_scopes(profile: str) -> list[str]:
    """Everything a Member / Director+ link asks for by default."""
    seen: list[str] = []
    for _label, rows in PROFILE_CATALOG.get(profile, []):
        seen += [sc for sc, _why in rows if sc not in seen]
    return seen


def chosen_scopes(profile: str, picked: list[str]) -> list[str]:
    """The ticked scopes, limited to the profile's own list (nothing else can be asked for).
    Nothing ticked means the full set."""
    allowed = full_scopes(profile)
    got = [sc for sc in allowed if sc in set(picked)]
    return got or allowed


PROFILE_LABELS = {"personal": "Member", "industry": "Director+", "courier": "Contracts only"}

_jwks_client: PyJWKClient | None = None


class SSOError(Exception):
    pass


class TokenRevoked(SSOError):
    """Refresh token no longer valid (revoked, or scopes changed). User must re-login."""


@dataclass
class TokenResult:
    access_token: str
    refresh_token: str
    expires_at: datetime
    character_id: int
    character_name: str
    scopes: list[str]


def authorize_url(state: str, scopes: list[str]) -> str:
    s = get_settings()
    params = {
        "response_type": "code",
        "redirect_uri": s.sso_callback_url,
        "client_id": s.esi_client_id,
        "scope": " ".join(scopes),
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def _basic_auth() -> str:
    s = get_settings()
    raw = f"{s.esi_client_id}:{s.esi_client_secret}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def claims_of(access_token: str, client_id: str) -> dict:
    """The verified claims of an EVE access token issued to that EVE application. One place
    for all three sign-ins (the app, the link page, the Orchard): CCP's keys are fetched once
    and kept, and a token made out to any other application is refused."""
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = PyJWKClient(JWKS_URL, cache_keys=True, lifespan=3600)
    key = _jwks_client.get_signing_key_from_jwt(access_token)
    claims = jwt.decode(
        access_token,
        key.key,
        algorithms=["RS256"],
        audience=client_id,          # must be among the token's audiences ("EVE Online" alone is any EVE app)
        options={"verify_iss": False},
        leeway=30,
    )
    if claims.get("iss") not in ISSUERS:
        raise SSOError(f"Unexpected token issuer {claims.get('iss')!r}")
    return claims


def _validate_jwt(access_token: str) -> dict:
    return claims_of(access_token, get_settings().esi_client_id)


def _is_revocation(resp) -> bool:
    """Only EVE saying "this refresh token is no good" (400 invalid_grant) means the character
    has to log in again. A 401 is about the app's own client id/secret, and any other 400 is a
    bad request: neither may throw away a working token (a typo in .env would otherwise
    unlink every character at once)."""
    if resp.status_code != 400:
        return False
    try:
        return resp.json().get("error") == "invalid_grant"
    except (ValueError, AttributeError):
        return False


async def _token_request(data: dict) -> TokenResult:
    s = get_settings()
    release_write_lock("EVE SSO")  # never wait on the network holding the DB write lock
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(
            TOKEN_URL,
            data=data,
            headers={"Authorization": _basic_auth(), "User-Agent": s.user_agent,
                     "Content-Type": "application/x-www-form-urlencoded"},
        )
    if data.get("grant_type") == "refresh_token" and _is_revocation(resp):
        raise TokenRevoked(resp.text[:300])
    if resp.status_code == 401:
        # EVE refused the app itself, not the character. Nothing is wrong with the tokens.
        log.error("EVE SSO refused this app's own credentials (401): check ESI_CLIENT_ID and ESI_CLIENT_SECRET")
    if resp.status_code != 200:
        raise SSOError(f"SSO token request failed: {resp.status_code} {resp.text[:300]}")

    payload = resp.json()
    claims = await asyncio.to_thread(_validate_jwt, payload["access_token"])
    scp = claims.get("scp", [])
    if isinstance(scp, str):
        scp = [scp]
    sub = claims["sub"]  # "CHARACTER:EVE:<id>"
    return TokenResult(
        access_token=payload["access_token"],
        refresh_token=payload.get("refresh_token") or data.get("refresh_token", ""),
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=int(payload["expires_in"])),
        character_id=int(sub.split(":")[-1]),
        character_name=claims.get("name", ""),
        scopes=scp,
    )


async def exchange_code(code: str) -> TokenResult:
    return await _token_request({"grant_type": "authorization_code", "code": code})


async def refresh(refresh_token: str) -> TokenResult:
    return await _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})
