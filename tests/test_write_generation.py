"""app.db.write_generation(): the count of committed writes that kept results rest on."""
from sqlalchemy import text

from app import db as d
from app.models import MarketPrice
from tests.test_db_locking import seeded  # noqa: F401 (fixture)


def test_only_commits_that_changed_something_move_the_count(seeded):  # noqa: F811
    from app.db import utcnow
    g = d.write_generation()
    seeded.execute(text("select 1")).all()
    seeded.commit()
    assert d.write_generation() == g                          # reading is not writing
    seeded.add(MarketPrice(type_id=990001, jita_buy=1.0, jita_sell=2.0, source="fuzzwork", updated_at=utcnow()))
    assert d.has_unsaved_writes(seeded)                       # not flushed yet
    seeded.flush()
    assert d.has_unsaved_writes(seeded) and d.write_generation() == g      # written, not committed
    seeded.commit()
    assert not d.has_unsaved_writes(seeded) and d.write_generation() == g + 1
    seeded.get(MarketPrice, 990001).jita_buy = 3.0
    seeded.rollback()
    assert d.write_generation() == g + 1                      # rolled back: nothing changed
    seeded.execute(text("update market_prices set jita_buy = 5 where type_id = -1"))
    seeded.execute(text("delete from market_prices where type_id = -1"))
    seeded.commit()
    assert d.write_generation() == g + 1                      # hit no row: nothing changed
    seeded.execute(text("update market_prices set jita_buy = 5 where type_id = 990001"))
    seeded.commit()
    assert d.write_generation() == g + 2                      # plain SQL counts like the ORM
    seeded.execute(text("delete from mfg_tasks"))
    seeded.execute(text("update mfg_tasks set title = 'x'"))
    seeded.commit()
    assert d.write_generation() == g + 2                      # the to-do list is not something results rest on


def test_what_counts_as_a_write():
    for s in ("INSERT INTO t VALUES (1)", " update t set a=1", "DELETE FROM t", "REPLACE INTO t VALUES (1)",
              "CREATE TABLE t (a)", "DROP TABLE t", "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x"):
        assert d._is_write(s), s
    for s in ("SELECT 1", "  select * from t", "PRAGMA journal_mode=WAL", "BEGIN", "SAVEPOINT a", "RELEASE a",
              "WITH x AS (SELECT 1) SELECT * FROM x", "EXPLAIN SELECT 1"):
        assert not d._is_write(s), s
    assert d._TARGET.match('INSERT INTO "mfg_tasks" (a) VALUES (1)').group(1) == "mfg_tasks"
    assert d._TARGET.match("INSERT OR REPLACE INTO market_prices VALUES (1)").group(1) == "market_prices"
    assert d._TARGET.match("DELETE FROM mfg_tasks WHERE id = 1").group(1) == "mfg_tasks"
