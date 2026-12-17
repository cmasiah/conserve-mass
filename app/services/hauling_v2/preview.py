"""See the hauling site as a customer sees it. The owner asks from the main app (a job card or
the customer hub); it hands over a short-lived signed ticket, and the hauling site opens as that
customer, read-only: nothing can be quoted, requested or sent while previewing. The ticket is
signed with a key of its own (from SESSION_SECRET), lives for a few minutes, and names one
character and, optionally, one order."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BulkJob, Contract, Customer, HaulCustomerGroup, HaulDiscordUser, HaulWebCustomer
from app.services.hauling_v2 import customers

TICKET_SECONDS = 300


def _key() -> bytes:
    from app.config import get_settings
    from app.security import app_key
    from app.services.hauling_v2 import linking
    secret = get_settings().session_secret
    return (app_key(secret, "haul-preview") if secret else "preview:" + linking.key()).encode()


def ticket(character_id: int, ref: str = "", *, now: float | None = None) -> str:
    body = json.dumps({"c": int(character_id), "r": ref, "e": int((now or time.time()) + TICKET_SECONDS)},
                      separators=(",", ":")).encode()
    sig = hmac.new(_key(), body, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(body).decode().rstrip("=") + "." + base64.urlsafe_b64encode(sig).decode().rstrip("=")


def read(tok: str, *, now: float | None = None) -> tuple[int, str] | None:
    """(character id, order ref) from a valid, unexpired ticket; None otherwise."""
    try:
        b64, s64 = str(tok).split(".", 1)
        body = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
        sig = base64.urlsafe_b64decode(s64 + "=" * (-len(s64) % 4))
    except (ValueError, TypeError):
        return None
    if not hmac.compare_digest(sig, hmac.new(_key(), body, hashlib.sha256).digest()):
        return None
    try:
        d = json.loads(body)
    except ValueError:
        return None
    if int(d.get("e", 0)) < (now or time.time()):
        return None
    ref = str(d.get("r") or "")
    return int(d["c"]), ref


def _head(group: HaulCustomerGroup | None) -> int | None:
    """The character a customer would sign in with: its head, else its first character."""
    if group is None:
        return None
    chars = [m for m in group.members if m.kind == "character"]
    head = next((m for m in chars if m.is_head), None) or (chars[0] if chars else None)
    return head.entity_id if head is not None else None


def for_group(db: Session, group: HaulCustomerGroup) -> int | None:
    """Who to preview a customer as: its main; for a customer of corporations only, a character
    known to be in one of them (a site sign-in or a Discord login)."""
    cid = _head(group)
    if cid is not None:
        return cid
    corps = [m.entity_id for m in group.members if m.kind == "corporation"]
    if not corps:
        return None
    w = db.scalar(select(HaulWebCustomer.character_id).where(HaulWebCustomer.corporation_id.in_(corps)).limit(1))
    if w:
        return w
    return db.scalar(select(HaulDiscordUser.character_id).where(HaulDiscordUser.corporation_id.in_(corps),
                                                                 HaulDiscordUser.character_id.is_not(None)).limit(1))


def for_key(db: Session, key: str) -> tuple[int, str] | None:
    """(character, order ref) to preview a card's order as: its customer's main when the sender
    is in a customer, else the sender."""
    kind, _, raw = key.partition(":")
    if not raw.isdigit():
        return None
    if kind == "job":
        job = db.get(BulkJob, int(raw))
        if job is None or not job.live:
            return None
        c, ref = job.live[0], f"b{job.id}"
    elif kind in ("contract", "courier"):
        c = db.get(Contract, int(raw))
        if c is None:
            return None
        ref = f"b{c.job_id}" if c.job_id else f"c{c.contract_id}"
    else:
        return None
    group = customers.group_of(db, "character", c.issuer_id, c.issuer_corp_id)
    return (_head(group) or c.issuer_id), ref


def customer_of(db: Session, character_id: int) -> HaulWebCustomer:
    """The site's view of this character: their own row when they've signed in, else one made
    up for the preview from what the app knows (never saved)."""
    row = db.get(HaulWebCustomer, character_id)
    if row is not None:
        return row
    from app.db import utcnow
    cust = db.get(Customer, character_id)
    user = db.scalar(select(HaulDiscordUser).where(HaulDiscordUser.character_id == character_id).limit(1))
    name = (cust.name if cust is not None else None) or (user.character_name if user is not None else None) or str(character_id)
    corp = (cust.corporation_id if cust is not None else None) or (user.corporation_id if user is not None else None)
    now = utcnow()
    return HaulWebCustomer(character_id=character_id, character_name=name, corporation_id=corp,
                           alliance_id=user.alliance_id if user is not None else None,
                           first_seen=now, last_seen=now, checked_at=now)
