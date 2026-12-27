"""The app under real load: a real server with real threads, not the test client.

The test client runs one request at a time, so it can never show what happened on
27 December 2026: a burst of page loads left every pooled database connection held by a
request that was waiting for a second one, the scheduler's jobs then waited for a connection
on the event loop, and nothing answered again until a restart."""
import asyncio
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.test_characters import client, seeded      # noqa: F401 (fixtures)
from tests.test_manufacturing import _as_logged_in_pilot   # noqa: F401  (pages run as the test pilot)

PAGES = ["/", "/industry/build/plan", "/industry/build/buy", "/industry/build/build", "/industry/build/sell",
         "/hauling-v2", "/contracts", "/industry/assets", "/industry/manufacturing", "/cherry", "/characters",
         "/industry/slots", "/wallet", "/system", "/jump", "/industry/planner/reactions"]


@pytest.fixture()
def server(client, seeded, monkeypatch):
    """The app on a real port, signed in, with a build on the list and started."""
    import uvicorn
    from app.main import app
    from tests.test_manufacturing import _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two"})
    seeded.commit()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            httpx.get(base + "/healthz", timeout=1)
            break
        except httpx.HTTPError:
            time.sleep(0.05)
    me = httpx.Client(base_url=base, timeout=20)
    me.get("/__test/login")
    try:
        yield base, port, me
    finally:
        srv.should_exit = True
        thread.join(timeout=5)


def test_a_burst_of_page_loads_and_dropped_ones_never_freeze_the_app(server, seeded):
    """Sixty page loads at the same moment all answer, the scheduler's kind of work on the
    event loop never waits for a connection meanwhile, and requests dropped half way (a click
    away from a page still loading) leave nothing held."""
    from app.db import engine, session_scope
    from app.main import app
    from app.models import Setting
    base, port, me = server
    loop_job = {"longest": 0.0, "runs": 0, "failed": 0}

    async def start_job():                     # what every scheduled job does: database work on the event loop
        async def job():
            while True:
                t = time.perf_counter()
                try:
                    with session_scope() as db:
                        db.merge(Setting(key="test:loop-job", value=str(loop_job["runs"])))
                        db.commit()
                    loop_job["runs"] += 1
                except Exception:               # noqa: BLE001 — counted, and failed below
                    loop_job["failed"] += 1
                loop_job["longest"] = max(loop_job["longest"], time.perf_counter() - t)
                await asyncio.sleep(0.05)
        app.state.test_job = asyncio.get_running_loop().create_task(job())
        return {"ok": True}
    app.add_api_route("/__test/loop-job", start_job)
    assert me.get("/__test/loop-job").json() == {"ok": True}

    def load(path):
        try:
            return httpx.get(base + path, cookies=me.cookies, timeout=20).status_code
        except httpx.HTTPError as e:
            return type(e).__name__
    t0 = time.time()
    with ThreadPoolExecutor(60) as ex:
        codes = list(ex.map(load, (PAGES * 4)[:60]))
    assert codes == [200] * 60, {c: codes.count(c) for c in set(codes)}
    assert time.time() - t0 < 20

    cookie = "; ".join(f"{k}={v}" for k, v in me.cookies.items())

    def drop(path):                            # ask, and hang up without reading the answer
        with socket.create_connection(("127.0.0.1", port), timeout=5) as k:
            k.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nCookie: {cookie}\r\n\r\n".encode())
    with ThreadPoolExecutor(12) as ex:
        list(ex.map(drop, PAGES * 3))
    t0 = time.time()
    assert me.get("/").status_code == 200 and time.time() - t0 < 15
    for _ in range(100):                       # every connection comes back
        if engine.pool.checkedout() == 0:
            break
        time.sleep(0.1)
    app.state.test_job.cancel()
    assert engine.pool.checkedout() == 0, engine.pool.status()
    assert loop_job["failed"] == 0 and loop_job["runs"] > 5
    assert loop_job["longest"] < 3, loop_job      # it waited on SQLite's own lock at most, never on the pool


def test_the_pool_has_no_ceiling_and_every_route_hands_its_session_back_before_answering():
    """The two settings the fix rests on, so neither is undone by accident: the pool gives a
    connection to whoever asks, and no route leaves its session open while the answer is sent."""
    import re
    from pathlib import Path

    from fastapi.routing import iter_route_contexts

    from app.db import SessionLocal, engine, get_db
    from app.haul_app import app as haul_app
    from app.main import app
    from app.orchard_app import app as orchard_app
    assert engine.pool._max_overflow == -1 and engine.pool._timeout <= 5
    held = [SessionLocal() for _ in range(40)]                 # far more than the old limit of 15
    try:
        t0 = time.time()
        for s in held:
            s.connection()                                     # each takes a connection and keeps it
        with SessionLocal() as one_more:
            one_more.connection()
        assert time.time() - t0 < 5 and engine.pool.checkedout() >= 40
    finally:
        for s in held:
            s.close()
    assert engine.pool.checkedout() == 0

    src = "\n".join(p.read_text() for p in Path("app").rglob("*.py"))
    assert re.findall(r"Depends\(get_db(?!, scope=\"function\"\))", src) == []      # never the default scope

    def uses(dependant, found):
        for d in dependant.dependencies:
            if d.call is get_db:
                found.append(d.scope)
            uses(d, found)
    checked = 0
    for site in (app, orchard_app, haul_app):
        for ctx in iter_route_contexts(site.routes):
            dep = getattr(ctx.original_route, "dependant", None)
            if dep is None:
                continue
            scopes: list = []
            uses(dep, scopes)
            assert all(s == "function" for s in scopes), (ctx.path, scopes)
            checked += bool(scopes)
    assert checked > 150


def test_the_reactions_page_saves_the_jobs_it_counts(client, seeded, monkeypatch):
    """The page counted newly installed jobs towards started builds and then never saved it:
    the write lock was held for the whole page and the count thrown away. It is saved at once."""
    from datetime import timedelta
    from app.db import utcnow
    from app.models import IndustryJob
    from app.services import planner
    from tests.test_manufacturing import PART, _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    client.post("/industry/planner/start", data={"csrf": csrf, "name": "Two"})
    now = utcnow()
    seeded.add(IndustryJob(job_id=881, owner_type="character", owner_id=1, installer_id=1, activity_id=1,
                           blueprint_type_id=PART + 1000, product_type_id=PART, runs=5, status="active",
                           start_date=now + timedelta(minutes=1), end_date=now + timedelta(days=2)))
    seeded.commit()
    assert "881" not in planner.started(seeded)[0]["seen"]
    assert client.get("/industry/planner/reactions").status_code == 200
    seeded.expire_all()
    assert "881" in planner.started(seeded)[0]["seen"]
