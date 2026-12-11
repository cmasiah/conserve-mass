"""/freight and /freight_bulk: the Discord commands, their fields and copy boxes."""

from app.models import MapSystem
from tests.test_haul_plan import _world


def _fountain(db):
    _world(db)
    for m in db.query(MapSystem).all():
        m.region_name = "Fountain"
    db.commit()


def test_commands_are_registered_with_the_right_fields():
    from app.discord_bot import bot
    cmds = {c.name: [p.name for p in c.parameters] for c in bot.tree.get_commands()}
    assert cmds["freight"] == ["pickup_system", "destination", "volume", "collateral"]
    assert cmds["freight_bulk"] == ["pickup_system", "destination", "volume"]   # m³ or a Janice link, one box
    assert cmds["quote"] == cmds["freight"]                        # /quote is /freight by another name


def test_copy_boxes_never_warp_on_big_numbers():
    from app.discord_bot import freight_embeds
    res = {"kind": "courier", "pickup": "AC2E-3", "destination": "R3W-XU", "ly": 1.72, "volume": 150_000.0,
           "collateral": 10_000_000_000.0, "reward": 900_000_000, "collateral_fee": 25_000_000, "rate": 6000.0,
           "undercut_pct": 0, "corp": "Whatever", "expires": "1 week", "days": "7 days"}
    e, rw = freight_embeds(res)
    by = {x.name: x for x in e.fields if x.name != "\u200b"}
    assert by["Courier to"].value == "```Conserve Mass```" and by["Courier to"].inline        # locked in
    assert by["Collateral"].value == "```10,000,000,000```" and by["Collateral"].inline      # 10b still a third
    assert rw.fields[0].value == "```900,000,000```" and rw.fields[0].inline
    # Courier to and Collateral are on separate rows: each is followed by its own blanks.
    names = [x.name for x in e.fields]
    assert names.index("Collateral") - names.index("Courier to") == 3
    # Anything longer than 14 characters takes a full row instead of wrapping.
    res["collateral"] = 100_000_000_000.0
    assert not {x.name: x for x in freight_embeds(res)[0].fields}["Collateral"].inline
    # No inline group is ever a partial row.
    run = 0
    for x in e.fields:
        if x.inline:
            run += 1
        else:
            assert run % 3 == 0
            run = 0
    assert run % 3 == 0


