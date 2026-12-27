"""Token encryption and web session auth."""
import hashlib
import hmac
import time

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException, Request

from app.config import get_settings


def _fernet() -> Fernet:
    key = get_settings().token_encryption_key
    if not key:
        raise RuntimeError("TOKEN_ENCRYPTION_KEY is not set")
    return Fernet(key.encode())


def encrypt(value: str) -> bytes:
    return _fernet().encrypt(value.encode())


def decrypt(value: bytes) -> str:
    try:
        return _fernet().decrypt(value).decode()
    except InvalidToken as e:  # key rotated / wrong key
        raise RuntimeError("Could not decrypt stored token — TOKEN_ENCRYPTION_KEY changed?") from e


class LoginRequired(Exception):
    """Raised by require_user; handled in main.py with a redirect to /login."""


def current_user(request: Request) -> dict | None:
    return request.session.get("user")


RECHECK_SECONDS = 300      # a session is checked against the database again this often


def session_still_valid(user: dict) -> bool:
    """The character behind the session still exists and may still log in (the same rule as
    the login itself: ADMIN_CHARACTER_IDS when set, and an admin character)."""
    from app.db import session_scope
    from app.models import Character
    try:
        cid = int(user.get("character_id"))
    except (TypeError, ValueError):
        return False
    allowed = get_settings().admin_ids
    if allowed and cid not in allowed:
        return False
    with session_scope() as db:
        ch = db.get(Character, cid)
        return ch is not None and bool(ch.is_admin)


def require_user(request: Request) -> dict:
    user = current_user(request)
    if not user:
        raise LoginRequired()
    now = int(time.time())
    if now - int(request.session.get("seen") or 0) >= RECHECK_SECONDS:
        if not session_still_valid(user):
            request.session.clear()
            raise LoginRequired()
        request.session["seen"] = now
    return user


def same_token(given, kept) -> bool:
    """A CSRF token compared without leaking where it differs."""
    return bool(given) and bool(kept) and hmac.compare_digest(str(given).encode(), str(kept).encode())


def local_path(value: str | None, default: str) -> str:
    """A return address that came with a form: only ever a path on this site. Anything a
    browser could read as another host falls back to `default`: //host, /\\host (browsers
    take a backslash for a slash), and tabs or line breaks (browsers drop them, so "/<tab>/host"
    becomes //host)."""
    v = str(value or "")
    if v.startswith("/") and not v.startswith("//") and "\\" not in v and not any(ord(ch) < 32 for ch in v):
        return v
    return default


def require_csrf(request: Request, token: str | None) -> None:
    if not same_token(token, request.session.get("csrf")):
        raise HTTPException(status_code=403, detail="CSRF check failed")


def app_key(secret: str, purpose: str) -> str:
    """A signing key of its own for each use of SESSION_SECRET, so something signed for one
    part of the app is never accepted by another."""
    return hashlib.sha256(f"{purpose}:{secret}".encode()).hexdigest()
