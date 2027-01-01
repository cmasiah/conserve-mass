import secrets
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import APP_NAME, APP_VERSION
from app.services import version
from app.utils import fmt_delta, fmt_dt, fmt_isk, fmt_m3

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def fmt_duration(seconds) -> str:
    """3d 4h, 5h 20m, 12m 30s."""
    s = int(round(seconds or 0))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m:02d}m"
    return f"{m}m {s:02d}s" if m else f"{s}s"


def fmt_jobs(jobs) -> str:
    """[40, 40, 10] -> '2 × 40 + 10'."""
    jobs = list(jobs or [])
    if not jobs:
        return "—"
    out, i = [], 0
    while i < len(jobs):
        j = i
        while j < len(jobs) and jobs[j] == jobs[i]:
            j += 1
        out.append(f"{j - i} × {jobs[i]:,}" if j - i > 1 else f"{jobs[i]:,}")
        i = j
    return " + ".join(out)


def _note_text(text: str):
    """A notification body for the page: **bold** and line breaks, everything else escaped."""
    import re as _re
    from markupsafe import Markup, escape
    html = _re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", str(escape(text or "")))
    return Markup(html.replace("\n", "<br>"))


def _note_path(url: str) -> str:
    """Links in DMs are absolute; on the page, stay on this site."""
    from urllib.parse import urlsplit
    u = urlsplit(url or "")
    path = "/" + u.path.lstrip("/\\")          # "//host/x" would be a link to another site
    return path + (f"?{u.query}" if u.query else "")


templates.env.filters.update(note_text=_note_text, note_path=_note_path)
from app.web.csp import nonce as _csp_nonce  # noqa: E402
templates.env.globals["csp_nonce"] = _csp_nonce
templates.env.filters.update(per_m3=lambda v: f"{v:,.0f}/m³" if v else "", isk=fmt_isk, m3=fmt_m3, dt=fmt_dt, delta=fmt_delta,
                             duration=fmt_duration, jobs=fmt_jobs)
def _contracts_waiting() -> int:
    """Sidebar count of courier contracts waiting to be accepted; 0 if the database is busy."""
    try:
        from app.db import session_scope
        from app.services import hauls
        with session_scope() as db:
            return hauls.waiting_count(db)
    except Exception:  # noqa: BLE001
        return 0


_HULLS: dict = {"at": 0.0, "ids": [], "names": {}}


def forget_hulls() -> None:
    """Drop the cached hull list (tests: it must not outlive a test's database)."""
    _HULLS.update(at=0.0, ids=[], names={})


def _bg_section(path: str) -> str:
    """Which main page this address belongs to: the background hull changes only between these."""
    parts = [p for p in path.split("/") if p]
    if not parts:
        return "home"
    return "/".join(parts[:2]) if parts[0] in ("industry", "characters", "settings") and len(parts) > 1 else parts[0]


# The hull classes drawn behind the pages.
SCHEMATIC_GROUPS = ("Titan", "Supercarrier", "Carrier", "Force Auxiliary", "Dreadnought", "Lancer Dreadnought",
                    "Capital Industrial Ship", "Jump Freighter", "Freighter", "Industrial Command Ship")


def _bg_hulls() -> list[int]:
    """Capital and freight hulls for the faint schematic behind each page (the list is re-read
    hourly; empty until the static data is loaded)."""
    import time
    if time.time() - _HULLS["at"] > 3600:
        try:
            from sqlalchemy import select
            from app.db import session_scope
            from app.models.manufacturing import SdeGroup, SdeType
            with session_scope() as db:
                groups = dict(db.execute(select(SdeGroup.group_id, SdeGroup.name)
                                         .where(SdeGroup.name.in_(SCHEMATIC_GROUPS))).all())
                rows = db.execute(select(SdeType.type_id, SdeType.name, SdeType.group_id).where(
                    SdeType.group_id.in_(list(groups)), SdeType.published.is_(True))).all() if groups else []
                _HULLS["ids"] = [r[0] for r in rows]
                _HULLS["names"] = {str(r[0]): f"{r[1]} · {groups[r[2]]}" for r in rows}
        except Exception:  # noqa: BLE001 — a missing background is never worth an error
            _HULLS["ids"], _HULLS["names"] = [], {}
        _HULLS["at"] = time.time()
    return _HULLS["ids"]


