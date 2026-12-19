"""Janice appraisals for the bot: a pasted Janice link (or its code) in, the total m³ and the
Jita sell value out. A bulk list is only taken as a Janice appraisal.

Janice's API needs a key (the one saved on Setup > Discord, else JANICE_API_KEY); without one, or when Janice can't be reached,
`tally` says so and the bot asks for the items or the volume instead. The response is read
defensively: it takes Janice's own totals when present, else adds the lines up."""
from __future__ import annotations

import re

import httpx

from app.config import get_settings

BASE = "https://janice.e-351.com"
_LINK = re.compile(r"janice\.e-351\.com/(?:a/|appraisal/)?([A-Za-z0-9]{5,12})\b", re.I)
_CODE = re.compile(r"^[A-Za-z0-9]{5,12}$")


class JaniceError(Exception):
    """Something the person should be told, in plain words."""


def code_of(text: str) -> str | None:
    """The appraisal code from a Janice link, or a bare code; None for anything else (items, a number)."""
    t = (text or "").strip()
    m = _LINK.search(t)
    if m:
        return m.group(1)
    return t if _CODE.fullmatch(t) and not t.isdigit() and not re.fullmatch(r"[\d.,]+[kmb]?", t, re.I) else None


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def read(data: dict) -> dict:
    """{"m3", "value", "lines", "code"} from a Janice appraisal's JSON."""
    items = data.get("items") or []
    m3 = _num(data.get("totalPackagedVolume")) or _num(data.get("totalVolume"))
    prices = data.get("immediatePrices") or data.get("effectivePrices") or {}
    value = _num(prices.get("totalSellPrice"))
    if not m3 or not value:
        add_m3 = add_value = 0.0
        for it in items:
            kind = it.get("itemType") or {}
            amount = _num(it.get("amount"))
            vol = _num(it.get("totalPackagedVolume")) or _num(it.get("totalVolume")) \
                or amount * (_num(kind.get("packagedVolume")) or _num(kind.get("volume")))
            ip = it.get("immediatePrices") or it.get("effectivePrices") or {}
            add_m3 += vol
            add_value += _num(ip.get("totalSellPrice")) or amount * _num(ip.get("sellPrice"))
        m3, value = m3 or add_m3, value or add_value
    if m3 <= 0:
        raise JaniceError("that appraisal has no volume in it")
    return {"m3": m3, "value": value, "lines": len(items), "code": data.get("code") or ""}


def tally(code: str, key: str = "") -> dict:
    """`key` is the one saved on Setup > Discord (prices.janice_key); JANICE_API_KEY covers the rest."""
    key = (key or get_settings().janice_api_key or "").strip()
    if not key:
        raise JaniceError("the bot has no Janice key set up")
    from app.services import janice_usage
    try:
        r = httpx.get(f"{BASE}/api/rest/v2/appraisal/{code}", headers={"X-ApiKey": key, "accept": "application/json"},
                      timeout=15, follow_redirects=True)
    except httpx.HTTPError:
        janice_usage.note(None, kind="appraisals")
        raise JaniceError("Janice didn't answer") from None
    janice_usage.note(r.status_code, getattr(r, "headers", None), kind="appraisals")
    if r.status_code == 429:
        raise JaniceError("Janice says the key's limit is used up for now")
    if r.status_code == 404:
        raise JaniceError("Janice has no appraisal with that code")
    if r.status_code in (401, 403):
        raise JaniceError("Janice refused the bot's key")
    if r.status_code != 200:
        raise JaniceError(f"Janice answered {r.status_code}")
    try:
        return read(r.json())
    except ValueError:
        raise JaniceError("Janice's answer wasn't readable") from None


JITA = 2                      # Janice's market id for Jita 4-4


def create(text: str, key: str = "", pricing: str = "buy") -> str:
    """A saved Janice appraisal of `Name Quantity` lines at Jita, priced at `pricing` (buy, split,
    sell), as its link. `key` as for tally()."""
    key = (key or get_settings().janice_api_key or "").strip()
    if not key:
        raise JaniceError("no Janice key is set up (Discord > Bot settings > Janice)")
    if not text.strip():
        raise JaniceError("there's nothing to appraise")
    from app.services import janice_usage
    params = {"market": JITA, "designation": "appraisal", "pricing": pricing, "pricingVariant": "immediate",
              "persist": "true", "compactize": "true", "pricePercentage": 1}
    try:
        r = httpx.post(f"{BASE}/api/rest/v2/appraisal", params=params, content=text.encode(),
                       headers={"X-ApiKey": key, "accept": "application/json", "Content-Type": "text/plain"},
                       timeout=20, follow_redirects=True)
    except httpx.HTTPError:
        janice_usage.note(None, kind="appraisals")
        raise JaniceError("Janice didn't answer") from None
    janice_usage.note(r.status_code, getattr(r, "headers", None), kind="appraisals")
    if r.status_code == 429:
        raise JaniceError("Janice says the key's limit is used up for now")
    if r.status_code in (401, 403):
        raise JaniceError("Janice refused the key")
    if r.status_code >= 400:
        raise JaniceError(f"Janice answered {r.status_code}")
    try:
        code = (r.json() or {}).get("code")
    except ValueError:
        code = None
    if not code:
        raise JaniceError("Janice didn't send back an appraisal code")
    return f"{BASE}/a/{code}"
