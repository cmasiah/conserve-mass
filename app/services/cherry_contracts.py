"""Cherry Orchard: one character's item-exchange contracts (read through ESI).

Only item exchanges that hold blueprint copies and nothing else count; every other contract is
ignored. Each one that takes copies off the stock also writes a history line (kept three months).

The tracked character (Aldois) sells copies by personal contract, not through the corp. Posting
a contract takes the items out of the hangar, and an accepted contract keeps them gone, so
both come off the pasted stock. A contract issued before a container was last pasted is
already reflected in that paste and is not deducted twice.
"""
from __future__ import annotations

import logging

from datetime import timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.esi import client as esi
from app.models import (Character, CherryBox, CherryContract, CherryContractItem, CherryHistory,
                        CherryItem, EntityName, EsiToken, Setting)
from app.esi.sso import CONTRACT_CHAR_SCOPES

log = logging.getLogger(__name__)

CHAR_KEY = "cherry:contract_char"
STATUS_KEY = "cherry:contract_status"
IGNORED_KEY = "cherry:contracts_undone"   # contracts whose deduction was undone by hand
SINCE_KEY = "cherry:contracts_since"      # only contracts issued after this count: nothing is subtracted retroactively
COUNTED = ("outstanding", "in_progress", "finished", "finished_issuer", "finished_contractor")
LABEL = {"outstanding": "posted", "in_progress": "posted", "finished": "accepted",
         "finished_issuer": "accepted", "finished_contractor": "accepted"}


def tracked(db: Session) -> Character | None:
    from app.services import memo
    raw = memo.setting(db, CHAR_KEY)
    if raw and raw.isdigit():
        return db.get(Character, int(raw))
    for c in db.scalars(select(Character).order_by(Character.name)):      # default: Aldois
        if "aldois" in c.name.lower():
            return c
    return None


def has_scope(db: Session, char: Character | None) -> bool:
    tok = db.get(EsiToken, char.character_id) if char else None
    return bool(tok and tok.is_valid and set(CONTRACT_CHAR_SCOPES) <= tok.scope_set)


def choose(db: Session, character_id: int) -> None:
    cur = db.get(Setting, CHAR_KEY)
    if cur is None or cur.value != str(int(character_id)):
        db.merge(Setting(key=SINCE_KEY, value=utcnow().isoformat()))      # a different seller starts a clean slate
    db.merge(Setting(key=CHAR_KEY, value=str(int(character_id))))


def since(db: Session):
    """When monitoring began (set the first time contracts are read). Earlier contracts are ignored."""
    from datetime import datetime
    row = db.get(Setting, SINCE_KEY)
    if row is None or not row.value:
        db.merge(Setting(key=SINCE_KEY, value=utcnow().isoformat()))
        db.commit()
        return since(db)
    return datetime.fromisoformat(row.value).replace(tzinfo=None)


def noted(c: CherryContract) -> bool:
    """A contract whose description is just "bpc" counts as copies even if ESI doesn't flag them."""
    return (c.title or "").strip().lower() == "bpc"


def undone(db: Session) -> set[int]:
    import json
    row = db.get(Setting, IGNORED_KEY)
    try:
        return {int(x) for x in json.loads(row.value)} if row and row.value else set()
    except ValueError:
        return set()


def _save_undone(db: Session, ids: set[int]) -> None:
    import json
    db.merge(Setting(key=IGNORED_KEY, value=json.dumps(sorted(ids))))


def undo(db: Session, contract_id: int) -> None:
    """Take a contract's effect back out: its copies return to the stock and its history lines go."""
    _save_undone(db, undone(db) | {int(contract_id)})
    db.execute(delete(CherryHistory).where(CherryHistory.contract_id == int(contract_id)))


def redo(db: Session, contract_id: int) -> None:
    """Count an undone contract again (its history line is written afresh)."""
    _save_undone(db, undone(db) - {int(contract_id)})
    c = db.get(CherryContract, int(contract_id))
    if c is not None:
        c.logged = False
        c.returned = False


def _n(d):
    return d.replace(tzinfo=None) if d is not None and d.tzinfo else d


_relevance_seen: list = [None]        # the contracts as they were at the last full pass


def forget_relevance() -> None:
    _relevance_seen[0] = None


