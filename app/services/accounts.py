"""Accounts: one per person. The first character to log in is that account's main; characters
linked afterwards join it. The main can be changed, the account (and what is saved under it)
stays the same."""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.models import Account, Character


def new_id() -> str:
    return str(uuid.uuid4())


def ensure(db: Session, character_id: int) -> str:
    """The account this character belongs to; a character with none starts one (and is its main)."""
    ch = db.get(Character, character_id)
    if ch is None:
        return ""
    if ch.account_id and db.get(Account, ch.account_id):
        return ch.account_id
    acc = Account(id=new_id(), main_character_id=character_id)
    db.add(acc)
    ch.account_id = acc.id
    db.flush()
    return acc.id


def join(db: Session, account_id: str, character_id: int) -> bool:
    """Link a character to an account. A character that already belongs to another one stays there."""
    ch = db.get(Character, character_id)
    if ch is None:
        return False
    if ch.account_id and ch.account_id != account_id and db.get(Account, ch.account_id):
        return False
    ch.account_id = account_id
    return True


def main_of(db: Session, account_id: str) -> int | None:
    acc = db.get(Account, account_id) if account_id else None
    return acc.main_character_id if acc else None


def set_main(db: Session, account_id: str, character_id: int) -> bool:
    ch = db.get(Character, character_id)
    acc = db.get(Account, account_id)
    if ch is None or acc is None or ch.account_id != account_id:
        return False
    acc.main_character_id = character_id
    return True
