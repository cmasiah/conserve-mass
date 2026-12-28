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


MAX_ITEMS = 5      # lines per side; the rest is one "+N more kinds" line


def items_text(items: list[dict], names: dict[int, str]) -> str:
    """The contract's items for the DM, short: like items merged ("**5×** Providence Blueprint",
    ESI lists each blueprint copy on its own), most first, a few lines at most."""
    from app.services.inbox_alerts import more_line
    out = []
    for label, inc in (("Items", True), ("In return", False)):
        n: dict[int, int] = {}
        for r in items:
            if bool(r.get("is_included", True)) == inc:
                n[r["type_id"]] = n.get(r["type_id"], 0) + int(r.get("quantity", 1) or 1)
        if not n:
            continue
        name = lambda t: names.get(t, f"Item {t}")   # noqa: E731
        rows = sorted(n.items(), key=lambda r: (-r[1], name(r[0])))
        lines = [f"• **{q:,}×** {name(t)}" for t, q in rows[:MAX_ITEMS]]
        if len(rows) > MAX_ITEMS:
            rest = rows[MAX_ITEMS:]
            lines.append(more_line(len(rest), sum(q for _t, q in rest)))
        out.append(f"**{label}:**\n" + "\n".join(lines))
    return "\n".join(out)


def accepting(db: Session, rows: list[dict]) -> list[dict]:
    """The contracts that this look will report as accepted (their items are worth reading)."""
    from app.services.jump import _get_json
    seen = {int(k): v for k, v in (_get_json(db, SEEN_KEY, {}) or {}).items()}
    if not seen:
        return []
    return [r for r in rows if r.get("status") in DONE and seen.get(int(r["contract_id"])) == "outstanding"]


def evaluate(db: Session, rows: list[dict], owners: dict[int, str], now: datetime | None = None,
             items: dict[int, str] | None = None, mains: dict[int, int] | None = None) -> int:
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
                                                  f"**Note:** {what}" if what else "",
                                                  (items or {}).get(cid, "")) if x),
                       url=url, line=f"{who} accepted {whose}'s {kind.lower()}" + (f" · {_fmt(price)} ISK" if price else ""),
                       type_id=(mains or {}).get(cid), author_id=r.get("acceptor_id")):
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
                       url=url, line=f"{whose}'s {kind.lower()}" + (f" to {to}" if to else "") + f" · {hours}h left",
                       author_id=r.get("assignee_id")):
                n += 1
        seen[cid] = st
    _set_json(db, SEEN_KEY, {str(k): v for k, v in seen.items()})
    return n


async def read_sales(sold: list[dict]) -> int:
    """Finished item exchanges your characters put up, for themselves or for their corporation:
    read what was in each, once, and keep what a build makes (build_sales). Network first, one
    short write per contract. Returns how many sale rows were added."""
    from app.services import build_sales
    with session_scope() as db:
        todo = build_sales.unread(db, sold)
    added = 0
    for r in todo:
        cid, by = int(r["contract_id"]), r["issuer_id"]
        with session_scope() as db:
            try:
                tok = await esi.access_token(db, by)
                db.commit()
                items = await esi.get(f"/characters/{by}/contracts/{cid}/items/", token=tok) or []
            except (esi.EsiError, esi.NoValidToken) as e:
                log.info("Items of sold contract %s unavailable: %s", cid, e)
                continue
        with session_scope() as db:
            added += build_sales.store(db, r, items)
            db.commit()
    return added


async def read_buys(bought: list[dict], mine: set[int]) -> int:
    """Finished item exchanges your characters accepted and paid for: read what was in each,
    once, and keep what a build planned to buy (build_buys). Network first, one short write
    per contract. Returns how many purchase rows were added."""
    from app.services import build_buys
    with session_scope() as db:
        todo = build_buys.unread(db, bought, mine)
    added = 0
    for r in todo:
        cid, by = int(r["contract_id"]), r["acceptor_id"]
        with session_scope() as db:
            try:
                tok = await esi.access_token(db, by)
                db.commit()
                items = await esi.get(f"/characters/{by}/contracts/{cid}/items/", token=tok) or []
            except (esi.EsiError, esi.NoValidToken) as e:
                log.info("Items of bought contract %s unavailable: %s", cid, e)
                continue
        with session_scope() as db:
            got = build_buys.store(db, r, items)
            db.commit()
        added += got
        if got and r.get("issuer_id"):
            try:                                   # who sold it, for the list on the Build page
                from app.esi import resolver
                with session_scope() as db:
                    await resolver.resolve_names(db, {int(r["issuer_id"])})
                    db.commit()
            except Exception as e:  # noqa: BLE001 — a name is a nicety
                log.info("Seller of contract %s not named: %s", cid, e)
    return added