def refresh_relevance(db: Session, force: bool = False) -> None:
    """A contract counts only when everything in it is a blueprint copy: really a blueprint in the
    SDE (a stack of ships is never one), and flagged as a copy by ESI or not flagged at all.

    Every page that shows stock asks for this, several times over. The answer only changes when
    contracts or their items do, so the pass is skipped while they are as they were last time;
    the sync always does it in full (force)."""
    from sqlalchemy import func

    from app.models.manufacturing import SdeType
    from app.services.cherry import type_names
    mark = (db.execute(select(func.count(CherryContract.contract_id), func.max(CherryContract.contract_id))).one(),
            db.execute(select(func.count(CherryContractItem.id), func.max(CherryContractItem.id))).one(),
            db.scalar(select(func.count(SdeType.type_id))))
    mark = tuple(tuple(m) if not isinstance(m, int) and m is not None else m for m in mark)
    if not force and mark == _relevance_seen[0]:
        return
    rows = list(db.scalars(select(CherryContract)))
    if not rows:
        _relevance_seen[0] = mark
        return
    names = type_names(db, {i.type_id for c in rows for i in c.items})
    for c in rows:
        if noted(c):                      # the safeguard: "bpc" typed in the description says these are copies
            for i in c.items:
                i.kind = "bpc"
            ok = bool(c.items)
            if c.relevant != ok:
                c.relevant = ok
            continue
        for i in c.items:
            # ESI's contract items carry no copy flag for these (every one of Aldois's hand-outs
            # arrived as a plain item), so a blueprint with no flag at all is taken as a copy:
            # copies are what the library hands out. One ESI did flag as an original stays one.
            if i.kind == "item" and str(names.get(i.type_id, "")).endswith("Blueprint"):
                i.kind = "bpc"
        ok = bool(c.items) and all(i.kind == "bpc" and str(names.get(i.type_id, "")).endswith("Blueprint") for i in c.items)
        if c.relevant != ok:
            c.relevant = ok
    db.flush()
    _relevance_seen[0] = mark


def status(db: Session) -> str:
    row = db.get(Setting, STATUS_KEY)
    return row.value if row else ""


def _say(db: Session, msg: str) -> None:
    db.merge(Setting(key=STATUS_KEY, value=f"{utcnow().isoformat(timespec='minutes')}|{msg}"))
    db.commit()


HISTORY_DAYS = 92


def _names(db: Session, ids) -> dict[int, str]:
    ids = {i for i in ids if i}
    return {e.entity_id: e.name for e in db.scalars(select(EntityName).where(EntityName.entity_id.in_(ids)))} if ids else {}


def _to(c: CherryContract, names: dict[int, str]) -> str:
    who = c.acceptor_id or c.assignee_id
    if who:
        return names.get(who, str(who))
    return "Anyone" if c.availability == "public" else "—"


def contracts(db: Session) -> list[dict]:
    from app.services.cherry import type_names
    refresh_relevance(db)
    rows = list(db.scalars(select(CherryContract).where(CherryContract.relevant.is_(True), CherryContract.date_issued >= since(db))
                           .order_by(CherryContract.date_issued.desc())))
    names = type_names(db, {i.type_id for c in rows for i in c.items})
    who = _names(db, {x for c in rows for x in (c.acceptor_id, c.assignee_id)})
    out = []
    gone = undone(db)
    for c in rows:
        lines = [f"{i.quantity}× {_nice(names.get(i.type_id, i.type_id))}" for i in c.items]
        out.append({"id": c.contract_id, "status": "undone" if c.contract_id in gone else LABEL.get(c.status, c.status), "raw": "undone" if c.contract_id in gone else c.status,
                    "counted": c.status in COUNTED and c.contract_id not in gone, "issued": c.date_issued, "price": c.price,
                    "summary": ", ".join(lines[:3]) + (f" +{len(lines) - 3} more" if len(lines) > 3 else ""),
                    "units": sum(i.quantity for i in c.items), "to": _to(c, who), "title": c.title})
    return out


def _nice(name) -> str:
    return str(name).removesuffix(" Blueprint")


