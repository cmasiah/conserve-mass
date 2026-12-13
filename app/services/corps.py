"""Which corporations the app reads corp-level data for.

* The home corp (Conserve Mass) is the only one whose courier contracts are polled.
* Any linked character's corp is listed, but its corp jobs, blueprints and hangars are
  synced only when switched on (Characters page), and only through Director+ characters.
  Members' personal data never depends on this.
"""
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Asset, AssetNode, Blueprint, Corporation, IndustryJob, SyncState


def home_corp(db: Session) -> Corporation | None:
    return db.scalar(select(Corporation).where(Corporation.is_home.is_(True)).limit(1))


def corp_sync_keys(corp_id: int) -> list[str]:
    """Every ESI cache marker the Corp data switch covers (copy jobs have their own switch)."""
    return [f"jobs:corp:{corp_id}", f"bps:corp:{corp_id}", f"divisions:{corp_id}",
            f"assets:corp:{corp_id}", f"assetsync:corp:{corp_id}", f"orders:corp:{corp_id}"]


def forget_untracked(db: Session) -> int:
    """Drop cache markers (and the errors on them) left by corps whose data is switched off,
    so an old 403 doesn't hang on a sync panel for a corp nothing asks about any more."""
    keys = [k for c in db.scalars(select(Corporation).where(Corporation.is_tracked.is_(False)))
            for k in corp_sync_keys(c.corporation_id)]
    return (db.execute(delete(SyncState).where(SyncState.key.in_(keys))).rowcount or 0) if keys else 0


def set_tracked(db: Session, corp: Corporation, on: bool) -> None:
    """Switch corp data on/off. Off deletes the corp jobs, blueprints and hangar places
    already pulled in (and their ESI cache markers, so switching back on refetches)."""
    corp.is_tracked = on
    if on:
        return
    cid = corp.corporation_id
    for model in (IndustryJob, Blueprint, AssetNode, Asset):
        db.execute(delete(model).where(model.owner_type == "corporation",
                                       model.owner_id == cid))
    db.execute(delete(SyncState).where(SyncState.key.in_(corp_sync_keys(cid))))


def set_copy_jobs(db: Session, corp: Corporation, on: bool) -> None:
    """Read this corp's copying jobs for the Orchard, and nothing else. Off deletes them and the
    ESI marker so switching back on refetches."""
    from app.models import CherryCopyJob
    corp.copy_jobs = on
    if on:
        return
    db.execute(delete(CherryCopyJob).where(CherryCopyJob.corporation_id == corp.corporation_id))
    db.execute(delete(SyncState).where(SyncState.key == f"cjobs:corp:{corp.corporation_id}"))


def ensure_corp(db: Session, corp_id: int, info: dict | None) -> tuple[Corporation, bool]:
    """Make sure a linked character's corp is listed. Returns (corp, is_new).
    The first corp (or CORPORATION_ID) becomes home and is tracked; others start off."""
    corp = db.get(Corporation, corp_id)
    is_new = corp is None
    if is_new:
        corp = Corporation(corporation_id=corp_id, is_tracked=False, is_home=False)
        db.add(corp)
    if info and not corp.name:
        corp.name, corp.ticker = info.get("name"), info.get("ticker")
    wanted = get_settings().corporation_id
    if not corp.is_home and home_corp(db) is None and (not wanted or wanted == corp_id):
        corp.is_home = True
        corp.is_tracked = True
    return corp, is_new


CONTRACT_SCOPE = "esi-contracts.read_corporation_contracts.v1"


def pick_poller(db: Session, corp: Corporation, leaving: int | None = None) -> int | None:
    """Another character to read the corp's contracts with, when the one doing it is removed
    or its login no longer works: a character in the corp with a working token that has the
    corp-contracts scope, admins first. Sets it and returns its id; None when there is none."""
    from app.models import Character, EsiToken
    best = None
    for ch, tok in db.execute(select(Character, EsiToken).join(EsiToken, EsiToken.character_id == Character.character_id)
                              .where(Character.corporation_id == corp.corporation_id)):
        if ch.character_id == leaving or not tok.is_valid or CONTRACT_SCOPE not in tok.scope_set:
            continue
        key = (not ch.is_admin, ch.name or "")
        if best is None or key < best[0]:
            best = (key, ch.character_id)
    corp.sync_character_id = best[1] if best else None
    return corp.sync_character_id