def _update_state() -> dict:
    """What the update bar starts with (the same as /system/version.json, from the cache)."""
    from app.services import updater, version
    info = version.cached()
    out = version.as_json(info)
    if not info.update_available:
        return {**out, "can_update": False}
    try:
        st = updater.status()
        out.update(can_update=st.installed, updater="active" if st.installed else ("stopped" if st.last_seen else "not installed"),
                   pending=bool(st.pending))
    except Exception:  # noqa: BLE001 — the bar just leaves out its button
        out.update(can_update=False)
    return out


def _updater_ready() -> bool:
    from app.services import updater
    try:
        return updater.status().installed
    except Exception:  # noqa: BLE001 — the banner just leaves out its button
        return False


_INGAME: dict = {"at": 0.0, "can": {"waypoint": False, "window": False}}


def _ingame() -> dict:
    """{waypoint, window}: whether any character can take the in-game buttons. Looked up at
    most twice a minute, so a page that draws the buttons costs no extra read."""
    import time
    if time.monotonic() - _INGAME["at"] > 30:
        try:
            from app.db import session_scope
            from app.services import game_feeds
            with session_scope() as db:
                ps = game_feeds.pilots(db)
            _INGAME["can"] = {"waypoint": any(p["waypoint"] for p in ps), "window": any(p["window"] for p in ps)}
        except Exception:  # noqa: BLE001 — never breaks a page
            pass
        _INGAME["at"] = time.monotonic()
    return _INGAME["can"]


def forget_ingame() -> None:
    _INGAME["at"] = 0.0


_LEVELS: dict = {"at": None, "map": {}}


def _pi_levels() -> dict[str, int]:
    """{planetary good: 0 to 4}, for the P0 to P4 marks. Game data: read once an hour."""
    import time
    if _LEVELS["at"] is None or time.monotonic() - _LEVELS["at"] > 3600 or not _LEVELS["map"] and time.monotonic() - _LEVELS["at"] > 60:
        try:
            from app.db import session_scope
            from app.services import pi
            with session_scope() as db:
                _LEVELS["map"] = pi.levels(db)
        except Exception:  # noqa: BLE001 — never breaks a page
            pass
        _LEVELS["at"] = time.monotonic()
    return _LEVELS["map"]


def _orchard_pending() -> int:
    """Blueprint requests from the Orchard waiting on you (the sidebar's Cherry Orchard badge)."""
    try:
        from app.db import session_scope
        from app.services import orchard
        with session_scope() as db:
            return orchard.pending_count(db)
    except Exception:  # noqa: BLE001 — never breaks a page
        return 0


def _bg_names() -> dict:
    """Hull id → "Name · Group", for the faint label along the screen edge."""
    _bg_hulls()
    return _HULLS.get("names", {})


from app.services.version import CHANNEL as _CHANNEL
templates.env.globals.update(IS_BETA=_CHANNEL == "beta", APP_NAME=APP_NAME, APP_VERSION=APP_VERSION, bg_hulls=_bg_hulls, bg_names=_bg_names, updater_ready=_updater_ready, update_state=_update_state, bg_section=_bg_section,
                             version_info=version.cached,  # cached only, never blocks
                             contracts_waiting=_contracts_waiting, orchard_pending=_orchard_pending, ingame=_ingame, pi_levels=_pi_levels,
                             # Changes with every build, so browsers fetch fresh CSS/icons
                             # after an update instead of reusing a stale cached copy.
                             ASSET_V=(version.GIT_SHA[:10] or APP_VERSION))


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        request.session["csrf"] = tok
    return tok


def render(request: Request, name: str, **ctx):
    from app import timing
    ctx.setdefault("user", request.session.get("user"))
    ctx["csrf"] = csrf_token(request)
    ctx["flash"] = request.session.pop("flash", None)
    with timing.span("render"):
        return templates.TemplateResponse(request, name, ctx)


def flash(request: Request, message: str, level: str = "ok") -> None:
    request.session["flash"] = {"msg": message, "level": level}