def detail(db: Session, contract_id: int) -> dict | None:
    from app.services.cherry import type_names
    refresh_relevance(db)
    c = db.get(CherryContract, contract_id)
    if c is None or not c.relevant or _n(c.date_issued) < since(db):
        return None
    names = type_names(db, {i.type_id for i in c.items})
    who = _names(db, {c.acceptor_id, c.assignee_id})
    return {"id": c.contract_id, "status": LABEL.get(c.status, c.status), "raw": c.status, "price": c.price,
            "issued": c.date_issued, "accepted": c.date_completed, "title": c.title,
            "to": _to(c, who), "went": "Accepted by" if c.acceptor_id else ("Offered to" if c.assignee_id else "Open to"),
            "items": _merged(c.items, names),
            "counted": c.status in COUNTED and c.contract_id not in undone(db), "undone": c.contract_id in undone(db),
            "can_undo": c.status in COUNTED}


def _merged(items, names: dict) -> list[tuple]:
    """A contract's items as [(name, copies, type id)], one line per blueprint: EVE lists every
    copy as its own item, and thirty lines of one copy each read as nothing."""
    total: dict[int, int] = {}
    for i in items:
        total[i.type_id] = total.get(i.type_id, 0) + int(i.quantity or 0)
    return sorted(((_nice(names.get(t, t)), q, t) for t, q in total.items()), key=lambda x: str(x[0]))


def deductions(db: Session) -> dict[tuple[int, str], int]:
    """{(type, kind): units} to take off the pasted stock (posted or accepted, newer than the paste)."""
    refresh_relevance(db)
    as_of = _as_of(db)
    start = since(db)
    out: dict[tuple[int, str], int] = {}
    for tid, kind, qty, issued in db.execute(
            select(CherryContractItem.type_id, CherryContractItem.kind, CherryContractItem.quantity,
                   CherryContract.date_issued)
            .join(CherryContract, CherryContract.contract_id == CherryContractItem.contract_id)
            .where(CherryContract.status.in_(COUNTED), CherryContract.relevant.is_(True), CherryContract.date_issued >= start,
                   CherryContract.contract_id.notin_(undone(db) or {0}))):
        if tid in as_of and issued > as_of[tid]:
            out[(tid, kind)] = out.get((tid, kind), 0) + qty
    return out


def _as_of(db: Session) -> dict[int, object]:
    as_of: dict[int, object] = {}
    for tid, at in db.execute(select(CherryItem.type_id, CherryBox.pasted_at)
                              .join(CherryBox, CherryBox.id == CherryItem.box_id).where(CherryBox.excluded.is_(False))):
        if at is not None and (tid not in as_of or at > as_of[tid]):
            as_of[tid] = at
    return as_of


def history(db: Session) -> list[dict]:
    from app.services.cherry import type_names
    cutoff = utcnow() - timedelta(days=HISTORY_DAYS)
    rows = list(db.scalars(select(CherryHistory).where(CherryHistory.at >= cutoff).order_by(CherryHistory.at.desc(), CherryHistory.id.desc())))
    names = type_names(db, {r.type_id for r in rows})
    return [{"at": r.at, "contract": r.contract_id, "name": _nice(names.get(r.type_id, r.type_id)),
             "delta": r.delta, "before": r.before, "after": r.after} for r in rows]


