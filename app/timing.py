"""How long a page took and where the time went, sent with the answer as a Server-Timing
header. The browser's developer tools show it (Network, Timing); nothing in the app reads it.

One collector per request, reached through a context variable: the page's worker thread is
given a copy of the request's context, so its database calls and its named parts land on
the right collector. With no collector (background jobs, the two side sites) every call
here is a no-op.

    with timing.span("slots"):      # a named part; the same name adds up
        ...
    timing.note("costing", "kept")  # a word about a part, shown beside its name
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import event
from sqlalchemy.engine import Engine

_cur: ContextVar["Timing | None"] = ContextVar("page_timing", default=None)
_T0 = "cm_t0"


class Timing:
    __slots__ = ("start", "sql_n", "sql_ms", "spans", "notes")

    def __init__(self) -> None:
        self.start = time.perf_counter()
        self.sql_n = 0
        self.sql_ms = 0.0
        self.spans: dict[str, float] = {}
        self.notes: dict[str, str] = {}

    def header(self) -> str:
        """total;dur=41.2, db;dur=9.8;desc="64 statements", render;dur=12.0, …"""
        parts = [f"total;dur={(time.perf_counter() - self.start) * 1000:.1f}",
                 f'db;dur={self.sql_ms:.1f};desc="{self.sql_n} statements"']
        for name, ms in self.spans.items():
            word = self.notes.get(name)
            parts.append(f"{name};dur={ms:.1f}" + (f';desc="{word}"' if word else ""))
        parts += [f'{name};desc="{word}"' for name, word in self.notes.items() if name not in self.spans]
        return ", ".join(parts)


def begin():
    """Start timing this request. Returns (collector, token for end())."""
    t = Timing()
    return t, _cur.set(t)


def end(token) -> None:
    _cur.reset(token)


@contextmanager
def span(name: str):
    t = _cur.get()
    if t is None:
        yield
        return
    t0 = time.perf_counter()
    try:
        yield
    finally:
        t.spans[name] = t.spans.get(name, 0.0) + (time.perf_counter() - t0) * 1000


def laps():
    """lap = laps(), then lap("costing") after each part of a long function: the time since
    the last lap (or since laps()) is added to that name."""
    t = _cur.get()
    last = [time.perf_counter()]

    def lap(name: str) -> None:
        now = time.perf_counter()
        if t is not None:
            t.spans[name] = t.spans.get(name, 0.0) + (now - last[0]) * 1000
        last[0] = now
    return lap


def note(name: str, word: str) -> None:
    t = _cur.get()
    if t is not None:
        t.notes[name] = "".join(ch for ch in str(word) if ch.isalnum() or ch in " -_.")[:40]


@event.listens_for(Engine, "before_cursor_execute")
def _sql_start(conn, _cursor, _statement, _params, _context, _many) -> None:
    if _cur.get() is not None:
        conn.info[_T0] = time.perf_counter()


@event.listens_for(Engine, "after_cursor_execute")
def _sql_done(conn, _cursor, _statement, _params, _context, _many) -> None:
    t = _cur.get()
    if t is None:
        return
    t0 = conn.info.pop(_T0, None)
    t.sql_n += 1
    if t0 is not None:
        t.sql_ms += (time.perf_counter() - t0) * 1000
