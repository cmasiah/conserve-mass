import asyncio
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from app.config import APP_NAME, APP_VERSION, get_settings
from app.db import engine, is_locked_error, utcnow
from app.discord_bot import bot
from app.esi.client import close_client
from app.jobs import scheduler
from app.logbuffer import setup_logging
from app.services import mfg
from app.security import LoginRequired
from app.web.routes import manufacturing as mfg_routes
from app.web.routes import planner as planner_routes
from app.web.routes import workspace as workspace_routes
from app.web.routes import market as market_routes, wallet as wallet_routes
from app.web.routes import discord_page as discord_page_routes
from app.web.routes import assets as assets_routes, auth, jump as jump_routes, industry, logs, pages, settings as settings_routes
from app.web.routes import bulk as bulk_routes
from app.services import imgcache
from app.web.routes import cherry as cherry_routes
from app.web.routes import img as img_routes
from app.web.routes import invention as invention_routes
from app.web.routes import hauls as hauls_routes
from app.web.routes import hauling_v2 as hauling_v2_routes
from app.web.routes import link as link_routes
from app.web.templating import templates

settings = get_settings()
setup_logging(settings)
log = logging.getLogger("conserve-mass")


def _start_orchard():
    """The Orchard (Cherry Orchard for corp mates) on its own port, serving only itself. Off
    until its ORCHARD_* settings are filled in."""
    if not settings.orchard_ready:
        return None
    import uvicorn
    from app.orchard_app import app as orchard_app
    server = uvicorn.Server(uvicorn.Config(orchard_app, host="0.0.0.0", port=settings.orchard_port,
                                           proxy_headers=True, log_config=None,     # trusted proxies: FORWARDED_ALLOW_IPS, as for the main app
                                           access_log=False))
    server.install_signal_handlers = lambda: None       # the main server owns the signals
    log.info("Orchard listening on port %s (%s)", settings.orchard_port, settings.orchard_root)
    return server, asyncio.get_running_loop().create_task(server.serve())


def _start_haul():
    """The customer hauling site and the /link page on a port of their own, serving only
    themselves. Off until the LINK_* settings are filled in (it signs in with that application)."""
    if not settings.link_ready:
        return None
    import uvicorn
    from app.haul_app import app as haul_app
    server = uvicorn.Server(uvicorn.Config(haul_app, host="0.0.0.0", port=settings.haul_port,
                                           proxy_headers=True, log_config=None, access_log=False))
    server.install_signal_handlers = lambda: None       # the main server owns the signals
    log.info("Hauling site listening on port %s (%s)", settings.haul_port, settings.link_root)
    return server, asyncio.get_running_loop().create_task(server.serve())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    missing = settings.missing_required()
    if missing:
        log.error("Missing required settings: %s — the UI will show setup help.", ", ".join(missing))
    log.info("%s %s starting (config dir %s)", APP_NAME, APP_VERSION, settings.config_dir)
    if settings.secret_weak:
        log.error("SESSION_SECRET is shorter than 32 characters. The Orchard, the hauling site and the Discord login page stay "
                  "off until it is longer (see .env.example for a command that makes one).")
    if not settings.esi_contact:
        log.warning("ESI_CONTACT is empty. CCP asks every app to send a contact email in its "
                    "User-Agent so they can reach you before throttling or banning it.")
    log.info("ESI User-Agent: %s", settings.user_agent)
    imgcache.start(asyncio.get_running_loop())
    scheduler.start()
    bot.start_background()
    warm = asyncio.get_running_loop().run_in_executor(None, mfg.warm_caches)
    sides = [x for x in (_start_orchard(), _start_haul()) if x is not None]
    yield
    for server, task in sides:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=5)
        except Exception:  # noqa: BLE001 — shutting down anyway
            task.cancel()
    warm.cancel()
    scheduler.shutdown()
    await bot.stop()
    await close_client()
    await imgcache.close()


app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)      # no list of every address, signed in or not
# No SESSION_SECRET: sign with a key made up for this run, never a fixed one (a known key
# lets anyone forge a login cookie). Sessions then end at each restart until it is set.
_session_key = settings.session_secret or secrets.token_urlsafe(48)