def history_by_contract(db: Session, contract_id: int | None = None) -> list[dict]:
    """The history as the page shows it: one entry per contract (a return is its own entry),
    newest first, with who it went to. [{contract, at, delta, returned, to, by, order,
    lines: [{type_id, name, delta, before, after}]}]. `to` is who it was made out to (a character
    or a corporation), `by` who accepted it when that is someone else, `order` the Orchard order
    it filled ({id, name, contract_to})."""
    from app.models import OrchardOrder
    from app.services.cherry import type_names
    cutoff = utcnow() - timedelta(days=HISTORY_DAYS)
    q = select(CherryHistory).where(CherryHistory.at >= cutoff)
    if contract_id is not None:
        q = q.where(CherryHistory.contract_id == contract_id)
    rows = list(db.scalars(q.order_by(CherryHistory.at.desc(), CherryHistory.id.desc())))
    names = type_names(db, {r.type_id for r in rows})
    cs = {c.contract_id: c for c in db.scalars(select(CherryContract).where(CherryContract.contract_id.in_({r.contract_id for r in rows} or {0})))}
    who = _names(db, {x for c in cs.values() for x in (c.acceptor_id, c.assignee_id)})
    orders = {o.contract_id: o for o in db.scalars(select(OrchardOrder).where(OrchardOrder.contract_id.in_(set(cs) or {0})))}
    out: dict[tuple, dict] = {}
    for r in rows:
        key = (r.contract_id, r.delta > 0)
        g = out.get(key)
        if g is None:
            c, o = cs.get(r.contract_id), orders.get(r.contract_id)
            to = who.get(c.assignee_id) if c is not None and c.assignee_id else None
            by = who.get(c.acceptor_id) if c is not None and c.acceptor_id else None
            g = out[key] = {"contract": r.contract_id, "at": r.at, "delta": 0, "returned": r.delta > 0,
                            "to": to or by or ("Anyone" if c is not None and c.availability == "public" else "—"),
                            "by": by if by and to and by != to else None,
                            "status": LABEL.get(c.status, c.status) if c is not None else "",
                            "order": {"id": o.id, "name": o.name, "contract_to": o.contract_to} if o is not None else None,
                            "who": o.name if o is not None else "",          # who asked for it, when an order did
                            "lines": []}
        g["delta"] += r.delta
        g["lines"].append({"type_id": r.type_id, "name": _nice(names.get(r.type_id, r.type_id)), "delta": r.delta,
                           "before": r.before, "after": r.after})
    for g in out.values():                                   # the same blueprint twice in a contract: one line
        merged: dict[int, dict] = {}
        for ln in reversed(g["lines"]):                      # oldest first, so before/after run in order
            m = merged.get(ln["type_id"])
            if m is None:
                merged[ln["type_id"]] = dict(ln)
            else:
                m["delta"] += ln["delta"]
                m["after"] = ln["after"]
        g["lines"] = sorted(merged.values(), key=lambda x: x["name"])
    return list(out.values())


def record_history(db: Session) -> int:
    """Write a line for each contract that has newly taken copies off the stock (or given them back),
    with the total before and after. Contracts older than a container's last paste are already in
    that paste, so they get no line."""
    now = utcnow()
    db.execute(delete(CherryHistory).where(CherryHistory.at < now - timedelta(days=HISTORY_DAYS)))
    as_of = _as_of(db)
    pasted: dict[int, int] = {}
    for tid, qty in db.execute(select(CherryItem.type_id, CherryItem.quantity).join(CherryBox, CherryBox.id == CherryItem.box_id)
                               .where(CherryItem.kind == "bpc", CherryBox.excluded.is_(False))):
        pasted[tid] = pasted.get(tid, 0) + qty
    refresh_relevance(db, force=True)
    rows = list(db.scalars(select(CherryContract).where(CherryContract.relevant.is_(True), CherryContract.date_issued >= since(db),
                                                        CherryContract.contract_id.notin_(undone(db) or {0}))
                           .order_by(CherryContract.date_issued)))
    running = dict(pasted)
    for c in rows:                       # what's already been counted before the new ones
        if c.logged and c.status in COUNTED and not c.returned:
            for i in c.items:
                if i.type_id in as_of and c.date_issued > as_of[i.type_id]:
                    running[i.type_id] = max(0, running.get(i.type_id, 0) - i.quantity)
    for c in rows:                       # copies about to come back were still out until now
        if c.logged and c.status not in COUNTED and not c.returned:
            for i in c.items:
                if i.type_id in as_of and c.date_issued > as_of[i.type_id]:
                    running[i.type_id] = max(0, running.get(i.type_id, 0) - i.quantity)
    n = 0
    for c in rows:
        if not c.logged:
            c.logged = True
            if c.status in COUNTED:
                for i in c.items:
                    if i.type_id in as_of and c.date_issued > as_of[i.type_id]:
                        b = running.get(i.type_id, 0)
                        a = max(0, b - i.quantity)
                        running[i.type_id] = a
                        db.add(CherryHistory(at=c.date_issued, contract_id=c.contract_id, type_id=i.type_id,
                                             delta=-i.quantity, before=b, after=a))
                        n += 1
            else:
                c.returned = True        # never took anything off the stock
        elif c.status not in COUNTED and not c.returned:
            c.returned = True            # cancelled, expired or rejected: the copies are back
            for i in c.items:
                if i.type_id in as_of and c.date_issued > as_of[i.type_id]:
                    b = running.get(i.type_id, 0)
                    running[i.type_id] = b + i.quantity
                    db.add(CherryHistory(at=now, contract_id=c.contract_id, type_id=i.type_id,
                                         delta=i.quantity, before=b, after=b + i.quantity))
                    n += 1
    return n


