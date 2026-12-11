"""Pictures for Discord DMs, from EVE's public image server (Discord fetches them itself, so
they work even though the app runs on a private network).

- A ship (or a few of the same) gets its large render under the message.
- Anything else gets its icon in the corner.
- A character the message is about gets their portrait and name at the top.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

IMG = "https://images.evetech.net"
SHIP_CATEGORY = 6


def type_icon(type_id: int, size: int = 128) -> str:
    return f"{IMG}/types/{type_id}/icon?size={size}"


def type_render(type_id: int, size: int = 512) -> str:
    return f"{IMG}/types/{type_id}/render?size={size}"


def portrait(character_id: int, size: int = 128) -> str:
    return f"{IMG}/characters/{character_id}/portrait?size={size}"


def corp_logo(corporation_id: int, size: int = 128) -> str:
    return f"{IMG}/corporations/{corporation_id}/logo?size={size}"


def is_character(entity_id: int | None) -> bool:
    """CCP's id ranges: player characters are 90,000,000-98,000,000 or 2,100,000,000+."""
    return bool(entity_id) and (90_000_000 <= entity_id < 98_000_000 or entity_id >= 2_100_000_000)


def category(db: Session, type_id: int) -> int | None:
    from app.models import TypeInfo
    from app.models.manufacturing import SdeType
    return db.scalar(select(SdeType.category_id).where(SdeType.type_id == type_id)) \
        or db.scalar(select(TypeInfo.category_id).where(TypeInfo.type_id == type_id))


def main_type(db: Session, rows: list[dict] | list) -> int | None:
    """The item a picture should show: a ship if there is one, else the most valuable line
    (Jita sell × quantity), else the biggest quantity. Rows are ESI item dicts or ContractItems."""
    def get(r, k, d=None):
        return r.get(k, d) if isinstance(r, dict) else getattr(r, k, d)
    got = [r for r in rows if get(r, "is_included", True)]
    if not got:
        return None
    ships = [r for r in got if category(db, get(r, "type_id")) == SHIP_CATEGORY]
    if ships:
        return get(max(ships, key=lambda r: get(r, "quantity", 1)), "type_id")
    from app.services import prices
    px = prices.jita_sell(db, {get(r, "type_id") for r in got})
    return get(max(got, key=lambda r: (px.get(get(r, "type_id"), 0.0) * get(r, "quantity", 1), get(r, "quantity", 1))),
               "type_id")


def for_type(db: Session, type_id: int | None) -> dict:
    """{thumb, image} for one item type: ships get the big render, the rest an icon."""
    if not type_id:
        return {}
    if category(db, type_id) == SHIP_CATEGORY:
        return {"thumb": type_icon(type_id), "image": type_render(type_id)}
    return {"thumb": type_icon(type_id)}
