"""The customer hauling site, served on its own port together with the Discord /link page:
sign in with EVE, quote a courier or bulk job on the map, see your own contracts, ask to link
an alt corporation. It shares /link's EVE application, address and callback. A tunnel pointed
at this port can reach those pages and the files they need; no other part of the app exists here. Everything shown comes from services.hauling_v2.portal, a whitelist."""
import logging
import secrets
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from app.config import get_settings
from app.db import get_db, session_scope, utcnow
from app.models import HaulWebCustomer
from app.security import app_key, same_token
from app.services.hauling_v2 import board, discord_quotes, linking, portal, pricing
from app.web.routes import link as link_routes
from app.web.templating import csrf_token, templates

log = logging.getLogger(__name__)
settings = get_settings()
STATIC = Path(__file__).parent / "web" / "static"
ORDER_PATH = __import__("re").compile(r"^/order/[cbp][0-9]{1,19}$")   # where a sign-in returns to: an order...
SEEN_PATH = __import__("re").compile(r"^/\?[^/\\]*\bseen=1\b[^/\\]*$")          # ...or a quote the bot sent (See the route)


def _return_to(nxt) -> str:
    return nxt if isinstance(nxt, str) and len(nxt) <= 2000 and (ORDER_PATH.match(nxt) or SEEN_PATH.match(nxt)) else "/"
QUOTE_LIMIT = 10            # quotes per customer per discord_quotes.LIMIT_WINDOW: a page of the site is one

app = FastAPI(title="Conserve Mass Hauling", docs_url=None, redoc_url=None, openapi_url=None)
# A key of its own (derived from SESSION_SECRET): a cookie signed here is never a valid cookie
# of the main app or the Orchard, and the other way round.
app.add_middleware(SessionMiddleware,
                   secret_key=app_key(settings.session_secret, "haul") if settings.session_secret else secrets.token_urlsafe(48),
                   session_cookie="haul_session", max_age=60 * 60 * 24 * 14, same_site="lax",
                   https_only=settings.link_base_url.strip().startswith("https://"))
app.mount("/static/fonts", StaticFiles(directory=STATIC / "fonts"), name="fonts")

# The few files of the main app these pages use; nothing else is served.
SHARED = {"css/ore.css": "text/css", "css/hauling-ore.css": "text/css", "css/haul-site.css": "text/css",
          "hauling-v2.js": "application/javascript", "tables.js": "application/javascript",
          "ui.js": "application/javascript", "tips.js": "application/javascript",
          "favicon.png": "image/png", "icon.png": "image/png", "eve-login.png": "image/png",
          "haul-login.js": "application/javascript", "haul-ship.webp": "image/webp", "conserve-mass-icon.png": "image/png",
          "css/hover-card.css": "text/css",
          "haul-order.js": "application/javascript"}


@app.get("/static/{name:path}")
def shared_static(name: str):
    if name not in SHARED:
        return Response(status_code=404)
    return FileResponse(STATIC / name, media_type=SHARED[name], headers={"Cache-Control": "public, max-age=86400"})


@app.middleware("http")
async def _headers(request: Request, call_next):
    from app.web import csp
    nonce, token = csp.start()
    try:
        resp = await call_next(request)
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Content-Security-Policy"] = csp.policy(nonce, "'none'")
        if request.url.scheme == "https":
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        if "cache-control" not in resp.headers:        # pages; static files set their own
            resp.headers["Cache-Control"] = "no-store"
        return resp
    finally:
        csp.end(token)


def _page(request: Request, name: str, **ctx):
    ctx["csrf"] = csrf_token(request)
    ctx["preview"] = request.session.get("preview")
    ctx["flash"] = request.session.pop("flash", None)
    return templates.TemplateResponse(request, name, ctx)


class _Out(Exception):
    pass


@app.exception_handler(_Out)
async def _to_login(request: Request, _exc: _Out):
    """Not signed in: to the sign-in page, remembering an order link (or a quote's See the
    route link) they opened, so the sign-in brings them straight back to it."""
    path = request.url.path
    if ORDER_PATH.match(path):
        request.session["next"] = path
    elif path == "/" and request.url.query and SEEN_PATH.match("/?" + request.url.query):
        request.session["next"] = "/?" + request.url.query
    return RedirectResponse("/login", status_code=303)


