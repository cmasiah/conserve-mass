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
from app.db import release_write_lock, utcnow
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


async def _respect_rate_limit(resp: httpx.Response) -> None:
    rem = resp.headers.get("X-Ratelimit-Remaining")
    lim = resp.headers.get("X-Ratelimit-Limit")
    if rate_limit_low(rem, lim):
        group = resp.headers.get("X-Ratelimit-Group", "?")
        log.warning("ESI rate-limit bucket '%s' low (%s of %s left); pausing %ss",
                    group, rem, lim, LOW_BUCKET_SLEEP)
        await asyncio.sleep(LOW_BUCKET_SLEEP)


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
            log.warning("ESI error limit low (%s), sleeping %ss", remain, reset)
            await asyncio.sleep(reset + 1)

        # New token-bucket limit: ease off before the bucket is empty, not after a 429.
        await _respect_rate_limit(resp)

        if resp.status_code in (420, 429):
            wait = _seconds(resp.headers.get("Retry-After")
                            or resp.headers.get("X-ESI-Error-Limit-Reset"), 60)
            log.warning("ESI rate limited (%s); retrying in %ss", resp.status_code, wait)
            await asyncio.sleep(wait + 1)
            continue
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

    data = list(_json(resp))
    try:
        pages = int(resp.headers.get("X-Pages", "1"))
    except ValueError:
        pages = 1
    for page in range(2, pages + 1):
        r = await _send("GET", path, token=token, params={**base_params, "page": page})
        if r.status_code != 200:
            state.last_error = f"page {page}: {r.status_code}"
            raise EsiError(r.status_code, r.text[:300])
        data.extend(_json(r))

    # Only trust the ETag for single-page results (each page has its own ETag).
    state.etag = resp.headers.get("ETag") if pages == 1 else None
    state.expires_at = _parse_expires(resp)
    state.last_success_at = now
    state.last_error = None
    return EsiResult(data=data, not_modified=False, expires_at=state.expires_at)


# ---------------------------------------------------------------- tokens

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
            return decrypt(tok.access_token_enc)
        try:
            result = await sso.refresh(decrypt(tok.refresh_token_enc))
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

        tok.access_token_enc = encrypt(result.access_token)
        tok.refresh_token_enc = encrypt(result.refresh_token)
        tok.access_expires_at = result.expires_at
        tok.scopes = " ".join(result.scopes)
        tok.last_error = None
        db.commit()
        return result.access_token
