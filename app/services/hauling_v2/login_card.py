"""The picture on the bot's login message: the person's Discord avatar linked to the corp icon,
CONSERVE MASS, JUMP FREIGHT · FOUNTAIN and a YOU MUST LOG IN box, like the link page.

Drawn once per avatar and kept in memory. Only Discord's own avatar addresses are fetched.
"""
from __future__ import annotations

import asyncio
import hmac
import io
import re
import time
from pathlib import Path

STATIC = Path(__file__).resolve().parents[2] / "web" / "static"
W, H = 800, 400
BG, LINE, GREEN, STEEL, BONE, AMBER = (19, 21, 25), (39, 42, 48), (16, 185, 129), (113, 113, 122), (228, 228, 231), (245, 158, 11)
_CACHE: dict[str, tuple[float, bytes]] = {}
TTL = 3600


def valid(user_id: str, avatar: str) -> bool:
    return bool(re.fullmatch(r"\d{5,22}", user_id or "")) and bool(re.fullmatch(r"(a_)?[0-9a-f]{8,64}|", avatar or ""))


def sig(user_id: str, avatar: str) -> str:
    """What the bot adds to the picture's address, so only addresses it made are drawn."""
    from app.services.hauling_v2 import linking
    return hmac.new(linking.key().encode(), f"card:{user_id}:{avatar}".encode(), "sha256").hexdigest()[:32]


def signed(user_id: str, avatar: str, given: str) -> bool:
    return hmac.compare_digest((given or "").encode(), sig(user_id, avatar).encode())


def avatar_url(user_id: str, avatar: str) -> str:
    if avatar:
        return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar}.png?size=256"
    return f"https://cdn.discordapp.com/embed/avatars/{(int(user_id) >> 22) % 6}.png"


def _font(size: int, bold: bool = True):
    from PIL import ImageFont
    return ImageFont.truetype(str(STATIC / "fonts" / ("Rajdhani-Bold.ttf" if bold else "Rajdhani-SemiBold.ttf")), size)


def _square(img, size: int):
    from PIL import Image
    img = img.convert("RGBA")
    w, h = img.size
    s = min(w, h)
    return img.crop(((w - s) // 2, (h - s) // 2, (w + s) // 2, (h + s) // 2)).resize((size, size), Image.LANCZOS)


def _spaced(draw, xy_center_y, text, font, fill, spacing):
    """Text with letter spacing, centred on the image."""
    widths = [draw.textlength(ch, font=font) for ch in text]
    total = sum(widths) + spacing * (len(text) - 1)
    x = (W - total) / 2
    for ch, w in zip(text, widths):
        draw.text((x, xy_center_y), ch, font=font, fill=fill, anchor="lm")
        x += w + spacing


def render(avatar_png: bytes | None) -> bytes:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    S, top = 130, 34
    lx, rx = 190, W - 190 - S
    # the person (left) and the corp (right), each in a green frame
    try:
        face = _square(Image.open(io.BytesIO(avatar_png)), S) if avatar_png else None
    except Exception:  # noqa: BLE001 — a bad avatar draws as an empty frame
        face = None
    if face:
        img.paste(face, (lx, top), face)
    corp = _square(Image.open(STATIC / "conserve-mass-icon.png"), S)
    img.paste(corp, (rx, top), corp)
    for x in (lx, rx):
        d.rectangle((x - 2, top - 2, x + S + 1, top + S + 1), outline=GREEN, width=2)
    # the dashed link between them, with a node in the middle
    y = top + S // 2
    x = lx + S + 14
    while x < rx - 14:
        d.line((x, y, min(x + 10, rx - 14), y), fill=GREEN, width=3)
        x += 18
    d.rectangle((W // 2 - 6, y - 6, W // 2 + 6, y + 6), fill=GREEN)
    _spaced(d, 222, "CONSERVE MASS", _font(46), BONE, 5)
    _spaced(d, 268, "JUMP FREIGHT · FOUNTAIN", _font(22, False), STEEL, 4)
    # the box
    bw, bh = 330, 62
    bx, by = (W - bw) // 2, 306
    d.rectangle((bx, by, bx + bw, by + bh), outline=AMBER, width=2)
    _spaced(d, by + bh / 2 + 1, "YOU MUST LOG IN", _font(32), AMBER, 5)
    d.rectangle((0, 0, W - 1, H - 1), outline=LINE, width=1)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


async def card(user_id: str, avatar: str) -> bytes:
    key = f"{user_id}:{avatar}"
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    import httpx
    face = None
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.get(avatar_url(user_id, avatar))
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                face = r.content
    except Exception:  # noqa: BLE001 — no avatar: an empty frame
        face = None
    png = await asyncio.to_thread(render, face)        # drawing is slow: never on the event loop
    while len(_CACHE) >= 500:
        _CACHE.pop(next(iter(_CACHE)))                 # the oldest goes, not all of them
    _CACHE[key] = (time.time(), png)
    return png
