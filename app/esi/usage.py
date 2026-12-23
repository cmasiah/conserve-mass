"""In-memory record of ESI calls from the last hour, for the System page.

Answers "is this app hammering ESI?" with real numbers instead of guesses: calls per
feed, how many were cheap 304s, errors, and the lowest rate-limit headroom seen.

How CCP counts (developers.eveonline.com, ESI rate limiting):
  * each rate-limit group has a bucket per application + CHARACTER for authenticated
    routes, so 30 characters get 30 separate buckets; public routes share one per IP;
  * 2xx costs 2 tokens, 304 costs 1, 4xx costs 5, 5xx costs 0;
  * routes without the new limits fall under the old rule: at most 100 error
    responses per minute per IP, then everything returns 420.
"""
import re
import time
from collections import Counter, deque
from dataclasses import dataclass

WINDOW_S = 3600

_FAMILIES = [
    (re.compile(r"^/corporations/\d+/contracts"), "Corp contracts"),
    (re.compile(r"^/characters/\d+/skillqueue"), "Skill queues"),
    (re.compile(r"^/characters/\d+/skills"), "Skills"),
    (re.compile(r"^/characters/\d+/(implants|clones|attributes)"), "Implants & clones"),
    (re.compile(r"^/characters/\d+/industry/jobs"), "Personal jobs"),
    (re.compile(r"^/corporations/\d+/industry/jobs"), "Corp jobs"),
    (re.compile(r"^/characters/\d+/blueprints"), "Personal blueprints"),
    (re.compile(r"^/corporations/\d+/blueprints"), "Corp blueprints"),
    (re.compile(r"^/characters/\d+/assets"), "Personal assets"),
    (re.compile(r"^/corporations/\d+/assets"), "Corp assets"),
    (re.compile(r"^/corporations/\d+/divisions"), "Corp divisions"),
    (re.compile(r"^/universe/names"), "Name lookups"),
    (re.compile(r"^/universe/(types|groups)/"), "Item type lookups"),
    (re.compile(r"^/markets/groups/"), "Market group lookups"),
    (re.compile(r"^/universe/(stations|structures|systems)/"), "Location lookups"),
    (re.compile(r"^/characters/\d+/wallet"), "Wallet"),
    (re.compile(r"^/corporations/\d+/wallets"), "Corp wallet"),
    (re.compile(r"^/characters/\d+/contracts"), "Contracts"),
    (re.compile(r"^/characters/\d+/(location|ship|online)"), "Location"),
    (re.compile(r"^/characters/\d+/fatigue"), "Jump fatigue"),
    (re.compile(r"^/characters/\d+/planets"), "Planets"),
    (re.compile(r"^/characters/\d+/orders"), "Market orders"),
    (re.compile(r"^/corporations/\d+/orders"), "Corp market orders"),
    (re.compile(r"^/characters/\d+/notifications"), "Notifications"),
    (re.compile(r"^/incursions"), "Incursions"),
    (re.compile(r"^/industry/(systems|facilities)"), "Industry indices"),
    (re.compile(r"^/markets/(prices|\d+/(orders|history))"), "Market prices"),
    (re.compile(r"^/(route|universe/(system_jumps|system_kills))"), "Routes & map"),
    (re.compile(r"^/characters/\d+$"), "Character info"),
    (re.compile(r"^/corporations/\d+$"), "Corp info"),
]


def family(path: str) -> str:
    for rx, name in _FAMILIES:
        if rx.search(path):
            return name
    return "Other"


@dataclass
class Call:
    at: float
    family: str
    status: int
    group: str | None
    remaining: int | None
    limit: str | None
    who: int = 0          # character id whose token was used; 0 = public (per IP)


def cost(status: int) -> int:
    """Tokens a response takes from its bucket (CCP: 2xx 2, 3xx 1, 4xx 5 except 429, 5xx 0)."""
    if 200 <= status < 300:
        return 2
    if 300 <= status < 400:
        return 1
    if 400 <= status < 500 and status != 429:
        return 5
    return 0


def parse_limit(limit: str | None) -> tuple[int, int] | None:
    """'150/15m' -> (150, 900 seconds)."""
    m = re.match(r"^\s*(\d+)\s*/\s*(\d+)\s*([smhd])\s*$", limit or "")
    if not m:
        return None
    unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(3)]
    return int(m.group(1)), int(m.group(2)) * unit


