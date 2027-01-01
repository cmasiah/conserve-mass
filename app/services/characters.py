"""Per-character tracking choices (Characters page toggles) and the scopes they need."""
from dataclasses import dataclass

import logging

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.esi.sso import PERSONAL_SCOPES
from app.models import Blueprint, Character, IndustryJob, SyncState

log = logging.getLogger(__name__)

SKILLS = "esi-skills.read_skills.v1"
SKILLQUEUE = "esi-skills.read_skillqueue.v1"
CHAR_JOBS = "esi-industry.read_character_jobs.v1"
CHAR_BPS = "esi-characters.read_blueprints.v1"
ASSETS = "esi-assets.read_assets.v1"


@dataclass(frozen=True)
class Toggle:
    key: str          # matches Character.track_<key>
    label: str
    help: str
    scopes: tuple[str, ...]


TOGGLES = (
    # help: the switch's hover, one short line
    Toggle("skills", "Skills", "Skills and training queue", (SKILLS, SKILLQUEUE)),
    Toggle("industry", "Industry", "A builder: slots, own jobs and blueprints", (CHAR_JOBS, CHAR_BPS)),
    Toggle("assets", "Assets", "Own assets, hourly", (ASSETS,)),
)
BY_KEY = {t.key: t for t in TOGGLES}


def is_on(char: Character, key: str) -> bool:
    if key == "industry":          # one switch for building: slots and personal jobs
        return bool(char.track_industry or char.track_slots)
    return bool(getattr(char, f"track_{key}"))


# What each scope the app can use is for, so a character missing one can say what it loses.
SCOPE_FEATURES = {
    SKILLS: "Skills: slots, the slot plan and the Skills tab",
    SKILLQUEUE: "Skill queue: the Queues tab and queue alerts on Home",
    CHAR_JOBS: "Its own industry jobs (Jobs, slots in use, build progress)",
    CHAR_BPS: "Its own blueprints (Blueprints, manufacturing coverage)",
    ASSETS: "Its own assets (Assets, Materials, manufacturing stockpiles)",
    "esi-universe.read_structures.v1": "Names of the structures its jobs and assets are in",
    "esi-clones.read_implants.v1": "Implants (Implants tab, faster jobs in the slot plan)",
    "esi-clones.read_clones.v1": "Jump clones and home station",
    "esi-wallet.read_character_wallet.v1": "Wallet (Market, money made on a build)",
    "esi-markets.read_character_orders.v1": "Market orders and undercut alerts",
    "esi-planets.manage_planets.v1": "Planets: PI colonies and extractor alerts",
    "esi-contracts.read_corporation_contracts.v1": "Corp courier contracts (contract poller)",
    "esi-industry.read_corporation_jobs.v1": "Corp industry jobs",
    "esi-assets.read_corporation_assets.v1": "Corp hangars and containers",
    "esi-corporations.read_blueprints.v1": "Corp blueprints",
    "esi-corporations.read_divisions.v1": "Corp hangar division names",
    "esi-wallet.read_corporation_wallets.v1": "Corp wallets (Market)",
    "esi-markets.read_corporation_orders.v1": "Corp market orders",
    "esi-markets.structure_markets.v1": "Structure market prices for undercut checks",
    "esi-location.read_location.v1": "Jump planner: where a JF pilot is now",
    "esi-location.read_ship_type.v1": "Jump planner: which ship a JF pilot is in",
    "esi-location.read_online.v1": "Jump planner: whether a JF pilot is logged in",
    "esi-characters.read_fatigue.v1": "Command Center: this JF pilot's live jump fatigue",
    "esi-contracts.read_character_contracts.v1": "Its own contracts: Cherry Orchard copies, and hulls sold by contract",
    "esi-ui.write_waypoint.v1": "In-game button: Set destination on a jump or haul step",
    "esi-ui.open_window.v1": "In-game button: Open in market on a buy line",
    "esi-characters.read_notifications.v1": "The game's notifications (fuel, attacks, moon extractions) in Needs you",
    "esi-industry.read_character_mining.v1": "Its mining ledger (Wallet, Mining)",
}


def wanted_scopes(char: Character) -> list[str]:
    """Every scope the app can use for this character's role."""
    from sqlalchemy.orm import object_session

    from app.esi.sso import (CLONE_SCOPES, CORP_INDUSTRY_SCOPES, COURIER_SCOPES, LOCATION_SCOPES,
                             MORE_CORP_SCOPES, MORE_SCOPES)
    from app.models import JumpPilot
    want = list(PERSONAL_SCOPES) + CLONE_SCOPES + MORE_SCOPES
    db = object_session(char)
    if db is not None and db.get(JumpPilot, char.character_id) is not None:
        want += LOCATION_SCOPES          # only JF pilots need to share where they are
        from app.esi.sso import FAT_OK_KEY, FATIGUE_SCOPE
        from app.models import Setting
        if db.get(Setting, FAT_OK_KEY) is not None:
            want.append(FATIGUE_SCOPE)       # once the EVE app allows it, JF pilots can share fatigue
    if db is not None:
        from app.esi.sso import GAME_OK_KEY, GAME_SCOPES
        from app.models import Setting
        if db.get(Setting, GAME_OK_KEY) is not None:
            want += GAME_SCOPES              # once the EVE app allows them, every character can add them
    if db is not None:
        from app.services import cherry_contracts
        tracked = cherry_contracts.tracked(db)
        if tracked is not None and tracked.character_id == char.character_id:
            want.append("esi-contracts.read_character_contracts.v1")
    if char.link_role == "director":
        want += COURIER_SCOPES + CORP_INDUSTRY_SCOPES + MORE_CORP_SCOPES
    return list(dict.fromkeys(want))


