"""Local cache for EVE type icons.

The browser asks us (/img/...) instead of CCP's image server. Each icon is fetched
once, kept on disk, and served with a long browser-cache lifetime. Safeguards:

- only a fixed set of variants and sizes, and real image bytes under a size limit
- the folder is capped (IMG_CACHE_MB) and pruned: oldest-used files go first,
  anything unused for 60 days goes, leftovers from interrupted writes go
- failures are remembered briefly so a down image server is not hammered
- a few fetches at a time, one fetch per icon even if many tiles want it
"""
import asyncio
import logging
import os
import threading
import time
from pathlib import Path

import httpx

from app.config import get_settings

log = logging.getLogger("conserve-mass.img")

SOURCE = "https://images.evetech.net/{kind}/{tid}/{variant}?size={size}"
# what may be fetched: kind -> allowed variants
KINDS = {"types": {"icon", "bpc", "bp", "render"}, "characters": {"portrait"}, "corporations": {"logo"}}
SIZES = {32, 64, 128, 256, 512}
MAX_FILE = 512 * 1024          # icons are a few KB, big renders ~100 KB; anything bigger is not one
STALE_DAYS = 60                # unused this long -> pruned
TOUCH_AFTER = 24 * 3600        # "last used" is refreshed at most once a day per file
FETCHERS = 6                   # at most this many requests to CCP at once
MAX_PREWARM = 600              # per page view
NEG_MISSING = 24 * 3600        # CCP says it has no such image
NEG_ERROR = 120                # timeout or server error: try again soon
NEG_LIMIT = 2048

PLACEHOLDER = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
               b'<rect x="6" y="6" width="52" height="52" rx="8" fill="none" stroke="#5b6270" '
               b'stroke-width="3" stroke-dasharray="6 5"/></svg>')

_loop: asyncio.AbstractEventLoop | None = None
_client: httpx.AsyncClient | None = None
_sem: asyncio.Semaphore | None = None
_inflight: dict[str, "asyncio.Task[Path | None]"] = {}
_neg: dict[str, float] = {}
_prewarm: "asyncio.Task | None" = None
_lock = threading.Lock()
_total: int | None = None      # estimated bytes on disk; None until first scan


def folder() -> Path:
    p = get_settings().config_dir / "imgcache"
    p.mkdir(parents=True, exist_ok=True)
    return p


def cap_bytes() -> int:
    return max(8, get_settings().img_cache_mb) * 1024 * 1024


def valid(kind: str, tid: int, variant: str, size: int) -> bool:
    return 0 < tid < 10_000_000_000 and variant in KINDS.get(kind, ()) and size in SIZES


def _key(kind: str, tid: int, variant: str, size: int) -> str:
    return f"{kind}_{tid}_{variant}_{size}"


def _find(key: str) -> Path | None:
    d = folder()
    for ext in ("png", "jpg"):
        p = d / f"{key}.{ext}"
        if p.exists():
            return p
    return None


def cached(kind: str, tid: int, variant: str, size: int) -> Path | None:
    """The file on disk, or None. Refreshes its 'last used' time at most daily."""
    p = _find(_key(kind, tid, variant, size))
    if p is None:
        return None
    try:
        if time.time() - p.stat().st_mtime > TOUCH_AFTER:
            os.utime(p)
    except OSError:
        pass
    return p


def _sniff(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    return None


def _skip(key: str) -> bool:
    until = _neg.get(key)
    if until is None:
        return False
    if until > time.time():
        return True
    _neg.pop(key, None)
    return False


def _remember_failure(key: str, seconds: float) -> None:
    if len(_neg) >= NEG_LIMIT:
        now = time.time()
        for k in [k for k, v in _neg.items() if v <= now]:
            _neg.pop(k, None)
        if len(_neg) >= NEG_LIMIT:
            _neg.clear()
    _neg[key] = time.time() + seconds


def _http() -> httpx.AsyncClient:
    global _client, _sem
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=4.0),
            limits=httpx.Limits(max_connections=FETCHERS, max_keepalive_connections=FETCHERS),
            headers={"User-Agent": get_settings().user_agent},
        )
        _sem = asyncio.Semaphore(FETCHERS)
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _store(key: str, data: bytes, ext: str) -> Path:
    global _total
    d = folder()
    final = d / f"{key}.{ext}"
    tmp = d / f"{key}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, final)
    with _lock:
        if _total is not None:
            _total += len(data)
        over = _total is not None and _total > cap_bytes()
    if over:
        prune()
    return final