class SecurityHeaders:
    """Every response: no framing by other sites, no content sniffing, no referrer to
    outside links. Pure ASGI, so streaming and static files are untouched."""
    # Content-Security-Policy is per request (app/web/csp.py: scripts need this request's nonce).
    HEADERS = ((b"x-frame-options", b"SAMEORIGIN"),
               (b"x-content-type-options", b"nosniff"),
               (b"referrer-policy", b"same-origin"))
    HSTS = (b"strict-transport-security", b"max-age=31536000")

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        from app import timing
        from app.web import csp
        nonce, token = csp.start()
        # How long the page took and where (see app/timing.py). Not for static files, and
        # not for the link page, the one address that may be open to the internet.
        timed = None if scope.get("path", "").startswith(("/static/", "/link")) else timing.begin()

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _v in headers}
                headers += [(k, v) for k, v in self.HEADERS if k not in present]
                if timed is not None:
                    headers.append((b"server-timing", timed[0].header().encode("latin-1", "replace")))
                if b"content-security-policy" not in present:
                    headers.append((b"content-security-policy", csp.policy(nonce).encode()))
                if scope.get("scheme") == "https" and self.HSTS[0] not in present:
                    headers.append(self.HSTS)
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.inner(scope, receive, send_with_headers)
        finally:
            csp.end(token)
            if timed is not None:
                timing.end(timed[1])