def _kind(it: dict) -> str:
    """bpc / bpo / item from an ESI contract item. A copy is flagged `is_blueprint_copy`, and ESI's
    raw_quantity is -2 for a copy (-1 is an original); either marks it, so a missing field can't hide one."""
    if it.get("is_blueprint_copy") or it.get("raw_quantity") == -2:
        return "bpc"
    if "is_blueprint_copy" in it:
        return "bpo"
    return "item"


def _bpc_only(c: CherryContract) -> bool:
    return bool(c.items) and all(i.kind == "bpc" for i in c.items)


async def _from_corp() -> int:
    """Contracts the tracked character made to your corporation (copies handed to yourself,
    say) are also in the corp's own contract list: take them from there, reading their items
    with the corp's login, so they count even without the character's contracts allowed."""
    from app.models import Contract
    from app.services import bulk, corps
    with session_scope() as db:
        char, home = tracked(db), corps.home_corp(db)
        if char is None or home is None or not home.sync_character_id:
            return 0
        start = since(db)
        known = set(db.scalars(select(CherryContract.contract_id)))
        rows = [c for c in db.scalars(select(Contract).where(
            Contract.corporation_id == home.corporation_id, Contract.type == "item_exchange",
            Contract.issuer_id == char.character_id)) if c.contract_id not in known and _n(c.date_issued) >= start]
        if not rows:
            return 0
        need = [c.contract_id for c in rows if not c.items]
        corp_id, who = home.corporation_id, home.sync_character_id
        try:
            token = await esi.access_token(db, who) if need else None
            db.commit()
        except (esi.EsiError, esi.NoValidToken):
            token = None
    fetched: dict[int, list[dict]] = {}
    for cid in need if token else []:
        try:
            fetched[cid] = await esi.get(f"/corporations/{corp_id}/contracts/{cid}/items", token=token) or []
        except esi.EsiError as e:
            log.info("Cherry: corp contract %s items unavailable: %s", cid, e)
    n = 0
    with session_scope() as db:
        for cid, items in fetched.items():
            bulk.store_items(db, cid, items)
        db.flush()
        for c in db.scalars(select(Contract).where(Contract.contract_id.in_([r.contract_id for r in rows]))):
            if not c.items or db.get(CherryContract, c.contract_id) is not None:
                continue
            row = CherryContract(contract_id=c.contract_id, date_issued=c.date_issued, status=c.status or "outstanding",
                                 title=(c.title or "")[:200], price=float(c.price_isk or 0), acceptor_id=c.acceptor_id,
                                 assignee_id=c.assignee_id, availability="corporation", date_completed=c.date_completed)
            row.items = [CherryContractItem(type_id=i.type_id, quantity=i.quantity, kind="bpc" if i.is_bpc else "item")
                         for i in c.items if i.is_included]
            row.relevant = _bpc_only(row)
            db.add(row)
            n += 1
        for row in db.scalars(select(CherryContract).where(CherryContract.availability == "corporation")):
            c = db.get(Contract, row.contract_id)                   # keep the status up to date
            if c is not None:
                row.status, row.acceptor_id, row.date_completed = c.status or row.status, c.acceptor_id, c.date_completed
        db.commit()
    return n


def _fill_orders(db: Session) -> None:
    """A contract matching a corp mate's order fills it. Run on every sync, whichever list the
    contract came in through; never stops the stock sync."""
    try:
        from app.services import orchard
        orchard.auto_fill(db)
    except Exception as e:  # noqa: BLE001
        log.info("Orchard auto-fill skipped: %s", e)