def who_from_token(token: str | None) -> int:
    """The character in an ESI access token (JWT 'sub' = CHARACTER:EVE:<id>), unverified:
    only used to tell rate-limit buckets apart."""
    if not token:
        return 0
    try:
        import base64
        import json
        part = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return int(str(data.get("sub", "")).rsplit(":", 1)[-1])
    except (IndexError, ValueError, TypeError):
        return 0


_calls: deque[Call] = deque(maxlen=50_000)


@dataclass
class Failure:
    at: float
    method: str
    path: str
    family: str
    status: int
    message: str


_failures: deque[Failure] = deque(maxlen=50)

# What each status usually means here, in plain words.
STATUS_HINTS = {
    400: "Bad request: the app asked for something ESI didn't accept.",
    401: "Not signed in: the character's login expired or was revoked. Re-add it on Characters.",
    403: "Forbidden: the character lacks the in-game role (e.g. Director) or the scope for this.",
    404: "Not found: the item, structure or character no longer exists or isn't visible.",
    420: "Error limit hit: too many errors in a minute; the app pauses until it resets.",
    429: "Rate limited: this character's bucket ran dry; the app waits and retries.",
    500: "ESI server error on CCP's side; it retries on the next sync.",
    502: "ESI is unreachable (CCP gateway); usually passes on its own.",
    503: "ESI is down or in maintenance (often around downtime, 11:00 UTC).",
    504: "ESI timed out on CCP's side; usually passes on its own.",
}


def hint(status: int, path: str = "") -> str:
    if status == 403 and path.startswith("/universe/structures/"):
        return ("No docking access: the structure's owner hasn't put this character on its "
                "access list. Not an app or scope setting; the app waits longer each time "
                "(up to 30 days) and tries characters it hasn't asked yet.")
    return STATUS_HINTS.get(status, "")


def _message(body: str) -> str:
    """ESI errors are JSON like {"error": "..."}; keep just the text, short."""
    import json
    text = (body or "").strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            text = str(data.get("error") or data.get("message") or text)
    except ValueError:
        pass
    return " ".join(text.split())[:240]


def record(path: str, status: int, headers, method: str = "GET", body: str = "",
           who: int = 0) -> None:
    if status >= 400:
        _failures.append(Failure(time.time(), method, path, family(path), status, _message(body)))
    rem = headers.get("X-Ratelimit-Remaining")
    _calls.append(Call(time.time(), family(path), status, headers.get("X-Ratelimit-Group"),
                       int(rem) if rem and rem.isdigit() else None,
                       headers.get("X-Ratelimit-Limit"), who))


def reset() -> None:
    _calls.clear()
    _failures.clear()


def recent_failures(limit: int = 20) -> list[dict]:
    """Newest first, with the same error from the same feed folded into one row: when (first
    and last), how many, the status, ESI's own message and what it usually means. Errors in
    the half hour around daily downtime (11:00 EVE) are marked, so the page can tuck them away."""
    from datetime import datetime, timezone
    groups: dict[tuple, dict] = {}
    for f in reversed(list(_failures)):
        at = datetime.fromtimestamp(f.at, timezone.utc)
        key = (f.status, f.family, f.message)
        g = groups.get(key)
        if g is None:
            if len(groups) >= limit:
                continue
            groups[key] = g = {"at": at, "first": at, "count": 0, "method": f.method, "path": f.path, "paths": [],
                               "family": f.family, "status": f.status, "message": f.message,
                               "hint": hint(f.status, f.path), "downtime": True}
        g["count"] += 1
        g["first"] = at
        if f.path not in g["paths"] and len(g["paths"]) < 3:
            g["paths"].append(f.path)
        mins = at.hour * 60 + at.minute
        g["downtime"] = g["downtime"] and 10 * 60 + 50 <= mins < 11 * 60 + 30
    return list(groups.values())


# CCP's rate-limit group names, for a group whose calls all fell under "Other"
GROUP_LABEL = {"char-wallet": "Wallet", "corp-wallet": "Corp wallet", "incursion": "Incursions",
               "industry": "Industry indices", "char-location": "Location", "char-contract": "Contracts",
               "char-notification": "Notifications", "char-planet": "Planets", "market": "Market prices"}


