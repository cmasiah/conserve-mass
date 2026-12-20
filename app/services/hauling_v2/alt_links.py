"""Hauling v2: a logged-in customer asks for their alt corporation to be linked to them.

Customers log in with their main. Bulk contracts often come from an alt corporation, which
nothing ties to that main. With /link the customer names the corporation; the request waits
on the Setup page until the owner approves it. Approving puts the corporation in the main's
customer group and marks the group Trusted, so its contracts are accepted at the main's
rates. Nothing is linked on the customer's word alone.

Requests are a short list kept in settings (no table): [{"id", "discord_user_id",
"discord_name", "character_id", "character_name", "corp_id", "corp_name", "via", "asked"}].
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import HaulCustomerGroup, HaulDiscordUser, HaulGroupMember
from app.services.hauling_v2 import customers

KEY = "hv2:alt_requests"
KIND_REQUEST = "alt_link_request"
SENT, WAITING, LINKED, OWN = "sent", "waiting", "linked", "own"
MAX_WAITING = 5                      # per Discord account
TEXT = {SENT: "Sent for approval: **{corp}**. Once it's approved, contracts from it are accepted at your rates.",
        WAITING: "**{corp}** is already waiting for approval.",
        LINKED: "**{corp}** is already linked to you.",
        OWN: "**{corp}** is already served. Only an alt corporation needs linking.",
        "full": "You have several requests waiting already. Give those a moment first.",
        "unknown": "No corporation is called exactly “{corp}”. Copy the name from the corporation's in-game info window.",
        "down": "Couldn't look that corporation up just now. Try again in a minute."}


def _rows(db: Session) -> list[dict]:
    return list(customers._json(db, KEY, []) or [])


def _save(db: Session, rows: list[dict]) -> None:
    from app.services.jump import _set_json
    _set_json(db, KEY, rows)


def pending(db: Session) -> list[dict]:
    """The requests waiting for the owner, oldest first."""
    return _rows(db)


async def find_corporation(name: str) -> tuple[int, str] | None:
    """(id, exact name) of the corporation called this, from ESI's public name lookup.
    None when there is none; EsiError when ESI is down."""
    from app.esi import client as esi
    found = await esi.post("/universe/ids", [name.strip()])
    hit = next(iter((found or {}).get("corporations") or []), None)
    return (int(hit["id"]), str(hit["name"])) if hit else None


def own_group(db: Session, character_id: int) -> HaulCustomerGroup | None:
    """The group this character is itself a member of (not one it falls into through its corporation)."""
    row = db.scalar(select(HaulGroupMember).where(HaulGroupMember.kind == "character",
                                                  HaulGroupMember.entity_id == character_id))
    return row.group if row is not None else None


def submit(db: Session, user: HaulDiscordUser, corp_id: int, corp_name: str, via: str = "") -> str:
    """File a request for this logged-in account. Returns SENT, WAITING, LINKED, OWN or 'full'.
    `via`: on the hauling site, the character of that corporation they signed in with (proof
    they hold it). `user` there is the site's customer: a main with or without a Discord account."""
    if corp_id == user.corporation_id or customers.is_cherry(db, corp_id, corp_name):
        return OWN
    held = db.scalar(select(HaulGroupMember).where(HaulGroupMember.kind == "corporation",
                                                   HaulGroupMember.entity_id == corp_id))
    mine = own_group(db, user.character_id)
    if held is not None and mine is not None and held.group_id == mine.id:
        return LINKED
    rows = _rows(db)
    theirs = [r for r in rows if r["character_id"] == user.character_id]
    if any(r["corp_id"] == corp_id for r in theirs):
        return WAITING
    if len(theirs) >= MAX_WAITING:
        return "full"
    rows.append({"id": max((r["id"] for r in rows), default=0) + 1, "discord_user_id": user.discord_user_id,
                 "discord_name": user.discord_name or "", "character_id": user.character_id,
                 "character_name": user.character_name or str(user.character_id),
                 "corp_id": corp_id, "corp_name": corp_name, "via": via, "asked": utcnow().isoformat()})
    _save(db, rows)
    return SENT


def _take(db: Session, rid: int) -> dict | None:
    rows = _rows(db)
    hit = next((r for r in rows if r["id"] == rid), None)
    if hit is not None:
        _save(db, [r for r in rows if r["id"] != rid])
    return hit


def approve(db: Session, rid: int) -> tuple[dict, HaulCustomerGroup] | None:
    """Link the corporation to the main's own customer group (made now if there is none)
    and mark the group Trusted. Returns the request and the group; None when it is gone."""
    req = _take(db, rid)
    if req is None:
        return None
    group = own_group(db, req["character_id"])
    if group is None:
        group = customers.create_group(db)
        customers.link(db, group, "character", req["character_id"], req["character_name"], head=True)
    customers.link(db, group, "corporation", req["corp_id"], req["corp_name"])
    group.trusted = True
    db.flush()
    return req, group


def deny(db: Session, rid: int) -> dict | None:
    return _take(db, rid)


def notify(db: Session, req_corp: str, user: HaulDiscordUser) -> None:
    """A DM to the owner that a request is waiting."""
    from app.config import get_settings
    from app.services.notifier import enqueue
    enqueue(db, ref=f"altlink:{user.discord_user_id or user.character_id}:{req_corp}"[:120], kind=KIND_REQUEST, title="🔗 Alt corp link requested",
            body=f"**Main:** {user.character_name}\n**Alt corp:** {req_corp}\nApprove it in Discord → Customers → Unassigned.",
            url=f"{get_settings().base_url.rstrip('/')}/discord/customers#inbox", line=f"{user.character_name} asks to link {req_corp}", subject_id=user.character_id)
