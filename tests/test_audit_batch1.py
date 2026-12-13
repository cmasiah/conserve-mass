"""Audit batch 1 (auth and the two public addresses): what was tightened stays tight."""
import asyncio
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tests.test_orchard import CORP, _sign_in, portal  # noqa: F401 (fixture)


def _csrf(page_text: str) -> str:
    import re
    m = re.search(r'name="csrf" value="([^"]+)"', page_text) or re.search(r'csrf["\']?\s*[:=]\s*["\']([^"\']+)', page_text)
    assert m, "no csrf token on the page"
    return m.group(1)


# ------------------------------------------------------------------ A5: sessions are checked again

def test_a_session_ends_when_its_character_is_gone_or_no_longer_allowed(db, monkeypatch):
    from app import security
    from app.config import get_settings
    from app.models import Character
    monkeypatch.undo()                                   # the real check, not conftest's stand-in
    assert security.session_still_valid({"character_id": 42}) is False          # never stored
    assert security.session_still_valid({"character_id": "x"}) is False
    db.add(Character(character_id=42, name="Boss", is_admin=True))
    db.commit()
    assert security.session_still_valid({"character_id": 42}) is True
    get_settings().admin_character_ids = "7"
    try:
        assert security.session_still_valid({"character_id": 42}) is False      # taken off ADMIN_CHARACTER_IDS
    finally:
        get_settings().admin_character_ids = ""
    db.get(Character, 42).is_admin = False
    db.commit()
    assert security.session_still_valid({"character_id": 42}) is False


def test_the_check_runs_on_a_timer_and_signs_the_session_out(db, monkeypatch):
    from starlette.requests import Request

    from app import security
    from app.main import app
    ok = {"v": True}
    monkeypatch.setattr(security, "session_still_valid", lambda user: ok["v"])

    async def login(request: Request):
        request.session["user"] = {"character_id": 1, "name": "Boss"}
        return {}
    app.add_api_route("/__test/b1-login", login)
    try:
        c = TestClient(app)
        c.get("/__test/b1-login")
        assert c.get("/system", follow_redirects=False).status_code == 200
        ok["v"] = False
        assert c.get("/system", follow_redirects=False).status_code == 200      # checked a moment ago: not again yet
        monkeypatch.setattr(security, "RECHECK_SECONDS", 0)
        gone = c.get("/system", follow_redirects=False)
        assert gone.status_code == 303 and gone.headers["location"] == "/login"
        ok["v"] = True
        assert c.get("/system", follow_redirects=False).status_code == 303      # signed out, not just refused once
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") != "/__test/b1-login"]


# ------------------------------------------------------------------ A8, A9, A13, A14

def test_each_use_of_the_secret_signs_with_its_own_key():
    from app.security import app_key, same_token
    assert app_key("s3cret", "orchard") != app_key("s3cret", "other") != "s3cret"
    assert app_key("s3cret", "orchard") == app_key("s3cret", "orchard")
    assert same_token("abc", "abc") and not same_token("abc", "abd")
    assert not same_token("", "") and not same_token(None, None) and not same_token("abc", None)


def test_a_token_made_out_to_another_eve_application_is_refused(monkeypatch):
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.esi import sso
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    class Keys:
        def get_signing_key_from_jwt(self, _tok):
            return type("K", (), {"key": key.public_key()})()
    monkeypatch.setattr(sso, "_jwks_client", Keys())
    iss = next(iter(sso.ISSUERS))

    def tok(aud):
        return jwt.encode({"sub": "CHARACTER:EVE:9", "name": "N", "aud": aud, "iss": iss}, key, algorithm="RS256")
    assert sso.claims_of(tok(["mine", "EVE Online"]), "mine")["name"] == "N"
    with pytest.raises(jwt.InvalidAudienceError):
        sso.claims_of(tok(["someone-elses-app", "EVE Online"]), "mine")


def test_go_back_never_points_off_the_app():
    from starlette.requests import Request

    from app.main import _back_url

    def back(ref):
        return _back_url(Request({"type": "http", "path": "/x", "query_string": b"", "method": "GET",
                                  "headers": [(b"host", b"app.test"), (b"referer", ref.encode())]}))
    assert back("http://app.test/hauls?a=1") == "/hauls?a=1"
    assert back("http://app.test//evil.example/x") == "/"
    assert back("http://evil.example/hauls") == "/"


def test_every_answer_carries_the_security_headers_even_the_link_gates_404(db, monkeypatch):
    from app.config import get_settings
    from app.main import app
    r = TestClient(app).get("/login")
    csp = r.headers["content-security-policy"]
    assert "frame-ancestors 'self'" in csp and "object-src 'none'" in csp and "form-action 'self' https://login.eveonline.com" in csp
    assert "strict-transport-security" not in r.headers                         # plain http: no HSTS
    assert "strict-transport-security" in TestClient(app, base_url="https://localhost").get("/login").headers
    s = get_settings()
    monkeypatch.setattr(s, "link_base_url", "https://link.example.test")
    refused = TestClient(app, base_url="https://link.example.test").get("/system", follow_redirects=False)
    assert refused.status_code == 404 and refused.headers["x-content-type-options"] == "nosniff"


# ------------------------------------------------------------------ the Orchard

