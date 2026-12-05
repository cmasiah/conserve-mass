"""Whose build is on screen: the character logged in. Set once per request."""
from __future__ import annotations

from contextvars import ContextVar

_OWNER: ContextVar[int] = ContextVar("mfg_owner", default=0)
_claimed = False


def current() -> int:
    return _OWNER.get()


def bind(character_id: int) -> None:
    _OWNER.set(int(character_id or 0))


def claim_legacy(db, character_id: int) -> None:
    """Builds and tasks saved before owners existed go to the first person who opens
    Manufacturing afterwards (once per start)."""
    global _claimed
    if _claimed or not character_id:
        return
    from sqlalchemy import update
    from app.models import MfgProject, MfgTask
    db.execute(update(MfgProject).where(MfgProject.owner_id == 0).values(owner_id=character_id))
    db.execute(update(MfgTask).where(MfgTask.owner_id == 0, MfgTask.project != "").values(owner_id=character_id))
    db.commit()
    _claimed = True
