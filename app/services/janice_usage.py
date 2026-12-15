"""How many calls the app makes to Janice, against the limit Janice sets for the key.

Every call to Janice (Jita prices, appraisals for /freight_bulk and the bulk pages) passes
through note(). Calls are counted in memory and written to settings in batches (flush), so
counting never holds the database while a quote is being worked out. Janice says what the
key's limit is in its reply headers when it sends any; nothing here assumes a number.

Kept: {"days": {"YYYY-MM-DD": {"calls", "failed", "limited"}}, "limit": {"per": text,
"limit": n, "remaining": n, "seen": iso}, "last": iso}; fourteen days of history.
"""
from __future__ import annotations

import threading

from sqlalchemy.orm import Session

from app.db import utcnow

KEY = "janice:usage"
KEEP_DAYS = 14
_lock = threading.Lock()
_pending: dict[str, dict[str, int]] = {}
_limit: dict = {}
_last: str | None = None


def _headers_limit(headers) -> dict:
    """The key's limit as Janice states it, from the usual rate-limit headers (any spelling)."""
    got = {}
    for name, value in (headers or {}).items():
        low = str(name).lower()
        if "ratelimit" not in low.replace("-", ""):
            continue
        try:
            n = int(float(str(value).split(",")[0].split(";")[0].strip()))
        except ValueError:
            continue
        if low.endswith("limit"):
            got["limit"] = n
        elif low.endswith("remaining"):
            got["remaining"] = n
        elif low.endswith("reset"):
            got["reset"] = n
    return got


def note(status: int | None, headers=None, kind: str = "prices") -> None:
    """One call to Janice was made. `status` None = it never answered. `kind`: "prices" (the
    app's own Jita price checks) or "appraisals" (a Janice link someone gave the bot or a page)."""
    global _last
    now = utcnow()
    day = now.strftime("%Y-%m-%d")
    with _lock:
        row = _pending.setdefault(day, {"calls": 0, "failed": 0, "limited": 0})
        row["calls"] += 1
        if kind == "appraisals":
            row["appraisals"] = row.get("appraisals", 0) + 1
        if status == 429:
            row["limited"] += 1
        elif status is None or status >= 400:
            row["failed"] += 1
        seen = _headers_limit(headers)
        if seen:
            _limit.clear()
            _limit.update(seen, seen_at=now.isoformat())
        _last = now.isoformat()


def flush(db: Session) -> None:
    """Write what was counted since the last flush. The caller commits."""
    from app.services.jump import _get_json, _set_json
    with _lock:
        if not _pending and not _limit:
            return
        add, lim, last = {d: dict(v) for d, v in _pending.items()}, dict(_limit), _last
        _pending.clear()
        _limit.clear()
    kept = dict(_get_json(db, KEY, {}) or {})
    days = dict(kept.get("days") or {})
    for day, row in add.items():
        cur = dict(days.get(day) or {})
        days[day] = {k: int(cur.get(k) or 0) + n for k, n in row.items()}
    kept["days"] = {d: days[d] for d in sorted(days)[-KEEP_DAYS:]}
    if lim:
        kept["limit"] = lim
    if last:
        kept["last"] = last
    _set_json(db, KEY, kept)


def summary(db: Session) -> dict:
    """For the Discord tab: today's calls, the last 7 days, and the limit when Janice has stated
    one. Reads what is saved plus what is still only counted in memory; it writes nothing."""
    from app.services.jump import _get_json
    kept = dict(_get_json(db, KEY, {}) or {})
    days = {d: dict(v) for d, v in (kept.get("days") or {}).items()}
    with _lock:
        for day, row in _pending.items():
            cur = days.setdefault(day, {})
            for k, n in row.items():
                cur[k] = int(cur.get(k) or 0) + n
        lim = dict(_limit) or dict(kept.get("limit") or {})
        last = _last or kept.get("last")
    t = days.get(utcnow().strftime("%Y-%m-%d")) or {}
    week = [days[d] for d in sorted(days)[-7:]]
    return {"today": int(t.get("calls") or 0), "failed": int(t.get("failed") or 0), "limited": int(t.get("limited") or 0),
            "week": sum(int(r.get("calls") or 0) for r in week),
            # days counted before the split have no "appraisals": their calls show as price checks
            "week_appraisals": sum(int(r.get("appraisals") or 0) for r in week),
            "week_prices": sum(int(r.get("calls") or 0) - int(r.get("appraisals") or 0) for r in week),
            "today_appraisals": int(t.get("appraisals") or 0), "limit": lim.get("limit"), "remaining": lim.get("remaining"),
            "last": last}
