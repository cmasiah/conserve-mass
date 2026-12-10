"""The Orchard, served alone on its own port: the corp-facing Cherry Orchard and nothing else.
A tunnel pointed at this port can reach the sign-in, the catalogue, the cart, a member's own
orders and the files those pages need; no other part of the app exists here."""
import logging
import secrets
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from app.config import get_settings
from app.db import get_db, session_scope, utcnow
from app.models import OrchardMember
from app.services import imgcache
from app.services import orchard as svc
from app.web.templating import csrf_token, templates

log = logging.getLogger(__name__)
settings = get_settings()
STATIC = Path(__file__).parent / "web" / "static"

app = FastAPI(title="Cherry Orchard", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=settings.session_secret or secrets.token_urlsafe(48),
                   session_cookie="orchard_session", max_age=60 * 60 * 24 * 14, same_site="lax",
                   https_only=settings.orchard_base_url.startswith("https://"))
# Only what the pages use: their own folder, the fonts and the shared look.
app.mount("/static/orchard", StaticFiles(directory=STATIC / "orchard"), name="orchard-static")
app.mount("/static/fonts", StaticFiles(directory=STATIC / "fonts"), name="fonts")


@app.middleware("http")
async def _headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    return resp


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


async def member(request: Request, db: Session = Depends(get_db)) -> OrchardMember:
    """The signed-in corp mate. Corp membership is confirmed again every hour: someone who
    left the corp is signed out (if EVE can't be asked right now, they stay in until it can)."""
    who = request.session.get("member")
    m = db.get(OrchardMember, int(who["id"])) if who else None
    if m is None:
        request.session.pop("member", None)
        raise _Out()
    if utcnow() - m.checked_at > svc.RECHECK:
        corp = await svc.corp_now(m.character_id)
        if corp is not None:
            if corp != svc.home_corp_id(db):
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
    request.session["member"] = {"id": cid, "name": name}
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
async def logout(request: Request):
    form = await request.form()
    if form.get("csrf") == request.session.get("csrf"):
        request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/")
def shop(request: Request, m: OrchardMember = Depends(member), db: Session = Depends(get_db)):
    items = svc.catalogue(db)
    stock = svc.can(db, m, "stock")
    imgcache.prewarm([("types", it["icon"], it["variant"]) for it in items])
    return _page(request, "orchard.html", me=m, role=svc.role_of(db, m), items=items, presets=svc.PRESETS,
                 stock=stock, orders=svc.orders_of(db, m.character_id, 5))


@app.get("/orders")
def orders(request: Request, m: OrchardMember = Depends(member), db: Session = Depends(get_db)):
    return _page(request, "orchard_orders.html", me=m, role=svc.role_of(db, m),
                 orders=svc.orders_of(db, m.character_id))


def _csrf_json(request: Request, data: dict) -> bool:
    return bool(data.get("csrf")) and data.get("csrf") == request.session.get("csrf")


@app.post("/bulk")
async def bulk(request: Request, _m: OrchardMember = Depends(member), db: Session = Depends(get_db)):
    data = await request.json()
    if not _csrf_json(request, data):
        return JSONResponse({"error": "Reload the page and try again."}, status_code=403)
    lines, unknown = svc.parse_bulk(db, str(data.get("text") or "")[:20000])
    return {"lines": lines, "unknown": unknown}


@app.post("/order")
async def order(request: Request, m: OrchardMember = Depends(member), db: Session = Depends(get_db)):
    data = await request.json()
    if not _csrf_json(request, data):
        return JSONResponse({"error": "Reload the page and try again."}, status_code=403)
    try:
        o = svc.place_order(db, m, list(data.get("lines") or []), str(data.get("note") or ""))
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
