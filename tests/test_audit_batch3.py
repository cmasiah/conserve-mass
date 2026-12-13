"""Audit batch 3 (ESI, tokens, the scheduler)."""
import asyncio
import sqlite3
from datetime import timedelta

import httpx
import pytest

from tests.test_audit_smoke import esi  # noqa: F401 (fixture)


# ------------------------------------------------------------------ N1: what counts as a revoked token

def test_only_invalid_grant_means_the_character_must_log_in_again(monkeypatch):
    from app.esi import sso
    reply = {}

    class Fake:
        def __init__(self, **_k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, *_a, **_k):
            return reply["r"]
    monkeypatch.setattr(sso.httpx, "AsyncClient", Fake)
    for r in (httpx.Response(401, json={"error": "invalid_client"}),          # the app's own secret is wrong
              httpx.Response(400, json={"error": "invalid_request"}),
              httpx.Response(400, text="<html>bad gateway</html>"),
              httpx.Response(503, text="down")):
        reply["r"] = r
        with pytest.raises(sso.SSOError) as e:
            asyncio.run(sso.refresh("r"))
        assert not isinstance(e.value, sso.TokenRevoked), r.status_code
    reply["r"] = httpx.Response(400, json={"error": "invalid_grant", "error_description": "Invalid refresh token."})
    with pytest.raises(sso.TokenRevoked):
        asyncio.run(sso.refresh("r"))


def _stale_token(db, cid=7):
    from app.db import utcnow
    from app.models import Character, EsiToken
    from app.security import encrypt
    db.add(Character(character_id=cid, name="Pilot"))
    db.add(EsiToken(character_id=cid, refresh_token_enc=encrypt("r"), access_token_enc=encrypt("a"),
                    access_expires_at=utcnow() - timedelta(minutes=5), scopes="", is_valid=True))
    db.commit()


def test_a_wrong_client_secret_leaves_every_token_valid(db, monkeypatch):
    from app.esi import client as esi_client, sso
    from app.models import EsiToken
    _stale_token(db)

    async def refused(_refresh_token):
        raise sso.SSOError("SSO token request failed: 401")
    monkeypatch.setattr(sso, "refresh", refused)
    with pytest.raises(esi_client.EsiError):
        asyncio.run(esi_client.access_token(db, 7))
    assert db.get(EsiToken, 7).is_valid is True


# ------------------------------------------------------------------ N2, N7: saving and reading tokens

