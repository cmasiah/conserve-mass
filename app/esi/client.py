"""Small ESI client: compatibility date, pagination, ETag/Expires, error-limit backoff,
and per-character access-token management."""
import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
import jwt
from sqlalchemy.orm import Session

from app.config import get_settings
from sqlalchemy.exc import OperationalError

from app.db import is_locked_error, release_write_lock, utcnow
from app.esi import sso, usage
from app.models import EsiToken, SyncState
from app.security import decrypt, encrypt

log = logging.getLogger(__name__)

ESI_BASE = "https://esi.evetech.net"
# ESI date-based versioning. Bump after reviewing the changelog.
COMPATIBILITY_DATE = "2025-08-26"


class EsiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"ESI {status}: {message}")
        self.status = status


class NoValidToken(Exception):
    pass


@dataclass
class EsiResult:
    data: Any
    not_modified: bool
    expires_at: datetime | None


_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            base_url=ESI_BASE,
            timeout=30,
            headers={
                "User-Agent": get_settings().user_agent,
                "X-Compatibility-Date": COMPATIBILITY_DATE,
                "Accept": "application/json",
            },
        )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _parse_expires(resp: httpx.Response) -> datetime | None:
    raw = resp.headers.get("Expires")
    if not raw:
        return None
    try:
        return parsedate_to_datetime(raw).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


LOW_BUCKET_SLEEP = 30  # seconds to pause when a rate-limit bucket is nearly empty