async def _download(kind: str, tid: int, variant: str, size: int) -> Path | None:
    key = _key(kind, tid, variant, size)
    client = _http()
    assert _sem is not None
    async with _sem:
        try:
            r = await client.get(SOURCE.format(kind=kind, tid=tid, variant=variant, size=size))
        except httpx.HTTPError:
            _remember_failure(key, NEG_ERROR)
            return None
    if r.status_code in (404, 400):
        _remember_failure(key, NEG_MISSING)
        return None
    data = r.content
    ext = _sniff(data) if r.status_code == 200 else None
    if ext is None or len(data) > MAX_FILE:
        _remember_failure(key, NEG_ERROR)
        return None
    return await asyncio.to_thread(_store, key, data, ext)


async def get(kind: str, tid: int, variant: str, size: int) -> Path | None:
    """The icon's file: from disk, or fetched once. None when it cannot be had right now."""
    if (hit := cached(kind, tid, variant, size)) is not None:
        return hit
    key = _key(kind, tid, variant, size)
    if _skip(key):
        return None
    task = _inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(_download(kind, tid, variant, size))
        _inflight[key] = task
        task.add_done_callback(lambda _t, k=key: _inflight.pop(k, None))
    try:
        return await asyncio.shield(task)
    except Exception:  # never let one icon take a page down
        log.debug("icon fetch failed for %s", key, exc_info=True)
        _remember_failure(key, NEG_ERROR)
        return None


def start(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def prewarm(pairs: list[tuple[str, int, str]], size: int = 64) -> None:
    """Fetch the icons a page is about to ask for, in the background, a few at a time.
    Safe to call from a worker thread; does nothing when the app loop is not running."""
    loop = _loop
    if loop is None or not loop.is_running():
        return
    todo = []
    for kind, tid, variant in dict.fromkeys(pairs):
        if not valid(kind, tid, variant, size):
            continue
        key = _key(kind, tid, variant, size)
        if _skip(key) or _find(key) is not None:
            continue
        todo.append((kind, tid, variant))
        if len(todo) >= MAX_PREWARM:
            break
    if todo:
        loop.call_soon_threadsafe(_start_prewarm, todo, size)


def _start_prewarm(todo: list[tuple[str, int, str]], size: int) -> None:
    global _prewarm
    if _prewarm is not None and not _prewarm.done():
        return

    async def run() -> None:
        await asyncio.gather(*(get(k, t, v, size) for k, t, v in todo), return_exceptions=True)

    _prewarm = asyncio.ensure_future(run())


def prune() -> dict:
    """Keep the folder small: drop leftovers and stale files, then oldest-used until the
    folder is at 80% of its cap. Returns what it did (for logs and tests)."""
    global _total
    d = folder()
    now = time.time()
    files, removed, freed = [], 0, 0
    for p in d.iterdir():
        try:
            st = p.stat()
        except OSError:
            continue
        if p.suffix == ".tmp":
            if now - st.st_mtime > 3600:
                p.unlink(missing_ok=True)
                removed += 1
            continue
        if p.suffix not in (".png", ".jpg"):
            continue
        if now - st.st_mtime > STALE_DAYS * 86400:
            p.unlink(missing_ok=True)
            removed += 1
            freed += st.st_size
            continue
        files.append((st.st_mtime, st.st_size, p))
    total = sum(s for _m, s, _p in files)
    goal = int(cap_bytes() * 0.8)
    if total > cap_bytes():
        for _m, size, p in sorted(files, key=lambda f: f[0]):
            if total <= goal:
                break
            p.unlink(missing_ok=True)
            total -= size
            removed += 1
            freed += size
    with _lock:
        _total = total
    if removed:
        log.info("icon cache pruned: %d files, %.1f MB freed, %.1f MB kept", removed, freed / 1e6, total / 1e6)
    return {"removed": removed, "freed": freed, "kept": total}
