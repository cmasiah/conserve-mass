"""Content-Security-Policy with a nonce per request: a script runs only if it comes from this
app's own files or carries this request's nonce, so a script slipped into a page (through a
name, a title, a note) never runs, even if escaping were ever missed somewhere.

The middleware (main.SecurityHeaders, and the Orchard's) makes the nonce at the start of a
request; templates put it on their inline <script> tags with {{ csp_nonce() }}. Styles keep
'unsafe-inline' (the pages use style attributes; a style can't run code).
"""
from __future__ import annotations

import secrets
from contextvars import ContextVar

_NONCE: ContextVar[str] = ContextVar("csp_nonce", default="")


def start() -> tuple[str, object]:
    """A fresh nonce for this request: (nonce, token to reset with)."""
    n = secrets.token_urlsafe(18)
    return n, _NONCE.set(n)


def end(token) -> None:
    _NONCE.reset(token)


def nonce() -> str:
    """This request's nonce ("" outside a request: a page rendered there has no inline
    script that may run, which is the safe way round)."""
    return _NONCE.get()


def policy(n: str, frame_ancestors: str = "'self'") -> str:
    return ("default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; "
            f"script-src 'self' 'nonce-{n}'; object-src 'none'; base-uri 'self'; "
            f"frame-ancestors {frame_ancestors}; form-action 'self' https://login.eveonline.com")
