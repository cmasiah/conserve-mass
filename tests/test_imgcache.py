import asyncio
import os
import time

import httpx
import pytest

from app.services import imgcache
from tests.test_cherry import client  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "config_dir", tmp_path)
    imgcache._neg.clear(); imgcache._inflight.clear()
    imgcache._total = None
    yield


def _fake(monkeypatch, handler):
    imgcache._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    imgcache._sem = asyncio.Semaphore(4)


def test_fetch_once_then_disk(monkeypatch):
    calls = []
    def h(req):
        calls.append(str(req.url)); return httpx.Response(200, content=PNG)
    _fake(monkeypatch, h)
    async def go():
        a = await asyncio.gather(*(imgcache.get("types", 1, "icon", 64) for _ in range(5)))
        b = await imgcache.get("types", 1, "icon", 64)
        return a, b
    a, b = asyncio.run(go())
    assert len(calls) == 1 and all(p == b for p in a) and b.read_bytes() == PNG


def test_rejects_non_images_and_big_files_and_remembers(monkeypatch):
    calls = []
    def h(req):
        calls.append(1)
        return httpx.Response(200, content=b"<html>nope</html>")
    _fake(monkeypatch, h)
    async def go():
        return await imgcache.get("types", 2, "icon", 64), await imgcache.get("types", 2, "icon", 64)
    assert asyncio.run(go()) == (None, None)
    assert len(calls) == 1          # failure remembered, not hammered
    _fake(monkeypatch, lambda r: httpx.Response(200, content=PNG + b"0" * imgcache.MAX_FILE))
    assert asyncio.run(imgcache.get("types", 3, "icon", 64)) is None


def test_missing_and_errors_give_none(monkeypatch):
    _fake(monkeypatch, lambda r: httpx.Response(404))
    assert asyncio.run(imgcache.get("types", 4, "bpc", 64)) is None
    def boom(r): raise httpx.ConnectTimeout("slow")
    _fake(monkeypatch, boom)
    assert asyncio.run(imgcache.get("types", 5, "icon", 64)) is None


def test_valid_whitelist():
    assert imgcache.valid("types", 1, "icon", 64) and imgcache.valid("characters", 9, "portrait", 128)
    assert imgcache.valid("corporations", 9, "logo", 32)
    assert not imgcache.valid("types", 1, "../x", 64) and not imgcache.valid("types", 1, "icon", 9999)
    assert not imgcache.valid("types", 0, "icon", 64) and not imgcache.valid("alliances", 1, "logo", 64)
    assert not imgcache.valid("characters", 1, "icon", 64)


def test_prune_caps_folder_and_removes_stale(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "img_cache_mb", 8)
    d = imgcache.folder()
    now = time.time()
    for i in range(10):                       # 10 x 1 MB, oldest first
        p = d / f"types_{i}_icon_64.png"; p.write_bytes(b"x" * 1_000_000); os.utime(p, (now - 1000 + i, now - 1000 + i))
    old = d / "types_99_icon_64.png"; old.write_bytes(b"x"); os.utime(old, (now - 90 * 86400,) * 2)
    tmp = d / "junk.tmp"; tmp.write_bytes(b"x"); os.utime(tmp, (now - 7200,) * 2)
    out = imgcache.prune()
    assert not old.exists() and not tmp.exists()
    assert out["kept"] <= int(8 * 1024 * 1024 * 0.8)
    assert (d / "types_9_icon_64.png").exists() and not (d / "types_0_icon_64.png").exists()   # oldest-used went first


def test_route_serves_icon_or_placeholder(client, monkeypatch):
    _fake(monkeypatch, lambda r: httpx.Response(200, content=PNG))
    r = client.get("/img/types/587/icon?size=64")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and "immutable" in r.headers["cache-control"]
    _fake(monkeypatch, lambda r: httpx.Response(404))
    r = client.get("/img/types/588/icon?size=64")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg") and "max-age=60" in r.headers["cache-control"]
    assert client.get("/img/types/587/evil").status_code == 404
    _fake(monkeypatch, lambda r: httpx.Response(200, content=b"\xff\xd8\xff" + b"0" * 50))
    r = client.get("/img/characters/90000001/portrait?size=128")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert client.get("/img/alliances/1/logo").status_code == 404
