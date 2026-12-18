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


def parse_amount(text) -> float | None:
    """A number someone typed: '340k', '30m', '1.5b', '12,500,000', '54.400.000', '250 000 m3', '2b isk'.
    One reader for the whole app. Blank, unreadable, negative, "inf", "nan" or too big to
    hold -> None."""
    import math
    import re
    t = str(text if text is not None else "").strip().lower()
    t = re.sub(r"(isk|m3|m³)$", "", t).strip()
    t = t.replace(",", "").replace(" ", "").replace("_", "")
    if re.fullmatch(r"\d{1,3}(\.\d{3}){2,}", t):      # "54.400.000" as pasted from Discord: dots between thousands
        t = t.replace(".", "")
    if not t:
        return None
    mult = _SUFFIX.get(t[-1], 1.0)
    if mult != 1.0:
        t = t[:-1]
    try:
        value = float(t) * mult
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None
