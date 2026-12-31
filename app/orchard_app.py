"""The Orchard, served alone on its own port: the corp-facing Cherry Orchard and nothing else.
A tunnel pointed at this port can reach the sign-in, the catalog, the cart, a member's own
orders and the files those pages need; no other part of the app exists here."""
import logging
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from app.config import get_settings
from app.db import get_db, session_scope, utcnow
from app.models import OrchardMember
from app.security import app_key, same_token
from app.services import imgcache
from app.services import orchard as svc
from app.web.templating import csrf_token, templates

log = logging.getLogger(__name__)
settings = get_settings()
STATIC = Path(__file__).parent / "web" / "static"

app = FastAPI(title="Cherry Orchard", docs_url=None, redoc_url=None, openapi_url=None)
# A key of its own (derived from SESSION_SECRET): a cookie signed here is never a valid cookie
# of the main app, and the other way round.
app.add_middleware(SessionMiddleware,
                   secret_key=app_key(settings.session_secret, "orchard") if settings.session_secret else secrets.token_urlsafe(48),
                   session_cookie="orchard_session", max_age=60 * 60 * 24 * 14, same_site="lax",
                   https_only=settings.orchard_base_url.startswith("https://"))
# Only what the pages use: their own folder, the fonts and the shared look.
app.mount("/static/orchard", StaticFiles(directory=STATIC / "orchard"), name="orchard-static")
app.mount("/static/fonts", StaticFiles(directory=STATIC / "fonts"), name="fonts")


# The few files of the main app that the officers' Stock page uses; nothing else is served.
SHARED = {"app.css", "dock.css", "dock.js", "cherry-dock.js", "cherry-export.js", "tables.js", "pager.js", "tips.js", "ui.js",
          "css/ore.css", "css/cherry-ore.css", "css/hover-card.css"}


@app.get("/static/{name:path}")
def shared_static(name: str):
    if name not in SHARED:
        return Response(status_code=404)
    path = STATIC / name
    kind = "text/css" if name.endswith(".css") else "application/javascript"
    return FileResponse(path, media_type=kind, headers={"Cache-Control": "public, max-age=86400"})


OPEN_WHEN_CLOSED = ("/static/", "/healthz")


def _is_closed() -> bool:
    return svc.closed_cached()


@app.middleware("http")
async def _headers(request: Request, call_next):
    # Closed on Orchard Users: every page is the Closed page, every action is refused. Sessions
    # are left alone, so turning it back on puts everyone where they were.
    from app.web import csp
    nonce, token = csp.start()
    try:
        return await _with_headers(request, call_next, nonce)
    finally:
        csp.end(token)