def rate_limit_low(remaining: str | None, limit: str | None) -> bool:
    """True when X-Ratelimit-Remaining is under 10% of the bucket (min 10 tokens).
    `limit` looks like "150/15m"."""
    if remaining is None or limit is None:
        return False
    try:
        total = int(limit.split("/")[0])
        return int(remaining) < max(10, total // 10)
    except ValueError:
        return False


def _respect_rate_limit(resp: httpx.Response) -> None:
    rem = resp.headers.get("X-Ratelimit-Remaining")
    lim = resp.headers.get("X-Ratelimit-Limit")
    if rate_limit_low(rem, lim):
        group = resp.headers.get("X-Ratelimit-Group", "?")
        log.warning("ESI rate-limit bucket '%s' low (%s of %s left); pausing %ss",
                    group, rem, lim, LOW_BUCKET_SLEEP)
        _pause(LOW_BUCKET_SLEEP)


# One pause for the whole app. When CCP says "slow down" (error limit low, a bucket nearly
# empty, a 420/429), every call waits for it, not only the one that was told: calls that keep
# going out during a backoff are what gets an address banned. A short pause is waited out; a
# long one fails the call at once ("ESI said no", which every caller copes with), so a page
# doesn't hang for minutes and a sync simply picks up on its next run.
MAX_INLINE_WAIT = 60
_paused_until = 0.0


def _pause(seconds: float) -> None:
    global _paused_until
    _paused_until = max(_paused_until, time.monotonic() + max(0.0, seconds))


def clear_pause() -> None:
    global _paused_until
    _paused_until = 0.0


async def _wait_out_pause() -> None:
    wait = _paused_until - time.monotonic()
    if wait <= 0:
        return
    if wait > MAX_INLINE_WAIT:
        raise EsiError(503, f"paused at CCP's request for another {int(wait)}s")
    await asyncio.sleep(wait)


MAX_WAIT = 900          # never sleep longer than this on CCP's say-so
NETWORK_RETRIES = 2     # extra tries after a timeout / dropped connection
NETWORK_BACKOFF = 0.5   # seconds before the first extra try, doubling
OUTAGE_MEMORY = 30      # after giving up, skip the extra tries for this long
_unreachable_until = 0.0


def _seconds(raw: str | None, default: int) -> int:
    """A header that should be a number of seconds. CCP sends plain integers, but a proxy
    may send an HTTP date in Retry-After, or junk: never let that crash a sync."""
    if raw is None:
        return default
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        try:
            value = int((parsedate_to_datetime(raw).astimezone(timezone.utc) - utcnow()).total_seconds())
        except (TypeError, ValueError):
            value = default
    return max(0, min(value, MAX_WAIT))


DOWNTIME = ((10, 58), (11, 20))       # EVE time (UTC): from, until
DOWNTIME_PAUSE = True                 # tests turn it off, so they pass at any hour


def in_downtime(now=None) -> bool:
    now = now or utcnow()
    m = now.hour * 60 + now.minute
    (h0, m0), (h1, m1) = DOWNTIME
    return h0 * 60 + m0 <= m < h1 * 60 + m1


async def _send(method: str, path: str, *, token: str | None = None,
                params: dict | None = None, json: Any = None,
                headers: dict | None = None) -> httpx.Response:
    """One ESI request. A dropped connection or timeout is retried a few times and then
    reported as an EsiError, so every caller that already copes with "ESI said no" also
    copes with "ESI couldn't be reached". (Every call made here is a read, POSTs included,
    so repeating one is safe.)"""
    # Never sit on the SQLite write lock while waiting for CCP (see app/db.py).
    global _unreachable_until
    if DOWNTIME_PAUSE and in_downtime():
        # Daily downtime: ESI answers with errors anyway, so don't ask (and don't fill the
        # System page with them). Every caller already copes with "ESI said no".
        raise EsiError(503, "daily downtime (11:00 EVE): ESI calls paused until 11:20")
    release_write_lock(f"ESI {path}")
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    resp: httpx.Response | None = None
    network_tries = 0
    attempt = 0
    while attempt < 4:
        await _wait_out_pause()
        try:
            resp = await client().request(method, path, params=params, json=json, headers=hdrs)
        except httpx.TransportError as e:
            network_tries += 1
            # Once ESI has proved unreachable, later calls fail at once for a short while,
            # so a page that asks ESI several things doesn't wait out every one of them.
            if network_tries > NETWORK_RETRIES or time.monotonic() < _unreachable_until:
                _unreachable_until = time.monotonic() + OUTAGE_MEMORY
                log.warning("ESI unreachable for %s %s: %s", method, path, type(e).__name__)
                raise EsiError(503, f"network error: {type(e).__name__}") from e
            await asyncio.sleep(NETWORK_BACKOFF * 2 ** (network_tries - 1))
            continue
        _unreachable_until = 0.0
        attempt += 1
        usage.record(path, resp.status_code, resp.headers, method=method,
                     body=resp.text if resp.status_code >= 400 else "",
                     who=usage.who_from_token(token))

        # Legacy error-limit: back off before CCP bans the IP.
        remain = resp.headers.get("X-ESI-Error-Limit-Remain")
        if remain is not None and _seconds(remain, 100) < 20:
            reset = _seconds(resp.headers.get("X-ESI-Error-Limit-Reset"), 60)
            log.warning("ESI error limit low (%s), pausing %ss", remain, reset)
            _pause(reset + 1)

        # New token-bucket limit: ease off before the bucket is empty, not after a 429.
        _respect_rate_limit(resp)

        if resp.status_code in (420, 429):
            wait = _seconds(resp.headers.get("Retry-After")
                            or resp.headers.get("X-ESI-Error-Limit-Reset"), 60)
            log.warning("ESI rate limited (%s); pausing %ss", resp.status_code, wait)
            _pause(wait + 1)
            continue            # the wait happens at the top of the next try (none after the last)
        if resp.status_code in (502, 503, 504) and attempt < 4:
            await asyncio.sleep(2 ** (attempt - 1) * 5)
            continue
        return resp
    return resp


def _json(resp: httpx.Response) -> Any:
    """The body of a 200. A proxy's HTML error page with a 200 status is an ESI failure,
    not a crash."""
    try:
        return resp.json()
    except ValueError as e:
        raise EsiError(502, "ESI sent a reply that isn't JSON") from e


async def get(path: str, *, token: str | None = None, params: dict | None = None) -> Any:
    resp = await _send("GET", path, token=token, params=params)
    if resp.status_code != 200:
        raise EsiError(resp.status_code, resp.text[:300])
    return _json(resp)


async def post(path: str, json: Any, *, token: str | None = None) -> Any:
    resp = await _send("POST", path, token=token, json=json)
    if resp.status_code != 200:
        raise EsiError(resp.status_code, resp.text[:300])
    return _json(resp)


async def get_cached_paged(db: Session, key: str, path: str, *, token: str | None = None,
                           params: dict | None = None, paged: bool = True) -> EsiResult:
    """GET a (possibly paginated) list -- or, with paged=False, a single object --
    honouring Expires and ETag via sync_state.

    Returns not_modified=True if ESI says nothing changed (or cache hasn't expired).
    """
    state = db.get(SyncState, key) or SyncState(key=key)
    db.add(state)
    now = utcnow()
    state.last_attempt_at = now

    if state.expires_at and state.expires_at > now:
        return EsiResult(data=None, not_modified=True, expires_at=state.expires_at)

    headers = {"If-None-Match": state.etag} if state.etag else None
    base_params = dict(params or {})
    first = {**base_params, "page": 1} if paged else base_params
    resp = await _send("GET", path, token=token, params=first, headers=headers)

    if resp.status_code == 304:
        state.expires_at = _parse_expires(resp)
        state.last_success_at = now
        state.last_error = None
        return EsiResult(data=None, not_modified=True, expires_at=state.expires_at)
    if resp.status_code != 200:
        state.last_error = f"{resp.status_code}: {resp.text[:300]}"
        raise EsiError(resp.status_code, resp.text[:300])

    if not paged:
        state.etag = resp.headers.get("ETag")
        state.expires_at = _parse_expires(resp)
        state.last_success_at = now
        state.last_error = None
        return EsiResult(data=_json(resp), not_modified=False, expires_at=state.expires_at)

    for reading in (1, 2):
        data = list(_json(resp))
        try:
            pages = int(resp.headers.get("X-Pages", "1"))
        except ValueError:
            pages = 1
        torn = False
        for page in range(2, pages + 1):
            r = await _send("GET", path, token=token, params={**base_params, "page": page})
            if r.status_code != 200:
                state.last_error = f"page {page}: {r.status_code}"
                raise EsiError(r.status_code, r.text[:300])
            if _newer_snapshot(resp, r):
                torn = True
                break
            data.extend(_json(r))
        if not torn:
            break
        # CCP refreshed the list between two pages: the pages no longer belong together
        # (rows doubled or missing). Read it once more from the start.
        if reading == 2:
            state.last_error = "the list changed while it was being read"
            raise EsiError(503, state.last_error)
        resp = await _send("GET", path, token=token, params=first)
        if resp.status_code != 200:
            state.last_error = f"{resp.status_code}: {resp.text[:300]}"
            raise EsiError(resp.status_code, resp.text[:300])

    # Only trust the ETag for single-page results (each page has its own ETag).
    state.etag = resp.headers.get("ETag") if pages == 1 else None
    state.expires_at = _parse_expires(resp)
    state.last_success_at = now
    state.last_error = None
    return EsiResult(data=data, not_modified=False, expires_at=state.expires_at)


def _newer_snapshot(first: httpx.Response, later: httpx.Response) -> bool:
    """True when a later page was made at or after the moment the first page's copy ran out,
    so it comes from CCP's next refresh of the list. Missing or odd headers: not known, no."""
    try:
        made = parsedate_to_datetime(later.headers["Last-Modified"])
        ran_out = parsedate_to_datetime(first.headers["Expires"])
        return made >= ran_out
    except (KeyError, TypeError, ValueError):
        return False


# ---------------------------------------------------------------- tokens

SAVE_TRIES = 5      # a new token pair is saved this many times over before giving up


def _plain(value: bytes, character_id: int) -> str:
    """A stored token, decrypted. A changed TOKEN_ENCRYPTION_KEY reads as "no usable token"
    (one log line per sync), not as a crash; putting the key back makes it work again."""
    try:
        return decrypt(value)
    except RuntimeError as e:
        raise NoValidToken(f"character {character_id}: {e}") from e

_refresh_locks: dict[int, asyncio.Lock] = {}


async def access_token(db: Session, character_id: int) -> str:
    """Return a valid access token for the character, refreshing if needed."""
    tok = db.get(EsiToken, character_id)
    if tok is None or not tok.is_valid:
        raise NoValidToken(f"No valid ESI token for character {character_id}")

    lock = _refresh_locks.setdefault(character_id, asyncio.Lock())
    release_write_lock("token refresh lock")  # the lock holder may need to write
    async with lock:
        db.refresh(tok)
        if (tok.access_token_enc and tok.access_expires_at
                and tok.access_expires_at > utcnow() + timedelta(seconds=60)):
            return _plain(tok.access_token_enc, character_id)
        refresh_token = _plain(tok.refresh_token_enc, character_id)
        try:
            result = await sso.refresh(refresh_token)
        except sso.TokenRevoked as e:
            tok.is_valid = False
            tok.last_error = f"Refresh rejected: {e}"
            db.commit()
            from app.services.notifier import enqueue
            enqueue(db, ref=f"token:{character_id}", kind="token_invalid",
                    title="⚠️ ESI token revoked",
                    body=f"Character {character_id} must log in again to keep syncing.",
                    url=f"{get_settings().base_url}/characters")
            db.commit()
            raise NoValidToken(str(e)) from e
        except (sso.SSOError, httpx.HTTPError, jwt.PyJWTError, KeyError, ValueError) as e:
            # EVE's login server is down or unreachable. The token is still good: report
            # it like any other ESI outage so the sync skips this character and retries.
            log.warning("Token refresh for %s failed: %s", character_id, type(e).__name__)
            raise EsiError(503, f"EVE SSO unavailable ({type(e).__name__})") from e

        # EVE may have replaced the refresh token: if this save is lost, the character has to
        # log in again. So a busy database is waited out instead of given up on.
        for attempt in range(1, SAVE_TRIES + 1):
            tok.access_token_enc = encrypt(result.access_token)
            tok.refresh_token_enc = encrypt(result.refresh_token)
            tok.access_expires_at = result.expires_at
            tok.scopes = " ".join(result.scopes)
            tok.last_error = None
            try:
                db.commit()
                break
            except OperationalError as e:
                db.rollback()
                if not is_locked_error(e) or attempt == SAVE_TRIES:
                    log.error("The new token for character %s could not be saved: %s", character_id, e.orig)
                    raise
                await asyncio.sleep(0.5 * attempt)
        return result.access_token
