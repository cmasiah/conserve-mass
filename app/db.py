"""Database engine/session. SQLite in WAL mode, stored in /config.

Locking rules (why "database is locked" used to happen, and how it's prevented)
-----------------------------------------------------------------------------
SQLite allows one writer at a time. A session takes the write lock at its first
INSERT/UPDATE/DELETE and keeps it until commit. Everything async here (web handlers,
scheduled syncs, the Discord bot) shares ONE event loop, and SQLite calls block that
loop while they wait for the lock. So if a sync wrote something and then awaited ESI,
any other coroutine that tried to write froze the loop waiting for a lock the sync
could never release (it needed the loop to finish) -> "database is locked" -> 500.

The rule: never hold a write transaction across a network wait.
  * release_write_lock() commits the current task's pending write transaction. The
    ESI/SSO clients and the Discord sender call it before every request, so the rule
    holds even for code that forgets.
  * Code that must be all-or-nothing does its network calls first and its writes after,
    with no awaits in between (contract sync, the login callback).
  * Leftover contention (a short busy moment) is retried by with_retry(), and the web
    UI shows a friendly "busy, try again" page instead of a bare 500.
"""
import asyncio
import logging
import contextlib
import contextvars
import re
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import TypeVar

from sqlalchemy import DateTime, TypeDecorator, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