def limits(now: float | None = None) -> dict:
    """How close each rate-limit bucket is to its cap right now.

    CCP gives each route group one bucket per application + character (per IP for public
    routes), and a spent token comes back once the window (e.g. 15 min) has passed. Only
    this app spends from its own buckets, so the tokens it spent in the last window are
    the bucket's real usage. Also the old error limit: 100 errors a minute per IP."""
    now = now or time.time()
    calls = _recent(now)
    groups: dict[str, dict] = {}
    for c in calls:
        lim = parse_limit(c.limit)
        if not c.group or not lim:
            continue
        g = groups.setdefault(c.group, {"group": c.group, "max": lim[0], "window": lim[1],
                                        "families": set(), "buckets": {}})
        g["max"], g["window"] = lim
        g["families"].add(c.family)
        b = g["buckets"].setdefault(c.who, {"who": c.who, "used": 0, "peak": 0, "calls": 0})
        if c.at >= now - lim[1]:
            b["used"] += cost(c.status)
            b["calls"] += 1
        if c.remaining is not None:
            b["peak"] = max(b["peak"], lim[0] - c.remaining)
    out = []
    for g in groups.values():
        buckets = sorted(g["buckets"].values(), key=lambda b: -max(b["used"], 0))
        for b in buckets:
            b["pct"] = min(100.0, 100 * b["used"] / g["max"]) if g["max"] else 0
            b["peak_pct"] = min(100.0, 100 * b["peak"] / g["max"]) if g["max"] else 0
        worst = max((b["pct"] for b in buckets), default=0)
        peak = max((b["peak_pct"] for b in buckets), default=0)
        w = g["window"]
        fams = [f for f in sorted(g["families"]) if f != "Other"]
        out.append({"group": g["group"], "max": g["max"], "window": w,
                    "label": ", ".join(fams) or GROUP_LABEL.get(g["group"]) or g["group"].replace("-", " ").capitalize(),
                    "window_label": f"{w // 3600}h" if w % 3600 == 0 else f"{w // 60} min",
                    "families": sorted(g["families"]), "buckets": buckets,
                    "worst_pct": worst, "peak_pct": peak})
    out.sort(key=lambda g: (-max(g["worst_pct"], g["peak_pct"]), g["group"]))
    errors = sum(1 for c in calls if c.status >= 400 and c.at >= now - 60)
    return {"groups": out, "errors_min": errors, "errors_pct": min(100.0, errors)}


def _recent(now: float | None = None) -> list[Call]:
    cutoff = (now or time.time()) - WINDOW_S
    while _calls and _calls[0].at < cutoff:
        _calls.popleft()
    return list(_calls)


def summary(now: float | None = None) -> dict:
    calls = _recent(now)
    by_family: dict[str, Counter] = {}
    for c in calls:
        k = ("fresh" if 200 <= c.status < 300 else "cached" if c.status == 304
             else "error" if c.status >= 400 else "other")
        by_family.setdefault(c.family, Counter())[k] += 1
    rows = sorted(({"family": f, "total": sum(n.values()), **n} for f, n in by_family.items()),
                  key=lambda r: -r["total"])
    # Tightest rate-limit bucket seen (lowest share remaining), per group.
    tight: dict[str, tuple[int, str]] = {}
    for c in calls:
        if c.group and c.remaining is not None and c.limit:
            if c.group not in tight or c.remaining < tight[c.group][0]:
                tight[c.group] = (c.remaining, c.limit)
    errors_last_min = sum(1 for c in calls if c.status >= 400 and c.at >= (now or time.time()) - 60)
    return {
        "total": len(calls),
        "fresh": sum(r.get("fresh", 0) for r in rows),
        "cached": sum(r.get("cached", 0) for r in rows),
        "errors": sum(r.get("error", 0) for r in rows),
        "errors_last_min": errors_last_min,
        "rows": rows,
        "tight": sorted(({"group": g, "remaining": r, "limit": lim}
                         for g, (r, lim) in tight.items()),
                        key=lambda x: x["remaining"])[:5],
        "since_start": len(calls) < _calls.maxlen,
        "failures": recent_failures(),
    }