async def sync_contracts() -> None:
    from app.esi import resolver
    from app.models import SyncState
    try:
        from app.services import orchard
        await orchard.settle_names()
    except Exception as e:  # noqa: BLE001 — asked again at the next sync
        log.info("Orchard names skipped: %s", e)
    try:
        await _from_corp()
    except Exception as e:  # noqa: BLE001 — the personal list below still counts
        log.warning("Cherry: corp contracts skipped: %s: %s", type(e).__name__, e)
    with session_scope() as db:
        char = tracked(db)
        if char is None or not has_scope(db, char):
            n = record_history(db)
            _fill_orders(db)
            if char is not None:
                _say(db, f"{char.name}'s own contracts aren't allowed yet: only ones to the corporation count"
                         + (f" · {n} stock changes logged" if n else ""))
            db.commit()
            return
        cid = char.character_id
        try:
            token = await esi.access_token(db, cid)
            res = await esi.get_cached_paged(db, f"cherry:contracts:{cid}", f"/characters/{cid}/contracts", token=token)
            if res.not_modified:
                # His own list hasn't changed, but a contract taken from the corp's list just now
                # (or one whose status moved there) still has to reach the history.
                n = record_history(db)
                refresh_relevance(db)
                _fill_orders(db)
                if n:
                    shown = sum(1 for c in db.scalars(select(CherryContract)) if c.relevant and _n(c.date_issued) >= since(db))
                    _say(db, f"{shown} blueprint-copy contracts read, {n} stock changes logged")
                db.commit()
                return
            # Hold the "nothing changed" marker back until the contracts are stored: if a lookup
            # below fails, the next run reads the list again instead of seeing "not modified"
            # (and leaving the new contract's copies on the stock count).
            state = db.get(SyncState, f"cherry:contracts:{cid}")
            etag, expires = state.etag, state.expires_at
            state.etag, state.expires_at = None, None
            retry = False
            start = since(db).replace(tzinfo=timezone.utc)
            mine = [c for c in res.data if c.get("type") == "item_exchange" and c.get("issuer_id") == cid
                    and _dt(c["date_issued"]) >= start]
            known = {c.contract_id: c for c in db.scalars(select(CherryContract))}
            fresh = {}
            for c in mine:
                row = known.get(c["contract_id"])
                if row is not None and (row.items or c.get("status") not in COUNTED):
                    continue                      # items never change once read; one whose read failed is
                                                  # asked again while it still counts against the stock
                try:
                    fresh[c["contract_id"]] = await esi.get(
                        f"/characters/{cid}/contracts/{c['contract_id']}/items/", token=token)
                except esi.EsiError as e:
                    log.info("Cherry contract %s items unavailable: %s", c["contract_id"], e)
                    fresh[c["contract_id"]] = None
                    retry = retry or e.status not in (403, 404)       # gone for good is not worth asking again
            await resolver.resolve_names(db, {x for c in mine for x in (c.get("acceptor_id"), c.get("assignee_id")) if x})
        except esi.NoValidToken:
            return _say(db, f"{char.name} needs to be linked again.")
        except esi.EsiError as e:
            return _say(db, f"ESI error: {e}")
        for c in mine:
            row = known.get(c["contract_id"])
            if row is None:
                row = CherryContract(contract_id=c["contract_id"], date_issued=_dt(c["date_issued"]))
                db.add(row)
            items = fresh.get(c["contract_id"])
            if row.items:
                row.relevant = _bpc_only(row)
            if items is not None and not row.items:
                for it in items:
                    if not it.get("is_included", True):
                        continue
                    row.items.append(CherryContractItem(type_id=it["type_id"], quantity=it.get("quantity", 1),
                                                        kind=_kind(it)))
                row.relevant = _bpc_only(row)
            row.status = c.get("status", "outstanding")
            row.title = (c.get("title") or "")[:200]
            row.price = float(c.get("price") or 0)
            row.acceptor_id = c.get("acceptor_id") or None
            row.assignee_id = c.get("assignee_id") or None
            row.availability = c.get("availability", "")
            row.date_completed = _dt(c["date_completed"]) if c.get("date_completed") else None
        db.flush()
        if not retry:
            state = db.get(SyncState, f"cherry:contracts:{cid}")
            state.etag, state.expires_at = etag, expires
        n = record_history(db)
        refresh_relevance(db)
        _fill_orders(db)
        shown = sum(1 for c in db.scalars(select(CherryContract)) if c.relevant and _n(c.date_issued) >= since(db))
        _say(db, f"{shown} blueprint-copy contracts read" + (f", {n} stock changes logged" if n else ""))


def _dt(s: str):
    from datetime import datetime, timezone
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
