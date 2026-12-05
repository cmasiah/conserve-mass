"""/freight and /freight_bulk: what people type, the Fountain-only rule, and the numbers they get back."""
import pytest

from app.models import MapSystem
from app.services import freight
from tests.test_haul_plan import _world


@pytest.mark.parametrize("text,want", [("340,000", 340_000), ("340,000.00", 340_000), ("340k", 340_000),
                                       ("123,345,678.00", 123_345_678), ("123m", 123e6), ("12b", 12e9),
                                       ("49.865.600", 49_865_600), ("1.5M", 1.5e6), ("5B", 5e9)])
def test_numbers_people_type(text, want):
    assert freight.parse_amount(text) == pytest.approx(want)


@pytest.mark.parametrize("text", ["", "abc", "12x", "-5"])
def test_junk_is_not_a_number(text):
    assert freight.parse_amount(text) is None


def _fountain(db):
    _world(db)
    for m in db.query(MapSystem).all():
        m.region_name = "Fountain"
    db.commit()


def test_only_fountain_systems_and_the_volume_cap(db):
    _fountain(db)
    outside = db.query(MapSystem).filter_by(name="E").one()
    outside.region_name = "Delve"
    db.commit()
    assert "isn't a Fountain system" in freight.quote(db, "courier", "E", "C-N4OD", "100k", "1b")["error"]
    assert "isn't a Fountain system" in freight.quote(db, "courier", "B", "nowhere", "100k", "1b")["error"]
    assert "at most 340,000" in freight.quote(db, "courier", "B", "C-N4OD", "340,001", "1b")["error"]
    assert "Volume must be" in freight.quote(db, "courier", "B", "C-N4OD", "lots", "1b")["error"]
    assert "Collateral must be" in freight.quote(db, "courier", "B", "C-N4OD", "100k", "lots")["error"]
    assert "error" not in freight.quote(db, "courier", "b", "c-n4od", "340,000.00", "123m")   # any capitalisation
    assert freight.fountain_names(db, "c-") == ["C-N4OD"]


def test_courier_reward_includes_the_collateral_fee_only_above_5b(db):
    _fountain(db)
    low = freight.quote(db, "courier", "B", "C-N4OD", "100k", "5b")
    high = freight.quote(db, "courier", "B", "C-N4OD", "100k", "7b")
    assert low["collateral_fee"] == 0 and high["collateral_fee"] == 10_000_000      # 0.5% of the 2b above 5b
    assert high["reward"] - low["reward"] == 10_000_000
    assert low["reward"] >= low["internal"]["cost"] * 1.25 - 1                       # the floor holds


def test_bulk_has_no_collateral_and_takes_more_than_one_hold(db):
    _fountain(db)
    r = freight.quote(db, "bulk", "B", "C-N4OD", "1.2m", None)
    assert r["collateral"] == 0 and r["collateral_fee"] == 0 and r["internal"]["hulls"] == 3
    big = freight.quote(db, "bulk", "B", "C-N4OD", "5m", None)                  # no cap on bulk: 5M m3 is a quote
    assert "error" not in big and big["internal"]["hulls"] == 3
    assert "check the volume" in freight.quote(db, "bulk", "B", "C-N4OD", "5b", None)["error"]
    assert freight.quote(db, "courier", "B", "C-N4OD", "1.2m", "1b")["error"].endswith("use /freight_bulk for more.")


def test_a_saved_competitor_route_sets_the_price(db):
    _fountain(db)
    from app.services import jf_pricing
    jf_pricing.save_competitor_route(db, "B", "C-N4OD", 80_000_000)
    db.commit()
    r = freight.quote(db, "courier", "B", "C-N4OD", "50k", "1b")
    assert r["reward"] == pytest.approx(0.9 * 80_000_000, rel=1e-3)


def test_the_embed_has_copy_fields_for_courier_collateral_reward(db):
    _fountain(db)
    from app.discord_bot import freight_embeds
    res = freight.quote(db, "courier", "B", "C-N4OD", "100k", "123,345,678")
    e, rw = freight_embeds(res)
    f = {x.name: x.value for x in e.fields}
    assert e.author.name == "Conserve Mass" and e.description.startswith("# B → C-N4OD · ")
    assert "Dynamic pricing" in e.description and "LY" in e.description
    assert f["Courier to"] == "```Conserve Mass```" and f["Collateral"] == "```123,345,678```"
    assert f["Expiration"] == "1 week" and f["Days to complete"] == "7 days"
    order = [x.name for x in e.fields if x.name != "\u200b"]
    assert order == ["Route", "Volume", "Expiration", "Days to complete", "Courier to", "Collateral",
                     "Rate", "Collateral fee"]
    # Reward: one copy box under a bigger heading of its own, with no repeat line.
    assert rw.description.startswith("## Reward") and rw.fields[0].value == f"```{res['reward']:,}```"
    bulk = {x.name for x in freight_embeds(freight.quote(db, "bulk", "B", "C-N4OD", "100k", None))[0].fields}
    assert "Collateral" not in bulk and "Collateral fee" not in bulk


def test_discount_shows_struck_list_price_and_marker(db):
    _fountain(db)
    from app.discord_bot import freight_embeds
    res = freight.quote(db, "courier", "B", "C-N4OD", "50k", "1b")
    assert res["discount_pct"] == 10 and res["list_price"] > res["reward"]
    reward = freight_embeds(res)[1]
    assert f"~~{res['list_price']:,} ISK~~" in reward.description
    assert f"```{res['reward']:,}```" == reward.fields[0].value
    assert "Discount: −10% applied" in reward.fields[1].value
    assert "market" not in next(x.value for x in freight_embeds(res)[0].fields if x.name == "Rate")
    res["discount_pct"] = 0
    plain = freight_embeds(res)[1]
    assert "~~" not in plain.description and len(plain.fields) == 1


def test_commands_are_registered_with_the_right_fields():
    from app.discord_bot import bot
    cmds = {c.name: [p.name for p in c.parameters] for c in bot.tree.get_commands()}
    assert cmds["freight"] == ["pickup_system", "destination", "volume", "collateral"]
    assert cmds["freight_bulk"] == ["pickup_system", "destination", "volume"]


def test_the_owner_embed_lists_only_the_pilots_flown_in_plain_words(db):
    _fountain(db)
    from app.discord_bot import internal_embed
    res = freight.quote(db, "courier", "B", "C-N4OD", "100k", "1b")
    crew = res["internal"]["crew"]
    assert crew and all(c["jumps"] > 0 and c["isotopes"] > 0 and c["isotope"].endswith("Isotopes") for c in crew)
    e = internal_embed(res)
    f = {x.name: x.value for x in e.fields}
    assert {"Trip cost", "Profit", "JFs", "Priced by", "Flown by"} <= set(f)
    assert "_TRIGGERED" not in f["Priced by"] and "APPLIED" not in f["Priced by"]
    assert crew[0]["pilot"] in f["Flown by"]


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