def test_orchard_pages_are_not_cached_and_carry_the_headers(portal, db, monkeypatch):
    _sign_in(portal, monkeypatch)
    r = portal.get("/")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "max-age" in portal.get("/static/app.css").headers["cache-control"]   # files keep their own caching


def test_signing_in_starts_a_fresh_orchard_session(portal, db, monkeypatch):
    portal.get("/login")
    before = portal.cookies.get("orchard_session")
    _sign_in(portal, monkeypatch)
    assert portal.cookies.get("orchard_session") != before
    assert portal.get("/", follow_redirects=False).status_code == 200


def test_nobody_is_removed_while_the_corporation_is_unknown(portal, db, monkeypatch):
    from app.models import OrchardMember
    from app.services import orchard
    _sign_in(portal, monkeypatch)
    m = db.get(OrchardMember, 555)
    m.role, m.checked_at = "officer", m.checked_at - timedelta(hours=2)
    db.commit()
    monkeypatch.setattr(orchard, "home_corp_id", lambda _db: None)              # no corporation chosen right now
    assert portal.get("/", follow_redirects=False).status_code == 200
    db.expire_all()
    assert db.get(OrchardMember, 555).role == "officer"                         # still there, role kept
    monkeypatch.setattr(orchard, "home_corp_id", lambda _db: 4242)              # known, and it is another corp
    assert portal.get("/", follow_redirects=False).headers["location"] == "/login"
    db.expire_all()
    assert db.get(OrchardMember, 555) is None


def test_a_bad_request_body_is_refused_not_a_crash(portal, db, monkeypatch):
    _sign_in(portal, monkeypatch)
    token = _csrf(portal.get("/").text)
    assert portal.post("/order", content=b"not json", headers={"content-type": "application/json"}).status_code == 403
    assert portal.post("/order", json=["a", "list"]).status_code == 403
    assert portal.post("/bulk", json=[1]).status_code == 403
    for lines in ("oops", [5], [{"id": 9001, "runs": "x"}], [{"id": 9001, "runs": 10 ** 40}]):
        r = portal.post("/order", json={"csrf": token, "lines": lines})
        assert r.status_code in (200, 400), lines
    from app.models import OrchardOrder
    from sqlalchemy import select
    big = db.scalars(select(OrchardOrder)).all()[-1]
    assert big.lines[0].asked <= 100_000                                         # a huge number is capped, not stored


def test_one_member_cannot_flood_requests(portal, db, monkeypatch):
    from app.services import orchard
    _sign_in(portal, monkeypatch)
    token = _csrf(portal.get("/").text)
    monkeypatch.setattr(orchard, "ORDER_LIMIT", 2)
    send = lambda: portal.post("/order", json={"csrf": token, "lines": [{"id": 9001, "runs": 1}]})   # noqa: E731
    assert send().status_code == 200 and send().status_code == 200
    third = send()
    assert third.status_code == 400 and "Try again" in third.json()["error"]


def test_closed_is_read_from_the_database_only_now_and_then(portal, db, monkeypatch):
    from app.services import orchard
    reads = {"n": 0}
    real = orchard.closed

    def counting(d):
        reads["n"] += 1
        return real(d)
    monkeypatch.setattr(orchard, "closed", counting)
    for _ in range(5):
        portal.get("/login")
    assert reads["n"] == 1
    orchard.set_closed(db, True)                                                # switching it is seen at once
    db.commit()
    assert "closed" in portal.get("/login").text.lower()


# ------------------------------------------------------------------ the link page's code

def test_a_code_is_thrown_away_after_a_few_wrong_guesses_and_runs_out():
    from app.services.hauling_v2 import linking
    pin = linking.hold(1, "a#1", 9001, "Regular", 5001, None)
    assert len(pin) == 6 and linking.claim(2, pin) is None                      # another account's code is no use
    for _ in range(linking.CODE_TRIES):
        assert linking.claim(1, "ZZZZZZ") is None
    assert linking.claim(1, pin) is None                                        # gone after the wrong guesses
    pin = linking.hold(1, "a#1", 9001, "Regular", 5001, None)
    linking._PENDING[1]["until"] = 0
    assert linking.claim(1, pin) is None                                        # too old
    pin = linking.hold(1, "a#1", 9001, "Regular", 5001, None)
    assert linking.claim(1, pin)["character_name"] == "Regular"


def test_the_login_picture_is_drawn_off_the_event_loop_and_the_cache_drops_only_the_oldest(monkeypatch):
    import threading

    from app.services.hauling_v2 import login_card as lc
    seen = []
    monkeypatch.setattr(lc, "render", lambda face: seen.append(threading.current_thread()) or b"png")

    class NoNet:
        async def __aenter__(self):
            raise OSError("offline")

        async def __aexit__(self, *a):
            return False
    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: NoNet())
    lc._CACHE.clear()
    lc._CACHE.update({f"{i}:": (0.0, b"old") for i in range(500)})
    assert asyncio.run(lc.card("424242", "")) == b"png"
    assert seen and seen[0] is not threading.main_thread()
    assert len(lc._CACHE) == 500 and "0:" not in lc._CACHE and "499:" in lc._CACHE
    lc._CACHE.clear()
