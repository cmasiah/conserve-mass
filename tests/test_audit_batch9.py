"""Audit batch 9 (front end): scripts run only with this request's nonce, no inline handlers,
one copy helper, links in notifications stay on the site."""
import re
from pathlib import Path

from fastapi.testclient import TestClient

from tests.test_characters import client  # noqa: F401 (fixture)
from tests.test_db_locking import seeded  # noqa: F401 (fixture)

ROOT = Path(__file__).resolve().parents[1]
PAGES = ("/", "/characters", "/industry/slots", "/industry/jobs", "/industry/blueprints", "/industry/assets",
         "/industry/materials", "/industry/manufacturing", "/industry/manufacturing?tab=settings",
         "/industry/manufacturing?tab=prices", "/contracts", "/hauling-v2", "/hauling-v2/setup", "/jump",
         "/wallet", "/system", "/logs", "/cherry", "/settings/notifications")
SCRIPT = re.compile(r"<script\b([^>]*)>", re.I)


def _nonce(resp) -> str:
    m = re.search(r"script-src 'self' 'nonce-([^']+)'", resp.headers["content-security-policy"])
    assert m, resp.headers["content-security-policy"]
    return m.group(1)


def test_every_inline_script_carries_this_requests_nonce(client):  # noqa: F811
    seen = set()
    for path in PAGES:
        r = client.get(path)
        if r.status_code != 200 or "text/html" not in r.headers.get("content-type", ""):
            continue
        n = _nonce(r)
        assert n not in seen, "a nonce must never repeat"
        seen.add(n)
        csp = r.headers["content-security-policy"]
        assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0], path
        for attrs in SCRIPT.findall(r.text):
            if "src=" in attrs:
                continue
            assert f'nonce="{n}"' in attrs, (path, attrs)
    assert len(seen) >= 10


def test_no_inline_event_handlers_are_left():
    bad = []
    for p in list((ROOT / "app/web/templates").rglob("*.html")) + list((ROOT / "app/web/static").rglob("*.js")):
        for m in re.finditer(r"""\son(click|submit|change|input|error|load|mouseover|keydown|keyup)\s*=\s*["']""", p.read_text()):
            bad.append(f"{p.relative_to(ROOT)}: on{m.group(1)}")
    assert not bad, bad


def test_the_orchard_sends_its_own_nonce_and_forbids_framing(db):
    from app.orchard_app import app
    r = TestClient(app).get("/login")
    csp = r.headers["content-security-policy"]
    assert "'nonce-" in csp and "frame-ancestors 'none'" in csp and "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]


def test_one_copy_helper_with_the_plain_http_fallback():
    ui = (ROOT / "app/web/static/ui.js").read_text()
    assert "window.cmassCopy" in ui and "execCommand('copy')" in ui and "isSecureContext" in ui
    for f in ("app/web/static/ore-industry.js", "app/web/templates/hauling_v2_job.html", "app/web/static/hauling-v2.js"):
        s = (ROOT / f).read_text()
        assert "navigator.clipboard" not in s and "cmassCopy" in s, f


def test_notification_links_stay_on_the_site():
    from app.web.templating import _note_path
    assert _note_path("https://app.example/contracts/5?x=1") == "/contracts/5?x=1"
    assert _note_path("https://app.example//evil.example/a") == "/evil.example/a"
    assert _note_path("") == "/"


def test_unused_static_files_are_gone():
    for f in ("tabletools.js", "bulk.js", "icon.svg", "manufacturing.js", "manufacturing.css"):     # (the last two: the old Manufacturing page)
        assert not (ROOT / "app/web/static" / f).exists()
    assert (ROOT / "app/web/static/fonts/Rajdhani-OFL.txt").exists()          # the fonts' licence ships with them


def test_orchard_pages_give_their_scripts_the_nonce(db, monkeypatch):
    from tests.test_orchard import _sign_in, _world
    from app.orchard_app import app
    _world(db)
    with TestClient(app) as portal:
        _sign_in(portal, monkeypatch)
        for path in ("/", "/orders"):
            r = portal.get(path)
            assert r.status_code == 200, path
            n = _nonce(r)
            inline = [a for a in SCRIPT.findall(r.text) if "src=" not in a]
            assert inline and all(f'nonce="{n}"' in a for a in inline), path


def test_the_notifications_page_saves_the_time_zone_from_its_own_form():
    page = (ROOT / "app/web/templates/settings_notifications.html").read_text()
    tz = page[page.index("First visit: remember this browser's time zone"):]
    assert "form.querySelector" not in tz and "#notify-form [name=csrf]" in tz
