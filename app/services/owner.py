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
    """Builds, tasks and builder picks saved before accounts existed go to the first account
    that opens Manufacturing afterwards (once per start). An unsaved build with no owner and
    nothing on it is left over from a background job and is removed; one with items goes to
    this account only if it has no unsaved build of its own. Empty extra unsaved builds of
    this account (from that same leftover) are removed too."""
    global _claimed
    if _claimed or not account_id:
        return
    import json
    from sqlalchemy import select, update
    from app.models import MfgProject, MfgTask

    def empty(p) -> bool:
        try:
            return not (json.loads(p.data or "{}") or {}).get("rows")
        except ValueError:
            return True
    db.execute(update(MfgProject).where(MfgProject.owner_id == "", MfgProject.is_draft.is_(False))
               .values(owner_id=account_id))
    mine = list(db.scalars(select(MfgProject).where(MfgProject.owner_id == account_id, MfgProject.is_draft.is_(True))
                           .order_by(MfgProject.updated_at.desc(), MfgProject.id.desc())))
    for p in db.scalars(select(MfgProject).where(MfgProject.owner_id == "", MfgProject.is_draft.is_(True))):
        if empty(p):
            db.delete(p)                                 # left by a background job: nothing on it
        elif not mine:
            p.owner_id = account_id
            mine.append(p)
    if len(mine) > 1:                                    # keep one: the newest with items, else the newest
        keep = next((p for p in mine if not empty(p)), mine[0])
        for p in mine:
            if p is not keep and empty(p):
                db.delete(p)
    db.execute(update(MfgTask).where(MfgTask.owner_id == "", MfgTask.project != "").values(owner_id=account_id))
    from app.services import mfg
    from app.services.jump import _get_json, _set_json
    stored = _get_json(db, mfg.SETTINGS_KEY, {})
    if stored.get("builder_picks"):
        by = dict(stored.get(mfg.PICKS_KEY) or {})
        by.setdefault(account_id, dict(stored["builder_picks"]))
        stored[mfg.PICKS_KEY] = by
        stored.pop("builder_picks", None)
        _set_json(db, mfg.SETTINGS_KEY, stored)
    db.commit()
    _claimed = True