def scope_summary(char: Character) -> dict:
    """Granted and missing scopes (with what each is for) against what the role can use."""
    have = char.token.scope_set if char.token else set()
    want = wanted_scopes(char)
    other = sorted(have - set(want))
    return {"granted": [(s, SCOPE_FEATURES.get(s, "")) for s in want if s in have],
            "missing": [(s, SCOPE_FEATURES.get(s, "")) for s in want if s not in have],
            "other": other, "extra": [(s, SCOPE_FEATURES.get(s, "Granted on another page")) for s in other],
            "total": len(want)}


def optional_missing(char: Character) -> list[tuple[str, str]]:
    """(scope, what it's for) the app could use for this character's role but its token
    doesn't have. Not an error: re-linking adds them if you want those features."""
    if char.token is None:
        return []
    return scope_summary(char)["missing"]


def missing_scopes(char: Character) -> list[str]:
    """Personal scopes this character's enabled toggles need but its token lacks."""
    have = char.token.scope_set if char.token else set()
    need = [s for t in TOGGLES if is_on(char, t.key) for s in t.scopes]
    return [s for s in dict.fromkeys(need) if s not in have]


def has_personal_access(char: Character) -> bool:
    tok = char.token
    return bool(tok and tok.is_valid and set(PERSONAL_SCOPES) <= tok.scope_set)


def set_tracking(db: Session, char: Character, key: str, on: bool) -> None:
    """Flip one toggle. Switching industry off drops the character's personal jobs and
    blueprints (and their ESI cache markers, so switching back on refetches them)."""
    if key not in BY_KEY:
        raise ValueError(key)
    setattr(char, f"track_{key}", on)
    if key == "industry":
        char.track_slots = on
    cid = char.character_id
    if key == "industry" and not on:
        db.execute(delete(IndustryJob).where(IndustryJob.owner_type == "character",
                                             IndustryJob.owner_id == cid))
        db.execute(delete(Blueprint).where(Blueprint.owner_type == "character",
                                           Blueprint.owner_id == cid))
        db.execute(delete(SyncState).where(SyncState.key.in_(
            [f"jobs:char:{cid}", f"bps:char:{cid}"])))
    if key == "skills" and not on:
        # Keep the last known skills (slots still work); just refetch fresh when re-enabled.
        db.execute(delete(SyncState).where(SyncState.key.in_(
            [f"skills:{cid}", f"skillqueue:{cid}"])))


def remove(db: Session, char: Character) -> None:
    """Delete a character and everything synced for it: token, skills and skill queue (by
    foreign-key cascade), personal jobs, blueprints, assets, wallet, market orders,
    planets, implants and clones, and its ESI cache markers. Corp data stays."""
    from sqlalchemy import or_
    from app.models import Asset, AssetNode, MarketOrder, OrderRecord, PiColony, PiDay, PiSample, PiVisit, WalletJournal, WalletTransaction
    for key in ("industry", "skills"):
        set_tracking(db, char, key, False)
    cid = char.character_id
    for model in (Asset, AssetNode, WalletTransaction, WalletJournal, MarketOrder, OrderRecord):
        db.execute(delete(model).where(model.owner_type == "character", model.owner_id == cid))
    for model in (PiColony, PiSample, PiDay, PiVisit):
        db.execute(delete(model).where(model.character_id == cid))
    db.execute(delete(SyncState).where(or_(
        SyncState.key.like(f"%:char:{cid}"),
        SyncState.key.in_([f"{p}:{cid}" for p in ("skills", "skillqueue", "attributes", "clones",
                                                  "implants", "planets", "queue", "token", "slots")]))))
    from app.services import charinfo, corps
    charinfo.drop(db, cid)
    from app.models import Corporation
    for corp in db.scalars(select(Corporation).where(Corporation.sync_character_id == cid)):
        # It read the corp's contracts: hand that to someone else, or contract sync stops.
        if corps.pick_poller(db, corp, leaving=cid) is None:
            log.warning("%s read %s's contracts and nobody else can: link a character with the "
                        "corp contracts scope", char.name, corp.name or corp.corporation_id)
    db.delete(char)


async def refresh_corps() -> int:
    """Read every linked character's corporation and alliance from ESI (its public
    affiliation lookup) and store them, so a character is shown in the corp it is really in.
    Returns how many characters changed corp."""
    import logging

    from sqlalchemy import select

    from app.db import session_scope
    from app.esi import client as esi
    from app.models import Corporation
    from app.services import corps
    with session_scope() as db:
        ids = [c.character_id for c in db.scalars(select(Character))]
    if not ids:
        return 0
    try:
        rows = await esi.post("/characters/affiliation", ids)
    except Exception as e:        # ESI down: keep what we have
        logging.getLogger(__name__).info("Affiliation refresh failed: %s", e)
        return 0
    seen = {int(r["character_id"]): r for r in rows or []}
    info: dict[int, dict] = {}
    with session_scope() as db:
        have = {c.corporation_id for c in db.scalars(select(Corporation)) if c.name}
    for r in seen.values():
        cid = int(r["corporation_id"])
        if cid not in have and cid not in info:
            try:
                info[cid] = await esi.get(f"/corporations/{cid}")
            except Exception:
                info[cid] = {}
    changed = 0
    with session_scope() as db:
        for cid, r in seen.items():
            ch = db.get(Character, cid)
            if ch is None:
                continue
            corp_id = int(r["corporation_id"])
            if ch.corporation_id != corp_id:
                ch.corporation_id, changed = corp_id, changed + 1
            ch.alliance_id = r.get("alliance_id")
            corp, _ = corps.ensure_corp(db, corp_id, info.get(corp_id))
            if info.get(corp_id) and not corp.name:
                corp.name, corp.ticker = info[corp_id].get("name"), info[corp_id].get("ticker")
    return changed
