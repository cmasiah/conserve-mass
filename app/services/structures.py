"""Structures the app can't name (no docking access): what they're attached to, whether the
app is still asking, and the buttons to stop or try again."""
from __future__ import annotations

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.esi import resolver
from app.models import Asset, Character, Contract, Location


def _status(loc: Location, now) -> tuple[str, str]:
    """(label, kind): kind is 'stopped' or 'waiting'."""
    if resolver.gave_up(loc):
        return "Stopped asking: no character has access", "stopped"
    wait = resolver.retry_wait(loc)
    left = (loc.resolved_at + wait - now) if loc.resolved_at else None
    if left is None or left.total_seconds() <= 0:
        return "Will ask again on the next sync", "waiting"
    h = int(left.total_seconds() // 3600)
    when = f"{h // 24}d {h % 24}h" if h >= 24 else f"{max(h, 1)}h"
    return f"Asks again in {when}", "waiting"


def unnamed(db: Session) -> list[dict]:
    now = utcnow()
    locs = list(db.scalars(select(Location).where(
        Location.kind == "structure", Location.name.is_(None)).order_by(Location.location_id)))
    if not locs:
        return []
    ids = [loc.location_id for loc in locs]
    chars = {c.character_id: c.name for c in db.scalars(select(Character))}
    assets: dict[int, list] = {i: [] for i in ids}
    for site, owner_type, owner_id, n in db.execute(
            select(Asset.site_id, Asset.owner_type, Asset.owner_id, func.count())
            .where(Asset.site_id.in_(ids)).group_by(Asset.site_id, Asset.owner_type, Asset.owner_id)):
        assets[site].append((owner_type, owner_id, n))
    contracts: dict[int, list] = {i: [] for i in ids}
    for c in db.scalars(select(Contract).where(or_(Contract.start_location_id.in_(ids),
                                                   Contract.end_location_id.in_(ids)))):
        for i in (c.start_location_id, c.end_location_id):
            if i in contracts:
                contracts[i].append(c)
    out = []
    for loc in locs:
        seen = []
        for owner_type, owner_id, n in assets[loc.location_id]:
            who = chars.get(owner_id) if owner_type == "character" else "the corp"
            seen.append(f"{n} asset stack{'s' if n != 1 else ''} of {who or owner_id}")
        cs = contracts[loc.location_id]
        if cs:
            names = sorted({(c.customer.name if c.customer and c.customer.name else str(c.issuer_id)) for c in cs})
            seen.append(f"{len(cs)} contract{'s' if len(cs) != 1 else ''} ({', '.join(names[:3])})")
        label, kind = _status(loc, now)
        out.append({"id": loc.location_id, "fails": loc.access_fails or 0, "label": label, "kind": kind,
                    "refused": [chars.get(c, str(c)) for c in sorted(resolver.denied_ids(loc))],
                    "seen": seen or ["nothing current (old record)"], "system": loc.system_name or ""})
    out.sort(key=lambda r: (r["kind"] != "waiting", r["id"]))
    return out


def try_again(db: Session, location_id: int) -> bool:
    loc = db.get(Location, location_id)
    if loc is None or loc.name:
        return False
    loc.access_fails, loc.denied, loc.resolved_at = 0, "", None
    return True


def stop_asking(db: Session, location_id: int) -> bool:
    loc = db.get(Location, location_id)
    if loc is None or loc.name:
        return False
    loc.access_fails = max(loc.access_fails or 0, resolver.GIVE_UP_AFTER)
    loc.resolved_at = utcnow()
    return True


def stop_all(db: Session) -> int:
    """Stop asking about every unnamed structure still being asked about."""
    n = 0
    for loc in db.scalars(select(Location).where(Location.kind == "structure", Location.name.is_(None))):
        if not resolver.gave_up(loc):
            loc.access_fails = max(loc.access_fails or 0, resolver.GIVE_UP_AFTER)
            loc.resolved_at = utcnow()
            n += 1
    return n


def try_all(db: Session) -> int:
    """Ask again, from scratch, about every unnamed structure."""
    n = 0
    for loc in db.scalars(select(Location).where(Location.kind == "structure", Location.name.is_(None))):
        loc.access_fails, loc.denied, loc.resolved_at = 0, "", None
        n += 1
    return n
