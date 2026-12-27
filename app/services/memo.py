"""A per-session memo for lookups a page repeats many times (settings, cost indices,
hub systems, structures). It lives on the session, so it only lasts for one request, and it
is emptied whenever the session writes, commits or rolls back. While the session has
changes that aren't flushed yet it is bypassed, so a read never skips what a normal query
(which flushes first) would have seen. It only runs on sessions that opt in with enable(),
which the per-request session does; any other session just reads the database."""
from __future__ import annotations

from typing import Callable, TypeVar

from sqlalchemy import event
from sqlalchemy.orm import Session

T = TypeVar("T")
_KEY = "memo"


def _clear(session: Session, *_a) -> None:
    session.info.pop(_KEY, None)


def _on_execute(state) -> None:
    if not state.is_select:
        _clear(state.session)


event.listen(Session, "after_flush", _clear)
event.listen(Session, "after_transaction_end", _clear)
event.listen(Session, "do_orm_execute", _on_execute)


def enable(session: Session) -> None:
    """Turn the memo on for a session that lives for one request."""
    session.info["memo_on"] = True


def setting(db: Session, key: str) -> str | None:
    """The text of one settings row, or None when there is no such row. Remembered for the
    request, a missing row included: the session's own cache only remembers rows that exist,
    so a helper asking for an unset key ran the same lookup every time it was called."""
    from app.models import Setting
    return remember(db, ("setting", key), lambda: (lambda row: row.value if row else None)(db.get(Setting, key)))


def forget(session: Session) -> None:
    """Drop what this session remembers (it is about to read something again on purpose)."""
    _clear(session)


def remember(db: Session, key, load: Callable[[], T]) -> T:
    """load() once per session (until it next writes); the result must not be mutated."""
    if not db.info.get("memo_on") or db.new or db.dirty or db.deleted:
        return load()
    store = db.info.setdefault(_KEY, {})
    if key not in store:
        store[key] = load()
    return store[key]
