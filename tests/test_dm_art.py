"""Discord DMs as cards: pictures from EVE's image server, labelled lines as fields."""
from sqlalchemy import select

from tests.test_db_locking import seeded  # noqa: F401 (fixture)


def test_a_sold_ship_gets_its_render_and_the_buyer_on_top(seeded):
    from app.models import EntityName, Notification
    from app.models.manufacturing import SdeType
    from app.services import dm_art
    from app.services.notifier import _author, enqueue
    db = seeded
    db.merge(SdeType(type_id=20187, name="Obelisk", group_id=513, category_id=6))
    db.merge(SdeType(type_id=34, name="Tritanium", group_id=18, category_id=4))
    db.merge(EntityName(entity_id=95000001, name="Nyxx Cesaille", category="character"))
    db.commit()
    rows = [{"type_id": 34, "quantity": 9000, "is_included": True}, {"type_id": 20187, "quantity": 4, "is_included": True}]
    assert dm_art.main_type(db, rows) == 20187                       # the ship wins over the bigger quantity
    assert enqueue(db, ref="characc:1", kind="char_accepted", title="🤝 Your contract was accepted",
                   body="**Nyxx Cesaille** accepted your item exchange.\n**Price:** 4b ISK\n**Items:**\n• 4 × Obelisk",
                   type_id=20187, author_id=95000001)
    n = db.scalar(select(Notification).where(Notification.ref == "characc:1"))
    assert n.image == "https://images.evetech.net/types/20187/render?size=512"
    assert n.thumb.endswith("/types/20187/icon?size=128")
    assert _author(db, n.author_id) == ("Nyxx Cesaille", "https://images.evetech.net/characters/95000001/portrait?size=64")
    enqueue(db, ref="x", kind="new_contract", title="t", body="", type_id=34, subject_id=95000001)
    m = db.scalar(select(Notification).where(Notification.ref == "x"))
    assert m.image is None and m.thumb.endswith("/types/34/icon?size=128") and m.author_id == 95000001


def test_the_card_has_fields_pictures_author_and_kind():
    from app.discord_bot import dm_card
    out = dm_card("🤝 Your contract was accepted",
                  "**Nyxx** accepted your item exchange.\n**Price:** 4b ISK\n**Items:**\n• 4 × Obelisk\n… and 1 more",
                  "https://x.test/characters", "char_accepted",
                  thumb="https://images.evetech.net/types/20187/icon?size=128",
                  image="https://images.evetech.net/types/20187/render?size=512",
                  author=("Nyxx", "https://images.evetech.net/characters/1/portrait?size=64"))
    e = out["embed"]
    assert e.description == "**Nyxx** accepted your item exchange."
    assert [(f.name, f.value, f.inline) for f in e.fields] == [("Price", "4b ISK", True), ("Items", "• 4 × Obelisk\n… and 1 more", False)]
    assert e.image.url.endswith("render?size=512") and e.thumbnail.url.endswith("icon?size=128")
    assert e.author.name == "Nyxx" and e.timestamp and "Your contract accepted" in e.footer.text and e.colour.value == 0xF5B43C
