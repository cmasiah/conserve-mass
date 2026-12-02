"""The per-request memo: repeated reads cost one query, and it never serves stale data."""
from sqlalchemy import event

from app.db import SessionLocal, engine
from app.services import memo, mfg


def _count(db, fn):
    n = []
    def hit(*_a):
        n.append(1)
    event.listen(engine, "before_cursor_execute", hit)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", hit)
    return len(n)


def test_repeated_settings_reads_cost_one_query_and_a_save_shows_at_once(db):
    memo.enable(db)
    mfg.settings(db)
    assert _count(db, lambda: [mfg.settings(db) for _ in range(20)]) == 0
    mfg.save_settings(db, {"me": 7})
    assert mfg.settings(db)["me"] == 7          # unflushed change is visible
    db.commit()
    assert mfg.settings(db)["me"] == 7


def test_callers_may_change_what_settings_returns(db):
    memo.enable(db)
    mfg.settings(db)["me"] = 99
    assert mfg.settings(db)["me"] != 99


def test_a_plain_session_never_remembers(db):
    other = SessionLocal()
    mfg.settings(db)
    mfg.save_settings(other, {"me": 5})
    other.commit()
    other.close()
    assert mfg.settings(db)["me"] == 5