def test_a_new_token_pair_is_saved_even_when_the_database_is_busy_at_first(db, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from app.db import utcnow
    from app.esi import client as esi_client, sso
    from app.models import EsiToken
    from app.security import decrypt
    _stale_token(db)

    async def fresh(_refresh_token):
        return sso.TokenResult(access_token="new-a", refresh_token="new-r", expires_at=utcnow() + timedelta(minutes=20),
                               character_id=7, character_name="Pilot", scopes=["s"])

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(sso, "refresh", fresh)
    monkeypatch.setattr(esi_client.asyncio, "sleep", no_sleep)
    real, fails = db.commit, [2]

    def busy_twice():
        if fails[0]:
            fails[0] -= 1
            raise OperationalError("UPDATE", {}, sqlite3.OperationalError("database is locked"))
        return real()
    monkeypatch.setattr(db, "commit", busy_twice)
    assert asyncio.run(esi_client.access_token(db, 7)) == "new-a"
    monkeypatch.undo()
    db.expire_all()
    assert decrypt(db.get(EsiToken, 7).refresh_token_enc) == "new-r"             # the replaced refresh token was kept


def test_a_changed_encryption_key_reads_as_no_token_not_a_crash(db, monkeypatch):
    from app.esi import client as esi_client
    from app.models import EsiToken
    _stale_token(db)

    def wrong_key(_v):
        raise RuntimeError("Could not decrypt stored token")
    monkeypatch.setattr(esi_client, "decrypt", wrong_key)
    with pytest.raises(esi_client.NoValidToken):
        asyncio.run(esi_client.access_token(db, 7))
    assert db.get(EsiToken, 7).is_valid is True                                  # the key put back: works again


# ------------------------------------------------------------------ N3, N4, N8: one pause for the whole app

def test_a_slow_down_from_ccp_pauses_every_call_and_the_last_try_does_not_wait(esi):  # noqa: F811
    calls = []

    def limited(request):
        calls.append(request.url.path)
        return httpx.Response(429, headers={"Retry-After": "5"})
    client_ = esi(limited)
    with pytest.raises(client_.EsiError) as e:
        asyncio.run(client_.get("/a"))
    assert e.value.status == 429 and len(calls) == 4
    assert len(esi.slept) == 3 and all(5 < s <= 6 for s in esi.slept)             # no wait after the fourth answer
    esi.slept.clear()
    ok = esi(lambda request: httpx.Response(200, json=[1]))
    assert asyncio.run(ok.get("/b")) == [1]                                       # another call waits out the same pause
    assert len(esi.slept) == 1 and 5 < esi.slept[0] <= 6


def test_a_long_pause_fails_calls_at_once_instead_of_hanging(esi):  # noqa: F811
    calls = []

    def limited(request):
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "600"})
    client_ = esi(limited)
    for _ in range(2):
        with pytest.raises(client_.EsiError) as e:
            asyncio.run(client_.get("/a"))
        assert e.value.status == 503 and "paused" in str(e.value)
    assert len(calls) == 1 and esi.slept == []                                    # asked once, then nobody asks or waits
    client_.clear_pause()
    low = esi(lambda request: httpx.Response(200, json=[1], headers={"X-ESI-Error-Limit-Remain": "5",
                                                                     "X-ESI-Error-Limit-Reset": "30"}))
    assert asyncio.run(low.get("/b")) == [1] and esi.slept == []                  # the answer in hand is used...
    assert asyncio.run(low.get("/b")) == [1] and 30 < esi.slept[0] <= 31          # ...the next call waits


# ------------------------------------------------------------------ N6: pages from two refreshes of a list

def test_pages_from_two_refreshes_are_read_again_from_the_start(db, esi):  # noqa: F811
    from email.utils import format_datetime

    from app.db import utcnow
    now = utcnow()
    old = {"X-Pages": "2", "Expires": format_datetime(now, usegmt=True),
           "Last-Modified": format_datetime(now - timedelta(minutes=5), usegmt=True)}
    new = {"X-Pages": "2", "Expires": format_datetime(now + timedelta(minutes=5), usegmt=True),
           "Last-Modified": format_datetime(now, usegmt=True)}
    replies = iter([httpx.Response(200, json=["old-1"], headers=old),             # page 1 before CCP's refresh
                    httpx.Response(200, json=["new-2"], headers=new),             # page 2 after it
                    httpx.Response(200, json=["new-1"], headers=new),
                    httpx.Response(200, json=["new-2"], headers=new)])
    client_ = esi(lambda request: next(replies))
    res = asyncio.run(client_.get_cached_paged(db, "t:paged", "/x"))
    assert res.data == ["new-1", "new-2"]
    plain = iter([httpx.Response(200, json=[1], headers={"X-Pages": "2"}), httpx.Response(200, json=[2])])
    client_ = esi(lambda request: next(plain))
    assert asyncio.run(client_.get_cached_paged(db, "t:plain", "/y")).data == [1, 2]   # no headers: read as before


# ------------------------------------------------------------------ N5, N10

def test_the_static_data_is_saved_off_the_event_loop_and_syncs_are_spread_out():
    import inspect

    from app.jobs import scheduler
    from app.services import sde
    assert "await asyncio.to_thread(store," in inspect.getsource(sde.import_sde)
    assert scheduler._every(minutes=60).jitter == 30 and scheduler._every(seconds=60).jitter == 6
    assert scheduler._every(seconds=5).jitter is None
    assert "IntervalTrigger(" not in inspect.getsource(scheduler.start)
