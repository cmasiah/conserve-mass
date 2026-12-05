"""Cherry Repository: one character's item-exchange contracts (read through ESI).

The tracked character (Aldois) sells copies by personal contract, not through the corp. Posting
a contract takes the items out of the hangar, and an accepted contract keeps them gone, so
both come off the pasted stock. A contract issued before a container was last pasted is
already reflected in that paste and is not deducted twice.
"""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.esi import client as esi
from app.models import (Character, CherryBox, CherryContract, CherryContractItem, CherryItem,
                        EsiToken, Setting)
from app.esi.sso import CONTRACT_CHAR_SCOPES

log = logging.getLogger(__name__)

CHAR_KEY = "cherry:contract_char"
STATUS_KEY = "cherry:contract_status"
COUNTED = ("outstanding", "in_progress", "finished", "finished_issuer", "finished_contractor")
LABEL = {"outstanding": "posted", "in_progress": "posted", "finished": "accepted",
         "finished_issuer": "accepted", "finished_contractor": "accepted"}


def tracked(db: Session) -> Character | None:
    row = db.get(Setting, CHAR_KEY)
    if row and row.value.isdigit():
        return db.get(Character, int(row.value))
    for c in db.scalars(select(Character).order_by(Character.name)):      # default: Aldois
        if "aldois" in c.name.lower():
            return c
    return None


def has_scope(db: Session, char: Character | None) -> bool:
    tok = db.get(EsiToken, char.character_id) if char else None
    return bool(tok and tok.is_valid and set(CONTRACT_CHAR_SCOPES) <= tok.scope_set)


def choose(db: Session, character_id: int) -> None:
    db.merge(Setting(key=CHAR_KEY, value=str(int(character_id))))


def status(db: Session) -> str:
    row = db.get(Setting, STATUS_KEY)
    return row.value if row else ""


def _say(db: Session, msg: str) -> None:
    db.merge(Setting(key=STATUS_KEY, value=f"{utcnow().isoformat(timespec='minutes')}|{msg}"))
    db.commit()


def contracts(db: Session) -> list[dict]:
    from app.services.cherry import type_names
    rows = list(db.scalars(select(CherryContract).order_by(CherryContract.date_issued.desc())))
    names = type_names(db, {i.type_id for c in rows for i in c.items})
    out = []
    for c in rows:
        lines = [f"{i.quantity}× {names.get(i.type_id, i.type_id)}" for i in c.items]
        out.append({"id": c.contract_id, "status": LABEL.get(c.status, c.status), "raw": c.status,
                    "counted": c.status in COUNTED, "issued": c.date_issued, "price": c.price,
                    "items": ", ".join(lines[:4]) + (f" +{len(lines) - 4} more" if len(lines) > 4 else ""),
                    "units": sum(i.quantity for i in c.items), "title": c.title})
    return out


def deductions(db: Session) -> dict[tuple[int, str], int]:
    """{(type, kind): units} to take off the pasted stock (posted or accepted, newer than the paste)."""
    as_of: dict[int, object] = {}
    for tid, at in db.execute(select(CherryItem.type_id, CherryBox.pasted_at)
                              .join(CherryBox, CherryBox.id == CherryItem.box_id)):
        if at is not None and (tid not in as_of or at > as_of[tid]):
            as_of[tid] = at
    out: dict[tuple[int, str], int] = {}
    for tid, kind, qty, issued in db.execute(
            select(CherryContractItem.type_id, CherryContractItem.kind, CherryContractItem.quantity,
                   CherryContract.date_issued)
            .join(CherryContract, CherryContract.contract_id == CherryContractItem.contract_id)
            .where(CherryContract.status.in_(COUNTED))):
        if tid in as_of and issued > as_of[tid]:
            out[(tid, kind)] = out.get((tid, kind), 0) + qty
    return out


async def sync_contracts() -> None:
    with session_scope() as db:
        char = tracked(db)
        if char is None or not has_scope(db, char):
            return
        cid = char.character_id
        try:
            token = await esi.access_token(db, cid)
            res = await esi.get_cached_paged(db, f"cherry:contracts:{cid}", f"/characters/{cid}/contracts", token=token)
            if res.not_modified:
                return
            mine = [c for c in res.data if c.get("type") == "item_exchange" and c.get("issuer_id") == cid]
            known = {c.contract_id: c for c in db.scalars(select(CherryContract))}
            fresh = {}
            for c in mine:
                if c["contract_id"] in known:
                    continue
                try:
                    fresh[c["contract_id"]] = await esi.get(
                        f"/characters/{cid}/contracts/{c['contract_id']}/items/", token=token)
                except esi.EsiError as e:
                    log.info("Cherry contract %s items unavailable: %s", c["contract_id"], e)
                    fresh[c["contract_id"]] = []
        except esi.NoValidToken:
            return _say(db, f"{char.name} needs to be linked again.")
        except esi.EsiError as e:
            return _say(db, f"ESI error: {e}")
        for c in mine:
            row = known.get(c["contract_id"])
            if row is None:
                row = CherryContract(contract_id=c["contract_id"], date_issued=_dt(c["date_issued"]))
                db.add(row)
                for it in fresh.get(c["contract_id"], []):
                    if not it.get("is_included", True):
                        continue
                    kind = "item"
                    if "is_blueprint_copy" in it:
                        kind = "bpc" if it.get("is_blueprint_copy") else "bpo"
                    row.items.append(CherryContractItem(type_id=it["type_id"], quantity=it.get("quantity", 1), kind=kind))
            row.status = c.get("status", "outstanding")
            row.title = (c.get("title") or "")[:200]
            row.price = float(c.get("price") or 0)
            row.date_completed = _dt(c["date_completed"]) if c.get("date_completed") else None
        _say(db, f"ok|{len(mine)} contracts read")


def _dt(s: str):
    from datetime import datetime, timezone
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
