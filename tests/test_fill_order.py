"""Blueprint lists in the order they are filled in game: hulls, capital components, FTLs,
neuros and genetics, triggers, structures, then the rest; by name inside each."""
from types import SimpleNamespace

import pytest

from app.services import cherry, orchard

CAT = [  # (blueprint id, hull/tile id, name, category, preset)
    (1, 1, "Zirnitra", "Dreadnoughts", orchard.HULL),
    (2, 2, "Avalanche", "Freighters", orchard.HULL),
    (3, 3, "Capital Armor Plates Blueprint", cherry.COMPONENTS, orchard.CAPS),
    (4, 4, "Capital Ship Maintenance Bay Blueprint", cherry.COMPONENTS, orchard.CAPS),
    (5, 5, "Capital Jump Drive FTL Blueprint", "FTLs", orchard.MISC),
    (6, 6, "Genetic Lock Preserver Blueprint", cherry.NEURO, orchard.MISC),
    (7, 7, "Capital Trigger Blueprint", "Triggers", orchard.MISC),
    (8, 8, "Astrahus Blueprint", cherry.STRUCTURES, orchard.STRUCT),
    (9, 9, "Capital Core Temperature Regulator Blueprint", cherry.CORE, orchard.MISC),
    (10, 10, "Odd Thing Blueprint", cherry.OTHER, orchard.MISC),
]


@pytest.fixture()
def fill(monkeypatch):
    monkeypatch.setattr(orchard, "catalog", lambda db, shop=False: [
        {"id": i, "tile": t, "name": n, "category": c, "preset": p} for i, t, n, c, p in CAT])
    return orchard.ItemOrder(None)


def _ln(type_id, copies=1, runs=10, asked=None):
    name = next(n for i, _t, n, _c, _p in CAT if i == type_id)
    return SimpleNamespace(type_id=type_id, name=name, copies=copies, runs=runs,
                           asked=runs if asked is None else asked)


def test_lines_follow_the_fill_order_then_names(fill):
    lines = [_ln(i) for i in (10, 9, 8, 7, 6, 5, 4, 3, 1, 2)]
    assert [ln.type_id for ln in fill.lines(lines)] == [2, 1, 3, 4, 5, 6, 7, 8, 9, 10]
    assert fill.label(2) == orchard.HULLS and fill.label(999) == cherry.OTHER


def test_the_request_dm_is_one_list_in_fill_order_with_the_count_first(fill):
    from app.discord_bot import card_parts
    text = "\n".join(orchard.group_lines(fill, [_ln(6, 2, 80), _ln(2, 8, 8), _ln(1, 1, 1, asked=1),
                                                _ln(3, 3, 30, asked=25)]))
    _desc, fields = card_parts(text)
    assert [f[0] for f in fields] == ["Items"]                     # no category headings
    assert fields[0][1].split("\n") == ["• **8×** Avalanche · 8 runs", "• **1×** Zirnitra · 1 run",
                                        "• **3×** Capital Armor Plates Blueprint · 30 runs · **wants 25**",
                                        "• **2×** Genetic Lock Preserver Blueprint · 80 runs"]


def test_the_inbox_dm_groups_copies_and_sorts_orchard_blueprints(fill):
    from app.discord_bot import card_parts
    from app.services import inbox_alerts
    items = ([SimpleNamespace(type_id=2, quantity=1, is_bpc=True, is_included=True) for _ in range(8)]
             + [SimpleNamespace(type_id=3, quantity=1, is_bpc=True, is_included=True),
                SimpleNamespace(type_id=1, quantity=1, is_bpc=True, is_included=True)])
    c = SimpleNamespace(from_name="Aldois", title="", items=items, volume_m3=0, price_isk=0,
                        reward_isk=0, status="finished", date_expired=None)
    names = {i: n for i, _t, n, _c, _p in CAT}
    names[2], names[1] = "Avalanche Blueprint", "Zirnitra Blueprint"   # as the contract names them
    _d, fields = card_parts(inbox_alerts.describe(c, names, {2: 1e9}, fill))
    got = dict((f[0], f[1]) for f in fields)
    assert got["Offers"] == ("• **8×** Avalanche Blueprint\n• **1×** Zirnitra Blueprint\n"
                             "• **1×** Capital Armor Plates Blueprint")
    assert got["Contents"] == "3 item types · 10 units"          # blueprints have no Jita value


def test_order_history_shows_the_count_first_in_fill_order(fill):
    """The page's own loop (the full page renders in test_orchard.py)."""
    from app.web.templating import templates
    o = SimpleNamespace(id=7, status="pending", created_at=None, contract_to="", name="Mate", note="",
                        reply="", lines=[_ln(6, 2, 80), _ln(2, 8, 8)])
    body = templates.env.from_string(
        '{% for ln in fill.lines(o.lines) %}<b class="or-n">{{ ln.copies }}×</b> {{ ln.name }}|{% endfor %}'
    ).render(fill=fill, o=o)
    assert body.index("8×</b> Avalanche") < body.index("2×</b> Genetic Lock Preserver")


# ------------------------------------------------------------------ Hauling customers: alt corps are one row
