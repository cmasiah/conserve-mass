"""Your own contracts: ones your characters (or the corp) put up for someone else.

Two DMs (Notifications, Character/Corp): someone accepted one (a sale, an exchange), and one
nobody has accepted is about to expire. A character's own contracts can only be read with the
character-contracts scope, so characters without it are skipped; the corp's own contracts come
from the corp contract sync. Return contracts of bulk jobs are left to the Hauling alerts.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope, utcnow
from app.esi import client as esi
from app.models import Character, EntityName, EsiToken
from app.services.notifier import enqueue

log = logging.getLogger(__name__)

SEEN_KEY = "charcon:seen"          # {contract_id: status} last time we looked
TYPES = ("item_exchange", "courier", "auction")
DONE = ("finished", "finished_issuer", "finished_contractor", "in_progress")
LABEL = {"item_exchange": "Item exchange", "courier": "Courier", "auction": "Auction"}


def _dt(v) -> datetime | None:
    if not v:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc)


def watchers(db: Session) -> list[Character]:
    from app.esi.sso import CONTRACT_CHAR_SCOPES
    out = []
    for c in db.scalars(select(Character).order_by(Character.name)):
        tok = db.get(EsiToken, c.character_id)
        if tok and tok.is_valid and set(CONTRACT_CHAR_SCOPES) <= tok.scope_set:
            out.append(c)
    return out


def _fmt(v: float | None) -> str:
    from app.utils import fmt_isk
    return fmt_isk(v or 0)


def evaluate(db: Session, rows: list[dict], owners: dict[int, str], now: datetime | None = None) -> int:
    """Queue the DMs for these contracts (already filtered to ours). Returns how many."""
    from app.services.jump import _get_json, _set_json
    from app.services.prefs import expiry_hours
    now = now or utcnow()
    horizon = now + timedelta(hours=expiry_hours(db))
    seen = {int(k): v for k, v in (_get_json(db, SEEN_KEY, {}) or {}).items()}
    first_run = not seen
    ids = {r.get(k) for r in rows for k in ("acceptor_id", "assignee_id") if r.get(k)}
    names = {e.entity_id: e.name for e in db.scalars(select(EntityName).where(EntityName.entity_id.in_(ids)))} if ids else {}
    n = 0
    url = f"{get_settings().base_url}/characters"
    for r in rows:
        cid, st = int(r["contract_id"]), r.get("status", "")
        before = seen.get(cid)
        whose = owners.get(r.get("issuer_id")) or owners.get(r.get("issuer_corporation_id")) or "You"
        kind = LABEL.get(r.get("type"), "Contract")
        what = (r.get("title") or "").strip()
        price = r.get("price") or r.get("reward") or 0
        if st in DONE and before == "outstanding" and not first_run:
            who = names.get(r.get("acceptor_id"), "someone")
            if enqueue(db, ref=f"characc:{cid}", kind="char_accepted", title="🤝 Your contract was accepted",
                       body="\n".join(x for x in (f"**{who}** accepted {whose}'s {kind.lower()}.",
                                                  f"**Price:** {_fmt(price)} ISK" if price else "",
                                                  f"**Note:** {what}" if what else "") if x),
                       url=url, line=f"{who} accepted {whose}'s {kind.lower()}" + (f" · {_fmt(price)} ISK" if price else "")):
                n += 1
        exp = _dt(r.get("date_expired"))
        if st == "outstanding" and exp and now < exp <= horizon:
            to = names.get(r.get("assignee_id"), "")
            left = exp - now
            hours = int(left.total_seconds() // 3600)
            issued = _dt(r.get("date_issued"))
            age = f", up {int((now - issued).total_seconds() // 86400)} days" if issued else ""
            if enqueue(db, ref=f"charexp:{cid}", kind="char_expiring", title="⏳ Your contract expires unaccepted",
                       body="\n".join(x for x in (f"{whose}'s {kind.lower()}" + (f" to **{to}**" if to else "") + f"{age}.",
                                                  f"**Expires in:** {hours // 24}d {hours % 24}h",
                                                  f"**Price:** {_fmt(price)} ISK" if price else "",
                                                  f"**Note:** {what}" if what else "") if x),
                       url=url, line=f"{whose}'s {kind.lower()}" + (f" to {to}" if to else "") + f" · {hours}h left"):
                n += 1
        seen[cid] = st
    _set_json(db, SEEN_KEY, {str(k): v for k, v in seen.items()})
    return n


async def check() -> int:
    """Read your characters' contracts (and the corp's own) and queue the DMs."""
    from app.esi import resolver
    from app.models import BulkReturn, Corporation
    from app.services.bulk import ISSUED_KEY
    from app.services.jump import _get_json
    rows: list[dict] = []
    owners: dict[int, str] = {}
    with session_scope() as db:
        chars = [(c.character_id, c.name) for c in watchers(db)]
        corp = db.scalar(select(Corporation).where(Corporation.is_home.is_(True)))
        if corp is not None:
            returns = set(db.scalars(select(BulkReturn.contract_id)))
            for r in _get_json(db, ISSUED_KEY, []) or []:
                if r["contract_id"] not in returns:
                    rows.append(dict(r, issuer_corporation_id=corp.corporation_id, issuer_id=None))
            owners[corp.corporation_id] = corp.name or "The corp"
    for cid, name in chars:
        owners[cid] = name
        with session_scope() as db:
            try:
                token = await esi.access_token(db, cid)
                res = await esi.get_cached_paged(db, f"charcon:{cid}", f"/characters/{cid}/contracts", token=token)
                db.commit()
            except (esi.EsiError, esi.NoValidToken) as e:
                log.info("Contracts for %s unavailable: %s", name, e)
                continue
            if res.not_modified:
                from app.services.jump import _get_json as gj
                rows += [r for r in gj(db, f"charcon:rows:{cid}", []) or []]
                continue
            mine = [r for r in res.data or [] if r.get("issuer_id") == cid and r.get("type") in TYPES
                    and not r.get("for_corporation")]
            keep = ("contract_id", "type", "status", "issuer_id", "assignee_id", "acceptor_id", "price",
                    "reward", "title", "date_issued", "date_expired")
            mine = [{k: r.get(k) for k in keep} for r in mine]
            from app.services.jump import _set_json
            _set_json(db, f"charcon:rows:{cid}", mine)
            db.commit()
            rows += mine
    with session_scope() as db:
        ids = {r.get(k) for r in rows for k in ("acceptor_id", "assignee_id") if r.get(k)}
        try:
            await resolver.resolve_names(db, ids)
        except Exception as e:  # noqa: BLE001 — names are cosmetic
            log.info("Names unavailable: %s", e)
        n = evaluate(db, rows, owners)
        db.commit()
    return n