async def check() -> int:
    """Read your characters' contracts (and the corp's own) and queue the DMs."""
    from app.esi import resolver
    from app.models import BulkReturn, Corporation
    from app.services.bulk import ISSUED_KEY
    from app.services.jump import _get_json
    rows: list[dict] = []
    owners: dict[int, str] = {}
    home: int | None = None
    sold: list[dict] = []          # finished item exchanges your characters put up: a build's hull may be in one
    bought: list[dict] = []        # finished item exchanges your characters accepted and paid for: a build's materials may be in one
    everyone: set[int] = set()     # all your characters: something moved between them is not a purchase
    with session_scope() as db:
        chars = [(c.character_id, c.name) for c in watchers(db)]
        from app.models import Character
        everyone = set(db.scalars(select(Character.character_id)))
        corp = db.scalar(select(Corporation).where(Corporation.is_home.is_(True)))
        if corp is not None:
            home = corp.corporation_id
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
                # (v3: every list is read once more, for the materials already bought by contract)
                res = await esi.get_cached_paged(db, f"charcon:v3:{cid}", f"/characters/{cid}/contracts", token=token)
                db.commit()
            except (esi.EsiError, esi.NoValidToken) as e:
                log.info("Contracts for %s unavailable: %s", name, e)
                continue
            if res.not_modified:
                from app.services.jump import _get_json as gj
                rows += [r for r in gj(db, f"charcon:rows:{cid}", []) or []]
                deals = gj(db, f"charcon:deals:{cid}", {}) or {}     # only so many are read a run: the rest wait here
                sold += deals.get("sold") or []
                bought += deals.get("bought") or []
                continue
            from app.services import own_couriers
            own_couriers.remember(db, res.data or [], home, {c for c, _n in chars})     # what your pilots flew, theirs or accepted
            from app.services import build_sales
            from app.services import build_buys
            deal = ("contract_id", "type", "status", "issuer_id", "acceptor_id", "price", "date_accepted", "date_completed")
            sold_now = [{k: r.get(k) for k in deal} for r in res.data or [] if r.get("issuer_id") == cid and build_sales.is_sale(r)]
            bought_now = [{k: r.get(k) for k in deal} for r in res.data or []
                          if r.get("acceptor_id") == cid and build_buys.is_purchase(r, everyone)]
            sold += sold_now
            bought += bought_now
            mine = [r for r in res.data or [] if r.get("issuer_id") == cid and r.get("type") in TYPES
                    and not r.get("for_corporation")]
            keep = ("contract_id", "type", "status", "issuer_id", "assignee_id", "acceptor_id", "price",
                    "reward", "title", "date_issued", "date_expired", "date_completed", "start_location_id")
            mine = [{k: r.get(k) for k in keep} for r in mine]
            from app.services.jump import _set_json
            _set_json(db, f"charcon:rows:{cid}", mine)
            _set_json(db, f"charcon:deals:{cid}", {"sold": sold_now, "bought": bought_now})
            db.commit()
            rows += mine
    try:
        await read_sales(sold)
    except Exception as e:  # noqa: BLE001 — a sale that could not be read is tried again next time
        log.info("Contract sales skipped: %s", e)
    try:
        await read_buys(bought, everyone)
    except Exception as e:  # noqa: BLE001 — a purchase that could not be read is tried again next time
        log.info("Contract purchases skipped: %s", e)
    # Your characters' own contracts can be bulk returns too (made from a personal hangar).
    try:
        from app.services import bulk
        with session_scope() as db:
            bulk.remember_personal(db, [r for r in rows if r.get("issuer_id") in dict(chars)])
            corp_row = db.scalar(select(Corporation).where(Corporation.is_home.is_(True)))
            corp_id, corp_char = ((corp_row.corporation_id, corp_row.sync_character_id)
                                  if corp_row else (None, None))
            db.commit()
        corp_tok = None
        if corp_id and corp_char:
            with session_scope() as db:
                try:
                    corp_tok = await esi.access_token(db, corp_char)
                    db.commit()
                except (esi.EsiError, esi.NoValidToken):
                    corp_tok = None
        await bulk.process_returns(corp_id, corp_tok)
    except Exception as e:  # noqa: BLE001 — returns must never stop the contract DMs
        log.info("Personal returns skipped: %s", e)
    # The items of contracts that were just accepted (personal: that character; corp: the sync director).
    texts: dict[int, str] = {}
    mains: dict[int, int] = {}
    with session_scope() as db:
        todo = accepting(db, rows)
        corp_row = db.scalar(select(Corporation).where(Corporation.is_home.is_(True)))
        corp_id = corp_row.corporation_id if corp_row else None
        corp_char = corp_row.sync_character_id if corp_row else None
    got: dict[int, list[dict]] = {}
    for r in todo[:10]:
        cid = int(r["contract_id"])
        mine = r.get("issuer_id") if r.get("issuer_id") in dict(chars) else None
        with session_scope() as db:
            try:
                if mine:
                    tok = await esi.access_token(db, mine)
                    got[cid] = await esi.get(f"/characters/{mine}/contracts/{cid}/items/", token=tok) or []
                elif corp_id and corp_char:
                    tok = await esi.access_token(db, corp_char)
                    got[cid] = await esi.get(f"/corporations/{corp_id}/contracts/{cid}/items", token=tok) or []
            except (esi.EsiError, esi.NoValidToken) as e:
                log.info("Items of contract %s unavailable: %s", cid, e)
    if got:
        type_ids = {i["type_id"] for rows_ in got.values() for i in rows_}
        with session_scope() as db:
            try:
                await resolver.resolve_names(db, type_ids)
                db.commit()
            except Exception as e:  # noqa: BLE001 — an unnamed item still shows by number
                log.info("Item names unavailable: %s", e)
            from app.services.assets import type_names
            names = type_names(db, type_ids)
            texts = {cid: items_text(rows_, names) for cid, rows_ in got.items() if rows_}
            from app.services import dm_art
            mains = {cid: dm_art.main_type(db, rows_) for cid, rows_ in got.items() if rows_}
    with session_scope() as db:
        ids = {r.get(k) for r in rows for k in ("acceptor_id", "assignee_id") if r.get(k)}
        try:
            await resolver.resolve_names(db, ids)
        except Exception as e:  # noqa: BLE001 — names are cosmetic
            log.info("Names unavailable: %s", e)
        n = evaluate(db, rows, owners, items=texts, mains=mains)
        db.commit()
    return n
