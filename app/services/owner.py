"""Whose build is on screen: the account of whoever is logged in (any of its characters).
Set once per request."""
from __future__ import annotations

from contextvars import ContextVar

_OWNER: ContextVar[str] = ContextVar("mfg_owner", default="")
_claimed = False


def current() -> str:
    return _OWNER.get()


def bind(account_id: str) -> None:
    _OWNER.set(account_id or "")


def claim_legacy(db, account_id: str) -> None:
    """Builds and tasks saved before accounts existed go to the first account that opens
    Manufacturing afterwards (once per start)."""
    global _claimed
    if _claimed or not account_id:
        return
    from sqlalchemy import update
    from app.models import MfgProject, MfgTask
    db.execute(update(MfgProject).where(MfgProject.owner_id == "").values(owner_id=account_id))
    db.execute(update(MfgTask).where(MfgTask.owner_id == "", MfgTask.project != "").values(owner_id=account_id))
    db.commit()
    _claimed = True