async def customer(request: Request, db: Session = Depends(get_db, scope="function")) -> HaulWebCustomer:
    """The signed-in customer. Their corporation is asked of EVE again every hour, so the
    price tier follows a corp change (if EVE can't be asked, the last known one stands)."""
    if request.session.get("preview"):                  # the owner, looking through this customer's eyes
        import time as _t
        if float(request.session["preview"].get("until", 0)) < _t.time():     # previews end by themselves
            request.session.clear()
            raise _Out()
        if request.method != "GET":
            from fastapi import HTTPException
            raise HTTPException(403, "Preview: nothing is sent while previewing")
        from app.services.hauling_v2 import preview
        return preview.customer_of(db, int(request.session["preview"]["id"]))
    who = request.session.get("customer")
    c = db.get(HaulWebCustomer, int(who["id"])) if who else None
    if c is None:
        request.session.pop("customer", None)
        raise _Out()
    if utcnow() - c.checked_at > portal.RECHECK:
        corp, alliance = await linking.affiliation(c.character_id)
        portal.remember(db, c.character_id, c.character_name, corp, alliance)
        db.commit()
    return c


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/login")
def login(request: Request):
    if request.session.get("customer"):
        return RedirectResponse("/", status_code=303)
    return _page(request, "haul_login.html", ready=settings.link_ready)


def _to_eve(request: Request, purpose: str) -> RedirectResponse:
    state = secrets.token_urlsafe(24)
    request.session["oauth_state"], request.session["oauth_for"] = state, purpose
    return RedirectResponse(portal.authorize_url(state), status_code=303)


@app.get("/auth/start")
def start(request: Request):
    if not settings.link_ready:
        return RedirectResponse("/login", status_code=303)
    return _to_eve(request, "login")


@app.post("/alt/start")
async def alt_start(request: Request, who: HaulWebCustomer = Depends(customer)):
    """Link an alt corporation: sign in with a character that is in it. The request then waits
    for the owner; nothing is linked on the customer's word."""
    form = await request.form()
    if not settings.link_ready or not same_token(form.get("csrf"), request.session.get("csrf")):
        return RedirectResponse("/", status_code=303)
    return _to_eve(request, "alt")


@app.get("/link/callback")
async def callback(request: Request, code: str = "", state: str = ""):
    """EVE sends every sign-in of this application here. One the site started carries the
    state kept in its session; anything else is the Discord bot's /link and goes to its page."""
    expected = request.session.get("oauth_state")
    if not expected or state != expected:
        return await link_routes.callback(request, code=code, state=state)
    request.session.pop("oauth_state", None)
    purpose = request.session.pop("oauth_for", "login")
    signed_in = request.session.get("customer")
    back = "/" if purpose == "alt" and signed_in else "/login"

    def say(msg: str, to: str = back):
        request.session["flash"] = msg
        return RedirectResponse(to, status_code=303)
    if not code:
        return say("That sign-in expired. Try again.")
    try:
        cid, name = await portal.who_signed_in(code)
    except portal.PortalError as e:
        log.warning("Hauling site sign-in failed: %s", e)
        return say("EVE sign-in didn't work. Try again.")
    corp, alliance = await linking.affiliation(cid)
    if purpose == "alt" and signed_in:
        corp_name = await portal.corp_name(corp) if corp else None
        with session_scope() as db:
            who = db.get(HaulWebCustomer, int(signed_in["id"]))
            if who is None:
                return say("Sign in again.", "/login")
            msg = portal.request_alt(db, who, cid, name, corp, corp_name)
        return say(msg, "/")
    with session_scope() as db:
        portal.remember(db, cid, name, corp, alliance)
    nxt = request.session.get("next")
    request.session.clear()                    # a fresh session for the sign-in: nothing from before it carries over
    request.session["customer"] = {"id": cid, "name": name}
    return RedirectResponse(_return_to(nxt), status_code=303)


@app.get("/preview")
def preview_start(request: Request, t: str = "", db: Session = Depends(get_db, scope="function")):
    """The owner's preview: a ticket signed by the main app opens the site as that customer,
    read-only, on the order it names. Anyone without a valid ticket goes to sign-in."""
    from app.services.hauling_v2 import preview
    got = preview.read(t, spend=True)
    if got is None:
        return RedirectResponse("/login", status_code=303)
    import time as _t
    cid, ref = got
    who = preview.customer_of(db, cid)
    request.session.clear()
    request.session["preview"] = {"id": cid, "name": who.character_name, "until": _t.time() + preview.PREVIEW_SECONDS}
    return RedirectResponse(f"/order/{ref}" if ORDER_REF.match(ref or "") else "/", status_code=303)


@app.get("/preview/exit")
def preview_exit(request: Request):
    request.session.clear()
    return Response("Preview closed. You can close this tab.", media_type="text/plain")


@app.post("/logout")
async def logout(request: Request):
    form = await request.form()
    if same_token(form.get("csrf"), request.session.get("csrf")):
        request.session.clear()
    return RedirectResponse("/login", status_code=303)


# The Discord bot's /link page (its start, pictures and confirm step) lives here too, so one
# tunnel serves both. Its callback is the route above.
app.include_router(link_routes.router)