class UTCDateTime(TypeDecorator):
    """Stores naive UTC in SQLite, always returns timezone-aware UTC datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


log = logging.getLogger(__name__)
T = TypeVar("T")

BUSY_TIMEOUT_S = 8
# Connections kept open, no ceiling on extra ones, and a wait that could only ever be a bug
# kept short (see _make_engine).
POOL = {"pool_size": 10, "max_overflow": -1, "pool_timeout": 5}


def _make_engine(url: str):
    # timeout = how long a statement waits for another writer before giving up. Writes are
    # kept short (see module docstring), so a long wait means something is wrong; better
    # to fail, show "busy, try again" and retry than to freeze the app for 30s.
    # The pool must never run dry. A page holds one connection for its own session and takes
    # a second for the side menu's counts, and every scheduled job works on the event loop: with
    # the default limit (15 at once) a burst of page loads left each request holding one
    # connection and waiting for another that could never come, and the jobs then waited for
    # one ON the event loop, 30 seconds at a time, which froze the whole app until a restart.
    # SQLite connections are cheap and its own lock already orders the writers, so the pool
    # keeps a few open and hands out as many more as are asked for (closed again on return).
    engine = create_engine(url, connect_args={"check_same_thread": False,
                                              "timeout": BUSY_TIMEOUT_S},
                           **({} if ":memory:" in url else POOL))

    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_S * 1000)}")
            cur.close()

    return engine


engine = _make_engine(get_settings().database_url)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


# ------------------------------------------------------------------ write-lock guard

# Sessions that have touched the database, with the task (or thread) using them.
_live: "weakref.WeakSet[Session]" = weakref.WeakSet()


def _owner() -> object:
    """The asyncio task running right now, else the current thread."""
    try:
        task = asyncio.current_task()
    except RuntimeError:  # no running loop in this thread
        task = None
    return ("task", id(task)) if task is not None else ("thread", threading.get_ident())


@event.listens_for(Session, "after_begin")
def _track_session(session: Session, _transaction, _connection) -> None:
    session.info["owner"] = _owner()
    _live.add(session)


def holds_write_lock(session: Session) -> bool:
    """True if this session has an open SQLite write transaction.

    Python's sqlite3 only issues BEGIN right before a write, so an open DB-API
    transaction means this session holds (or is queued for) the write lock."""
    if not session.in_transaction():
        return False
    dbapi = session.connection().connection.dbapi_connection
    return bool(getattr(dbapi, "in_transaction", False))


def take_write_lock(session: Session) -> None:
    """Take SQLite's write lock now, before this session reads what it is about to change.

    A read normally runs outside any transaction, so two requests can both read a row, both
    change their copy and both write: the second write silently drops the first one's change.
    With the lock taken first, the other writer waits (up to the busy timeout) and then reads
    what this one wrote. The lock is held until the session commits or rolls back, so call
    this only when a write follows at once, and never before a network wait."""
    if session.get_bind().dialect.name != "sqlite" or holds_write_lock(session):
        return
    session.connection().exec_driver_sql("BEGIN IMMEDIATE")


def release_write_lock(reason: str = "") -> int:
    """Commit any write transaction held by the current task before it waits on the network.

    Call this before an await that can take a while (HTTP, Discord). Sessions belonging to
    other tasks or threads are never touched. Returns how many sessions were committed."""
    me = _owner()
    committed = 0
    for session in list(_live):
        if session.info.get("owner") != me or not holds_write_lock(session):
            continue
        log.debug("Committing before network wait%s", f" ({reason})" if reason else "")
        session.commit()
        committed += 1
    return committed


# ------------------------------------------------------------------ busy handling

def is_locked_error(exc: BaseException) -> bool:
    """SQLite 'database is locked' / 'busy', whether raw or wrapped by SQLAlchemy."""
    orig = exc.orig if isinstance(exc, OperationalError) else exc
    if not isinstance(orig, sqlite3.OperationalError):
        return False
    msg = str(orig).lower()
    return "locked" in msg or "busy" in msg


def with_retry(fn: Callable[[], T], *, attempts: int = 3, delay: float = 0.5,
               what: str = "database write") -> T:
    """Run a self-contained DB unit of work (it opens and commits its own session),
    retrying a few times if SQLite is busy. Blocking: call it from a worker thread
    (run_in_threadpool / asyncio.to_thread), never directly on the event loop."""
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except OperationalError as e:
            if not is_locked_error(e) or attempt == attempts:
                raise
            log.warning("Database busy during %s; retrying (%d/%d)", what, attempt, attempts - 1)
            time.sleep(delay * attempt)
    raise AssertionError("unreachable")


# ---- A count of committed writes ---------------------------------------------------
# Results worked out from the database (a costed build) can be kept between requests as
# long as nothing was written since. Every commit that wrote something moves this number
# on, in any session or thread, ORM or plain SQL: the app is one process, so a kept result
# is good exactly while the number stands. (Other processes do not write this database.)
_write_gen = 0
_READS = ("SELECT", "PRAGMA", "EXPLAIN", "BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK", "COMMIT")
_WROTE = "cm_wrote"
# Tables that only record what the app worked out or did, which nothing kept between
# requests is worked out from. Writing them leaves the count alone. Keep this short: a
# table wrongly listed here means stale numbers, one wrongly left out only costs a recount.
#   mfg_tasks: the to-do list made from a costed build; the build page tidies it on every view.
_NOT_COUNTED = ("mfg_tasks",)
_TARGET = re.compile(r'^\s*(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+["`\[]?(\w+)', re.I)


# The same count, table by table: a kept result that knows which tables it was worked out
# from is good while THOSE stand, whatever else is written (a contract sync, a wallet line, a
# token refresh). A write whose table cannot be read off the statement counts for every table.
_table_gen: dict[str, int] = {}
_unknown_gen = 0
_TABLES = "cm_tables"


def write_generation(tables=None) -> int:
    """How many commits have written to the database since the app started; with `tables`,
    how many of them wrote to any of those tables (it only ever goes up, so an unchanged
    number means none of them changed)."""
    if tables is None or "*" in tables:            # "*": rests on something unknown, so on everything
        return _write_gen
    return _unknown_gen + sum(_table_gen.get(t, 0) for t in tables)


# Which tables a piece of work reads: with reads() as tables: ... collects the table names of
# every statement run inside it (in this thread), for write_generation(tables) later. Rows
# already loaded in the session are not asked for again, so the caller adds the tables it
# knows it rests on.
_reading: "contextvars.ContextVar[set | None]" = contextvars.ContextVar("cm_reading", default=None)
_FROM = re.compile(r'\b(?:FROM|JOIN)\s+["`\[]?(\w+)', re.I)
_sql_tables: dict[str, frozenset] = {}


@contextlib.contextmanager
def reads():
    outer, got = _reading.get(), set()
    token = _reading.set(got)
    try:
        yield got
    finally:
        _reading.reset(token)
        if outer is not None:
            outer |= got


def note_reads(tables) -> None:
    """Add tables to what the work in progress rests on, without a statement having read them:
    a kept result handed out instead of being worked out again brings the tables IT was read
    from, so whatever is built on top of it rests on them too."""
    got = _reading.get()
    if got is not None:
        got |= set(tables)


@event.listens_for(Engine, "before_cursor_execute")
def _note_read(conn, cursor, statement, _params, _context, _many) -> None:
    got = _reading.get()
    if got is None:
        return
    names = _sql_tables.get(statement)
    if names is None:
        names = frozenset(n.lower() for n in _FROM.findall(statement))
        if len(_sql_tables) < 4000:
            _sql_tables[statement] = names
    got |= names


def _is_write(statement: str) -> bool:
    head = statement.lstrip()[:12].upper()
    if head.startswith("WITH"):             # a CTE: a write only if it carries one
        up = statement.upper()
        return any(w in up for w in ("INSERT ", "UPDATE ", "DELETE ", "REPLACE "))
    return not head.startswith(_READS)


@event.listens_for(Engine, "after_cursor_execute")
def _note_write(conn, cursor, statement, _params, _context, _many) -> None:
    if not _is_write(statement):
        return
    # An UPDATE or DELETE that hit no row changed nothing. (Not asked of anything else: an
    # INSERT ... RETURNING reports no rows until they are read.)
    head = statement.lstrip()[:6].upper()
    if head in ("UPDATE", "DELETE") and cursor.rowcount == 0 and "RETURNING" not in statement.upper():
        return
    m = _TARGET.match(statement)
    if m and m.group(1).lower() in _NOT_COUNTED:
        return
    conn.info[_WROTE] = True
    conn.info.setdefault(_TABLES, set()).add(m.group(1).lower() if m else "*")


@event.listens_for(Engine, "commit")
def _count_write(conn) -> None:
    global _write_gen, _unknown_gen
    tables = conn.info.pop(_TABLES, ())
    if conn.info.pop(_WROTE, False):
        _write_gen += 1
        for t in tables:
            if t == "*":
                _unknown_gen += 1
            else:
                _table_gen[t] = _table_gen.get(t, 0) + 1


@event.listens_for(Engine, "rollback")
def _forget_write(conn) -> None:
    conn.info.pop(_WROTE, None)
    conn.info.pop(_TABLES, None)


def has_unsaved_writes(db: Session) -> bool:
    """True while this session holds changes nobody else can see yet: objects not flushed,
    or statements written but not committed. What it reads then differs from what the
    database holds for everyone else."""
    if db.new or db.dirty or db.deleted:
        return True
    return bool(db.in_transaction() and db.connection().info.get(_WROTE))


@contextmanager
def session_scope() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    """FastAPI dependency. Always asked for as Depends(get_db, scope="function"): the session
    is closed, and its connection handed back, as soon as the page is worked out and before the
    answer is sent. Left at FastAPI's default it stays open until the last byte has gone out,
    which holds a connection (and any write lock) for as long as the client takes to read."""
    session = SessionLocal()
    session.info["memo_on"] = True      # see app/services/memo.py
    try:
        yield session
    finally:
        session.close()