async def _with_headers(request: Request, call_next, nonce: str):
    from app.web import csp
    if not request.url.path.startswith(OPEN_WHEN_CLOSED) and _is_closed():
        resp = (templates.TemplateResponse(request, "orchard_closed.html", {}, headers={"Cache-Control": "no-store"})
                if request.method == "GET" and not request.url.path.startswith("/img/")
                else JSONResponse({"error": "The Orchard is closed right now."}, status_code=503))
    else:
        resp = await call_next(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Content-Security-Policy"] = csp.policy(nonce, "'none'")
    if request.url.scheme == "https":
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    if "cache-control" not in resp.headers:        # pages and answers; pictures and static files set their own
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _csrf_ok(request: Request, given) -> bool:
    return same_token(given, request.session.get("csrf"))


async def _json(request: Request) -> dict:
    """The posted JSON as a dict; anything else (not JSON, a list, too big) reads as empty."""
    if int(request.headers.get("content-length") or 0) > 200_000:
        return {}
    try:
        data = await request.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _page(request: Request, name: str, **ctx):
    ctx["csrf"] = csrf_token(request)
    ctx["flash"] = request.session.pop("flash", None)
    return templates.TemplateResponse(request, name, ctx)


class _Out(Exception):
    pass


@app.exception_handler(_Out)
async def _to_login(request: Request, _exc: _Out):
    if request.method != "GET" or request.url.path.startswith("/img/"):
        return JSONResponse({"error": "Sign in again."}, status_code=401)
    return RedirectResponse("/login", status_code=303)


async def member(request: Request, db: Session = Depends(get_db, scope="function")) -> OrchardMember:
    """The signed-in corp mate. Corp membership is confirmed again every hour: someone who
    left the corp is signed out (if EVE can't be asked right now, they stay in until it can)."""
    who = request.session.get("member")
    m = db.get(OrchardMember, int(who["id"])) if who else None
    if m is None:
        request.session.pop("member", None)
        raise _Out()
    if utcnow() - m.checked_at > svc.RECHECK:
        corp = await svc.corp_now(m.character_id)
        home = svc.home_corp_id(db)
        # Not known right now (EVE down, or no corporation chosen): nobody is removed on a guess.
        if corp is not None and home is not None:
            if corp != home:
                request.session.clear()
                request.session["flash"] = "That character is no longer in the corporation."
                db.delete(m)
                db.commit()
                raise _Out()
            m.checked_at = utcnow()
            db.commit()
    return m


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/login")
def login(request: Request):
    if request.session.get("member"):
        return RedirectResponse("/", status_code=303)
    return _page(request, "orchard_login.html", ready=settings.orchard_ready)


@app.get("/auth/start")
def start(request: Request):
    if not settings.orchard_ready:
        return RedirectResponse("/login", status_code=303)
    state = secrets.token_urlsafe(24)
    request.session["oauth_state"] = state
    return RedirectResponse(svc.authorize_url(state), status_code=303)


@app.get("/auth/callback")
async def callback(request: Request, code: str = "", state: str = ""):
    expected = request.session.pop("oauth_state", None)

    def fail(msg: str):
        request.session["flash"] = msg
        return RedirectResponse("/login", status_code=303)
    if not code or not state or state != expected:
        return fail("That sign-in expired. Try again.")
    try:
        cid, name = await svc.who_signed_in(code)
    except svc.OrchardError as e:
        log.warning("Orchard sign-in failed: %s", e)
        return fail("EVE sign-in didn't work. Try again.")
    corp = await svc.corp_now(cid)
    with session_scope() as db:
        home = svc.home_corp_id(db)
        if corp is None or home is None or corp != home:
            log.info("Orchard: %s (%s) is not in the corporation", name, cid)
            return fail(f"{name} is not a member of the corporation.")
        svc.remember(db, cid, name, corp)
        db.commit()
    request.session.clear()                    # a fresh session for the sign-in: nothing from before it carries over
    request.session["member"] = {"id": cid, "name": name}
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
async def logout(request: Request):
    form = await request.form()
    if _csrf_ok(request, form.get("csrf")):
        request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/")
def shop(request: Request, m: OrchardMember = Depends(member), db: Session = Depends(get_db, scope="function")):
    items = svc.catalog(db, shop=True)
    stock = svc.can(db, m, "stock")
    imgcache.prewarm([("types", it["icon"], it["variant"]) for it in items])
    toured = svc.toured(db, m.character_id)
    # Once a month, new members too: on a first visit the reminder comes first and the tour
    # starts when it is acknowledged (tour.js waits for it). ?remind=1 shows it again whenever.
    remind = request.query_params.get("remind") == "1" or svc.reminder_due(db, m.character_id)
    hulls = svc.reminder_hulls(db) if remind else []
    imgcache.prewarm([("types", h["id"], v) for h in hulls for v in ("bp", "bpc")], size=128)
    return _page(request, "orchard.html", me=m, role=svc.role_of(db, m), items=items, presets=svc.PRESETS,
                 stock=stock, orders=svc.orders_of(db, m.character_id, 5), tour=not toured,
                 remind=remind, remind_hulls=hulls)


@app.post("/reminder/ack")
async def reminder_ack(request: Request, m: OrchardMember = Depends(member), db: Session = Depends(get_db, scope="function")):
    """The monthly copying reminder was acknowledged: not again this calendar month."""
    data = await _json(request)
    if not _csrf_json(request, data):
        return JSONResponse({"error": "Reload the page and try again."}, status_code=403)
    svc.set_reminded(db, m.character_id)
    db.commit()
    return {"ok": True}


@app.post("/tour/done")
async def tour_done(request: Request, m: OrchardMember = Depends(member), db: Session = Depends(get_db, scope="function")):
    """The Getting started tour was finished or skipped: don't show it to this member again."""
    data = await _json(request)
    if not _csrf_json(request, data):
        return JSONResponse({"error": "Reload the page and try again."}, status_code=403)
    svc.set_toured(db, m.character_id, str(data.get("tour") or "shop"))
    db.commit()
    return {"ok": True}


@app.get("/orders")
def orders(request: Request, status: str = "", m: OrchardMember = Depends(member), db: Session = Depends(get_db, scope="function")):
    """Order history: everything they ordered, by status."""
    status = status if status in svc.STATUSES else ""
    return _page(request, "orchard_orders.html", me=m, role=svc.role_of(db, m), status=status,
                 orders=svc.history(db, m.character_id, status), counts=svc.counts_of(db, m.character_id),
                 statuses=svc.STATUSES, fill=svc.ItemOrder(db))


@app.post("/orders/hide")
async def orders_hide(request: Request, m: OrchardMember = Depends(member), db: Session = Depends(get_db, scope="function")):
    """Remove from my view: the ticked orders leave their Order History (not yours)."""
    form = await request.form()
    if not _csrf_ok(request, form.get("csrf")):
        return RedirectResponse("/orders", status_code=303)
    ids = [int(x) for x in form.getlist("id") if str(x).isdigit()]
    svc.hide_orders(db, m.character_id, ids)
    db.commit()
    back = str(form.get("status", ""))
    return RedirectResponse("/orders" + (f"?status={back}" if back in svc.STATUSES else ""), status_code=303)


def _csrf_json(request: Request, data: dict) -> bool:
    return _csrf_ok(request, data.get("csrf"))


@app.post("/bulk")
async def bulk(request: Request, _m: OrchardMember = Depends(member), db: Session = Depends(get_db, scope="function")):
    data = await _json(request)
    if not _csrf_json(request, data):
        return JSONResponse({"error": "Reload the page and try again."}, status_code=403)
    lines, unknown = svc.parse_bulk(db, str(data.get("text") or "")[:20000])
    return {"lines": lines, "unknown": unknown}


@app.post("/order")
async def order(request: Request, m: OrchardMember = Depends(member), db: Session = Depends(get_db, scope="function")):
    data = await _json(request)
    if not _csrf_json(request, data):
        return JSONResponse({"error": "Reload the page and try again."}, status_code=403)
    to = " ".join(str(data.get("contract_to") or "").split())[:100]
    if to.lower() == m.name.lower():
        to = ""                                    # themselves: the default anyway
    to_id = await svc.contract_to_id(to) if to else None
    try:
        lines = data.get("lines")
        o = svc.place_order(db, m, lines if isinstance(lines, list) else [], str(data.get("note") or ""), to, to_id)
    except svc.OrchardError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    db.commit()
    return {"ok": True, "id": o.id}


@app.get("/img/types/{type_id}/{variant}")
async def image(type_id: int, variant: str, size: int = 64, _m: OrchardMember = Depends(member)):
    if not imgcache.valid("types", type_id, variant, size):
        return Response(status_code=404)
    path = await imgcache.get("types", type_id, variant, size)
    if path is None:
        return Response(imgcache.PLACEHOLDER, media_type="image/svg+xml", headers={"Cache-Control": "private, max-age=60"})
    return FileResponse(path, media_type="image/png" if path.suffix == ".png" else "image/jpeg",
                        headers={"Cache-Control": "private, max-age=2592000, immutable"})


# ------------------------------------------------------------------ officers: the stock as you see it

def officer(request: Request, m: OrchardMember = Depends(member), db: Session = Depends(get_db, scope="function")) -> OrchardMember:
    if not svc.can(db, m, "officer"):
        raise _NotHere()
    return m


class _NotHere(Exception):
    pass


@app.exception_handler(_NotHere)
async def _not_here(request: Request, _exc: _NotHere):
    if request.method != "GET":
        return JSONResponse({"error": "Officers only."}, status_code=403)
    return RedirectResponse("/", status_code=303)


@app.get("/stock")
def stock(request: Request, m: OrchardMember = Depends(officer), db: Session = Depends(get_db, scope="function")):
    """Large, Compact and Squish with the numbers, missing and low, what needs attention,
    history, report and export: your Cherry page without containers, settings or switches."""
    from app.web.routes.cherry import page_ctx
    ctx = page_ctx(db, "overview", "")
    return _page(request, "cherry.html", **ctx, shell="orchard_shell.html", root="/stock", admin=False,
                 me=m, role=svc.role_of(db, m), requests=[], tour=not svc.toured(db, m.character_id, "stock"))


@app.get("/stock/report.json")
def stock_report_parts(_m: OrchardMember = Depends(officer), db: Session = Depends(get_db, scope="function")):
    from app.services import cherry
    return JSONResponse(cherry.report_parts(db))


@app.get("/stock/report.txt", response_class=PlainTextResponse)
def stock_report(marked: int = 0, _m: OrchardMember = Depends(officer), db: Session = Depends(get_db, scope="function")):
    from app.services import cherry
    return cherry.report(db, marked=bool(marked))


@app.get("/stock/export.txt", response_class=PlainTextResponse)
def stock_export(_m: OrchardMember = Depends(officer), db: Session = Depends(get_db, scope="function")):
    from app.services import cherry
    return cherry.export_text(db)


@app.get("/stock/export/{what}.{fmt}")
def stock_export_as(what: str, fmt: str, _m: OrchardMember = Depends(officer), db: Session = Depends(get_db, scope="function")):
    from app.web.routes.cherry import export_answer
    return export_answer(db, what, fmt)


@app.get("/stock/contracts/{contract_id}")
def stock_contract(request: Request, contract_id: int, _m: OrchardMember = Depends(officer), db: Session = Depends(get_db, scope="function")):
    from app.services import cherry_contracts as cc
    d = cc.detail(db, contract_id)
    if d is None:
        return Response(status_code=404)
    return _page(request, "cherry_contract.html", c=d, now=utcnow(), admin=False, moves=cc.history_by_contract(db, contract_id))


@app.post("/stock/settings")
async def stock_settings(request: Request, m: OrchardMember = Depends(officer), db: Session = Depends(get_db, scope="function")):
    """The Stock page's Settings pull-out: officers set the color numbers for parts and hulls
    (the same ones your Cherry page uses). Nothing else of the settings is theirs to change."""
    from starlette.datastructures import FormData
    from app.services import cherry
    form = await request.form()
    if not _csrf_ok(request, form.get("csrf")):
        return RedirectResponse("/stock", status_code=303)
    before = cherry.thresholds(db)
    cherry.save_settings(db, FormData([(k, v) for k, v in form.multi_items() if k.startswith("th_")]))
    svc.log_thresholds(db, before, cherry.thresholds(db), m.name)
    db.commit()
    return RedirectResponse("/stock", status_code=303)


@app.post("/stock/hide")
async def stock_hide(request: Request, m: OrchardMember = Depends(officer), db: Session = Depends(get_db, scope="function")):
    """The eye: a category or one blueprint kept off the members' page (or shown again)."""
    form = await request.form()
    if not _csrf_ok(request, form.get("csrf")):
        return JSONResponse({"ok": False, "error": "Reload the page and try again."}, status_code=403)
    try:
        hidden = svc.set_hidden(db, str(form.get("key", "")), form.get("hidden") == "1", m.name)
    except ValueError:
        return JSONResponse({"ok": False}, status_code=400)
    db.commit()
    return {"ok": True, "hidden": hidden}


@app.post("/stock/mark-category")
async def stock_mark_category(request: Request, m: OrchardMember = Depends(officer), db: Session = Depends(get_db, scope="function")):
    """⊘ on a category title: every blueprint in it unavailable (or available again)."""
    form = await request.form()
    if not _csrf_ok(request, form.get("csrf")):
        return JSONResponse({"ok": False, "error": "Reload the page and try again."}, status_code=403)
    off = form.get("unavailable") == "1"
    try:
        ids = svc.mark_category(db, str(form.get("cat", "")), off, m.name)
    except ValueError:
        return JSONResponse({"ok": False}, status_code=400)
    db.commit()
    return {"ok": True, "unavailable": off, "by": m.name, "ids": ids}


@app.post("/stock/mark")
async def stock_mark(request: Request, m: OrchardMember = Depends(officer), db: Session = Depends(get_db, scope="function")):
    """⊘: unavailable on the Orchard (or available again), logged with who."""
    form = await request.form()
    if not _csrf_ok(request, form.get("csrf")):
        return JSONResponse({"ok": False, "error": "Reload the page and try again."}, status_code=403)
    tid = str(form.get("type_id", ""))
    if not tid.isdigit():
        return JSONResponse({"ok": False}, status_code=400)
    mk = svc.mark(db, int(tid), form.get("unavailable") == "1", m.name)
    db.commit()
    return {"ok": True, "unavailable": mk.unavailable, "by": mk.by_name}