class LinkHostOnly:
    """The public link address (a tunnel) shows the link page and nothing else. A request
    that arrives under that host name gets /link, its callback and the static files; every
    other address answers 404 there, so the rest of the app is not reachable from outside
    even if the tunnel forwards everything."""
    OPEN = ("/static/css/", "/static/fonts/", "/static/icon.png", "/static/favicon.png")

    def __init__(self, inner):
        self.inner = inner

    @staticmethod
    def hosts() -> tuple[str | None, str | None]:
        """(the public link host, the app's own host); the first is None when linking has no
        address of its own."""
        from urllib.parse import urlparse
        s = get_settings()
        link, own = urlparse(s.link_base_url).hostname, urlparse(s.base_url).hostname
        return (link.lower() if link and link != own else None), (own.lower() if own else None)

    # Headers a tunnel or proxy adds: a request carrying one did not come straight from the LAN.
    FORWARDED = (b"cf-ray", b"cf-connecting-ip", b"x-forwarded-for", b"x-forwarded-host", b"forwarded",
                 b"x-real-ip", b"via")

    @classmethod
    def inside(cls, asked: str, own: str | None, headers: dict, path: str) -> bool:
        """Only a request addressed to the app's own name (or one listed in TRUSTED_HOSTS) is
        inside. A bare IP address counts too when nothing forwarded it (the Unraid WebUI
        button, the container's own health check). Everything else is outside: an alias, a
        trailing dot or a rewritten host must not open the rest of the app."""
        import ipaddress
        asked = asked.rstrip(".")
        if asked and (asked == own or asked in get_settings().trusted_host_set):
            return True
        if any(h in headers for h in cls.FORWARDED):
            return False
        if asked == "localhost":
            return path == "/healthz"
        try:
            ip = ipaddress.ip_address(asked.strip("[]"))
        except ValueError:
            return False
        return ip.is_private or ip.is_loopback

    async def __call__(self, scope, receive, send):
        link, own = self.hosts() if scope["type"] == "http" else (None, None)
        if link:
            headers = dict(scope.get("headers") or [])
            host = headers.get(b"host", b"").decode("latin-1").lower()
            asked = host.rsplit(":", 1)[0] if host.count(":") == 1 or "]:" in host else host
            path = scope.get("path", "")
            outside = not self.inside(asked, own, headers, path)
            ok = path == "/link" or path.startswith("/link/") or path.startswith(self.OPEN)
            if outside and (not ok or ".." in path or "\\" in path or "%" in path):     # no climbing out of the open folders
                await send({"type": "http.response.start", "status": 404,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                await send({"type": "http.response.body", "body": b"Not found"})
                return
        await self.inner(scope, receive, send)


app.add_middleware(LinkHostOnly)
app.add_middleware(
    SessionMiddleware,
    secret_key=_session_key,
    session_cookie="cmass_session",
    max_age=60 * 60 * 24 * 14,
    same_site="lax",
    https_only=settings.base_url.startswith("https://"),
)
app.add_middleware(SecurityHeaders)      # every answer gets the headers
# Pages, stylesheets and scripts go out compressed (about a fifth of their size); pictures and
# fonts are left alone, they are compressed already. Added last = outermost.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)


class VersionedStatic(StaticFiles):
    """Static files with a cache lifetime. Every stylesheet and script is asked for with
    ?v=<this build>, so that address never changes its content: the browser may keep it for a
    year and not ask again (before, each of the 11 to 19 files of a page was re-checked on
    every page load). Fonts and pictures carry no version and are kept for a day. Anything
    else is checked each time, as it was."""
    FOREVER = "public, max-age=31536000, immutable"
    A_DAY = "public, max-age=86400"
    KEPT = (".woff2", ".woff", ".ttf", ".otf", ".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico", ".gif")

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 206, 304):
            from urllib.parse import parse_qs
            versioned = bool(parse_qs(scope.get("query_string", b"").decode("latin-1")).get("v"))
            response.headers["Cache-Control"] = (self.FOREVER if versioned else
                                                 self.A_DAY if path.lower().endswith(self.KEPT) else "no-cache")
        return response


app.mount("/static", VersionedStatic(directory=Path(__file__).parent / "web" / "static"),
          name="static")


@app.exception_handler(LoginRequired)
async def _login_required(_request: Request, _exc: LoginRequired):
    return RedirectResponse("/login", status_code=303)


# ------------------------------------------------------------------ error pages
# Instead of a bare "Internal Server Error": say what happened and link back to where
# you were. error.html needs no session or database, so it renders even mid-outage.

def _back_url(request: Request) -> str:
    """Where 'Go back' should point: the page you came from, if it's this app."""
    ref = request.headers.get("referer") or ""
    host = request.headers.get("host") or ""
    if ref and host:
        from urllib.parse import urlsplit
        parts = urlsplit(ref)
        if (parts.netloc == host and parts.path.startswith("/") and not parts.path.startswith("//")
                and "\\" not in parts.path and parts.path != request.url.path):
            return parts.path + (f"?{parts.query}" if parts.query else "")
    return "/"


def error_page(request: Request, status: int, *, icon: str, title: str, message: str,
               hint: str = ""):
    if "text/html" not in request.headers.get("accept", "text/html"):
        return JSONResponse({"error": title, "detail": message}, status_code=status)
    is_get = request.method in ("GET", "HEAD")
    if not is_get:
        hint = (hint + " " if hint else "") + "Nothing was saved, so it's safe to submit again."
    back = _back_url(request)
    return templates.TemplateResponse(request, "error.html", {
        "status": status, "icon": icon, "title": title, "message": message, "hint": hint,
        "retry_url": str(request.url.path) + (f"?{request.url.query}" if request.url.query
                                               else "") if is_get else None,
        "back_url": back, "back_label": "Go back" if back != "/" else "Home",
        "when": f"{utcnow():%Y-%m-%d %H:%M:%S}",
    }, status_code=status)


# A POST-only page opened with GET (refreshing after a form, the back button, a restart
# mid-click): go to the page it belongs to instead of a bare "Method Not Allowed".
GET_HOMES: dict[str, str] = {}


def _get_home(path: str) -> str:
    if path in GET_HOMES:
        return GET_HOMES[path]
    from starlette.routing import Match
    parts = path.rstrip("/").split("/")
    while len(parts) > 1:
        parts.pop()
        cand = "/".join(parts) or "/"
        scope = {"type": "http", "path": cand, "method": "GET"}
        if any(r.matches(scope)[0] == Match.FULL for r in app.routes if hasattr(r, "matches")):
            return cand
    return "/"


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    if (exc.status_code == 405 and request.method in ("GET", "HEAD")
            and "text/html" in request.headers.get("accept", "")):
        return RedirectResponse(_get_home(request.url.path), status_code=303)
    return await http_exception_handler(request, exc)


@app.exception_handler(OperationalError)
async def _db_error(request: Request, exc: OperationalError):
    if is_locked_error(exc):
        log.warning("Database busy on %s %s: %s", request.method, request.url.path, exc.orig)
        return error_page(
            request, 503, icon="⏳", title="The database was busy",
            message="A background sync was saving at the same moment. "
                    "This usually clears in a second or two.",
            hint="If it keeps happening, check the logs for the sync that's holding it up.")
    log.error("Database error on %s %s", request.method, request.url.path, exc_info=exc)
    return error_page(request, 500, icon="⚠️", title="Database error",
                      message="The database refused that request. The details are in the logs.")


@app.exception_handler(Exception)
async def _server_error(request: Request, exc: Exception):
    # Starlette still logs the full traceback after this returns.
    return error_page(request, 500, icon="⚠️", title="Something went wrong",
                      message=f"The page hit an unexpected error ({type(exc).__name__}). "
                              "The details are in the logs.")


@app.get("/healthz", include_in_schema=False)
def healthz():
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return JSONResponse({"status": "ok", "version": APP_VERSION})


app.include_router(auth.router)
app.include_router(cherry_routes.router)
app.include_router(img_routes.router)
app.include_router(invention_routes.router)
app.include_router(hauling_v2_routes.router)
app.include_router(link_routes.router)       # public: the customer link page
app.include_router(hauls_routes.router)  # Hauls page + bulk job page (before bulk/pages)
app.include_router(bulk_routes.router)   # before pages: /contracts/bulk vs /contracts/{id}
app.include_router(pages.router)
app.include_router(logs.router)
app.include_router(industry.router)
app.include_router(assets_routes.router)
app.include_router(mfg_routes.router)
app.include_router(planner_routes.router)
app.include_router(workspace_routes.router)
app.include_router(workspace_routes.overview)
app.include_router(market_routes.router)
app.include_router(wallet_routes.router)
from app.web.routes import game as game_routes  # noqa: E402
app.include_router(game_routes.router)
app.include_router(jump_routes.router)
app.include_router(settings_routes.router)
app.include_router(discord_page_routes.router)
