from datetime import datetime, timezone


def fmt_isk(value: float | None) -> str:
    if value is None:
        return "—"
    v = float(value)
    for div, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(v) >= div:
            return f"{v / div:,.2f}{suffix}"
    return f"{v:,.0f}"


def fmt_m3(value: float | None) -> str:
    return "—" if value is None else f"{value:,.0f} m³"


def fmt_dt(value: datetime | None) -> str:
    if value is None:
        return "—"
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M EVE")  # EVE time = UTC


def fmt_delta(value: datetime | None, now: datetime | None = None) -> str:
    if value is None:
        return "—"
    now = now or datetime.now(timezone.utc)
    secs = int((value - now).total_seconds())
    past = secs < 0
    secs = abs(secs)
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    text = f"{d}d {h}h" if d else (f"{h}h {m}m" if h else f"{m}m")
    return f"{text} ago" if past else f"in {text}"


# ------------------------------------------------------------------ typed numbers

_SUFFIX = {"k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}


def _separators(t: str, bare: bool, dot_groups: bool) -> str | None:
    """Digits typed with ',' and '.' in either convention -> digits with at most one '.'.
    `bare`: no k/m/b after it (with one, a lone separator is always the decimal point)."""
    import re
    commas, dots = t.count(","), t.count(".")
    if commas and dots:                                # both: the last one is the decimal point
        dec, other = (",", ".") if t.rfind(",") > t.rfind(".") else (".", ",")
        return None if t.count(dec) > 1 else t.replace(other, "").replace(",", ".")
    if commas + dots > 1:                              # one kind, several times: between thousands
        if dots and not re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
            return None
        return t.replace(",", "").replace(".", "")
    if commas + dots == 1:
        head, tail = re.split(r"[.,]", t)
        # "343,702": three digits after it and a short group before can only be read one way
        # safely, as thousands; "825448,6", "0,500" and "12,50" are decimals.
        groups = bare and len(tail) == 3 and re.fullmatch(r"[1-9]\d{0,2}", head) and (commas or dot_groups)
        return head + tail if groups else f"{head}.{tail}"
    return t


def parse_amount(text, dot_groups: bool = False) -> float | None:
    """A number someone typed: '340k', '30m', '1.5b', '12,500,000', '54.400.000', '250 000 m3', '2b isk'.
    One reader for the whole app, for either way of writing separators: '825,448.6', '825.448,6',
    '825 448,6' and '825448,6' are one number. A lone dot is a decimal point ('54.400' is 54.4)
    unless `dot_groups` (see parse_cargo). Blank, unreadable, negative, "inf", "nan" or too big
    to hold -> None."""
    import math
    import re
    t = str(text if text is not None else "").strip().lower()
    t = re.sub(r"(isk|m3|m³)$", "", t).strip()
    t = re.sub(r"[\s_'’]", "", t)
    if not t:
        return None
    mult = _SUFFIX.get(t[-1], 1.0)
    if mult != 1.0:
        t = t[:-1]
    t = _separators(t, mult == 1.0, dot_groups)
    try:
        value = float(t) * mult
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def parse_cargo(text) -> float | None:
    """A haul's m³ or ISK value as a customer typed it. Nobody gives those to three decimals, so
    a lone dot before exactly three digits is between thousands too: '343.702' is 343,702.
    static/hauling-v2.js (readAmount) reads it the same way, to show it back as they type."""
    return parse_amount(text, dot_groups=True)
