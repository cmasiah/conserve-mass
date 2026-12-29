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