def _form(request: Request) -> dict:
    q = request.query_params
    kind = q.get("kind") if q.get("kind") in dict(portal.KINDS) else "courier"
    pickups = board.pickups_text(q.getlist("ps")[:20], q.getlist("pv")[:20]) if "ps" in q else q.get("pickups", "")
    to, other = q.get("to", "").strip()[:64], False
    if to == "__other__":                              # Bulk's Destination: Other, and a system typed
        to, other = q.get("to_other", "").strip()[:64], True
    form = {"kind": kind, "frm": q.get("frm", "").strip()[:64], "to": to, "to_other": other,
            "m3": q.get("m3", "").strip()[:120], "collateral": q.get("collateral", "").strip()[:24],
            "janice": q.get("janice", "").strip()[:120], "pickups": pickups[:3000]}
    board.volume_or_link(form)
    return form


@app.get("/")
def home(request: Request, who: HaulWebCustomer = Depends(customer), db: Session = Depends(get_db, scope="function")):
    return _home(request, who, db)


def _home(request: Request, who: HaulWebCustomer, db: Session, order: dict | None = None):
    """The site's one page. With `order`, it opens on that order: its route on the map and the
    status tracker over it."""
    form = _form(request)
    avoid = ()                                           # rerouting is the owner's tool
    s = pricing.load_settings(db)
    tier, _discount = portal.tier_of(db, who)
    closed = portal.closed_to(db, who)
    got = {"card": None, "steps": [], "notes": [], "items": None, "pickup_facts": [], "error": None}
    asked = bool(form["to"] and (form["frm"] or form["pickups"]))
    rows = board.pickup_rows(form["pickups"])
    missing = [i for i, (name, amount) in enumerate(rows) if name and not amount] if form["kind"] == "bulk" else []
    need = ""
    if closed is None and asked and form["kind"] == "courier" and not form["collateral"]:
        got["error"] = "Collateral is required."
    elif closed is None and form["kind"] == "bulk" and (missing or (form["pickups"] and not rows)):
        need = "Required: m³ or Janice link"
    elif closed is None and asked and request.session.get("preview"):
        got["error"] = "Preview: quotes are off while you look as this customer."
    elif closed is None and asked:
        if discord_quotes.allow("quote", who.character_id, QUOTE_LIMIT):
            # seen=1: the bot's See the route link, a quote they already have; not counted again
            got = portal.quote(db, who, form, avoid=avoid, record=request.query_params.get("seen") != "1",
                               may_janice=lambda: discord_quotes.allow("janice", who.character_id, discord_quotes.JANICE_LIMIT))
            db.commit()
        else:
            got["error"] = discord_quotes.LIMIT_TEXT
    steps = got.pop("steps")                           # the flight steps stay here: only the map's legs go out
    pairs = [(k, v) for k, v in form.items() if v and k not in ("to_other", "janice")]
    from app.services import freight
    return _page(request, "haul.html", who=who, tier=portal.tier_label(tier), cherry=tier == pricing.TIER_CHERRY, closed=closed,
                 dest_other=True, collateral_required=True, form=form,
                 kinds=portal.KINDS, settings={"hubs": s.hubs}, systems=freight.fountain_names(db, limit=500),
                 pickup_rows=rows, missing=missing, need=need, query=urlencode(pairs),
                 map=portal.order_map(db, order) if order else portal.map_for(db, steps, s),
                 order=_order_out(order) if order else None, record=portal.history(db, who),
                 alts=portal.alt_corps_of(db, who), waiting=portal.waiting_of(db, who), **got)


ORDER_REF = __import__("re").compile(r"^[cbp][0-9]{1,19}$")
ORDER_KEYS = ("ref", "kind", "title", "stages", "at", "label", "done", "cancelled", "accept", "times", "facts", "price", "route")


def _order_out(o: dict) -> dict:
    """What of an order goes to the page: its stages, what the customer contracted and its
    price. A combined link (two jobs) carries each job's own, and the price of both."""
    if o["kind"] == "pair":
        return {"ref": o["ref"], "kind": "pair", "title": o["title"], "price": o["price"],
                "parts": [_order_out(p) for p in o["parts"]]}
    return {k: o.get(k) for k in ORDER_KEYS}


@app.get("/order/{ref}.json")
def order_json(ref: str, request: Request, map: int = 0, who: HaulWebCustomer = Depends(customer),
               db: Session = Depends(get_db, scope="function")):
    """Where one order stands, for the tracker to follow while it is open (`map=1` adds its
    route for the map). Only the customer's own."""
    o = portal.order(db, who, ref) if ORDER_REF.match(ref) else None
    if o is None:
        return Response(status_code=404)
    from fastapi.responses import JSONResponse
    out = _order_out(o)
    if map:
        out["map"] = portal.order_map(db, o)
    return JSONResponse(out)


@app.get("/order/{ref}")
def order_page(ref: str, request: Request, who: HaulWebCustomer = Depends(customer), db: Session = Depends(get_db, scope="function")):
    """The site opened on one order (the link a customer is sent). Someone else's order, or
    none, is simply not found."""
    o = portal.order(db, who, ref) if ORDER_REF.match(ref) else None
    if o is None:
        return Response("Not found", status_code=404)
    return _home(request, who, db, order=o)
