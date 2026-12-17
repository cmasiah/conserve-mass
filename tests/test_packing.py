"""Whole items into jump freighter holds: packaged ships never split, filler tops up."""
from app.services.hauling_v2 import board, packing
from tests.test_hauling_v2_center import center  # noqa: F401 (fixture)

HOLD = 343_704.0
# the job from R3W-XU: 16 Prowler (20k), 18 Sabre (5k), 10 Vargur (50k), 6 Widow (50k) = 1,210,000 m³
SHIPS = [(1, 20_000.0, 16), (2, 5_000.0, 18), (3, 50_000.0, 10), (4, 50_000.0, 6)]


def test_packaged_ships_pack_whole_and_need_four_loads():
    whole, loose = packing.lumps(SHIPS + [(9, 0.01, 1000)])
    assert len(whole) == 4 and round(loose, 2) == 10.0
    holds, left = packing.pack(whole, 0.0, packing.repeat(HOLD))
    assert left == 0 and len(holds) == 4
    assert all(h.m3 <= HOLD for h in holds) and sum(h.m3 for h in holds) == 1_210_000
    assert holds[0].lumps[3] + holds[0].lumps[4] == 6 and holds[0].m3 == 340_000        # 6 battleships + 2 Prowlers
    assert packing.planned_m3(whole, 0.0, HOLD) == 3 * HOLD + holds[-1].m3             # plan as many loads as packed
    small, filler = packing.pack([], 500_000.0, packing.repeat(HOLD))
    assert [round(h.m3) for h in small] == [343_704, 156_296] and filler == 0


def test_the_manifest_says_what_each_hull_loads(center, monkeypatch):
    from app.models import ContractItem, EntityName
    from app.services import jump
    from app.services.bulk_plan import VOLUMES_KEY
    db, job = center
    for tid, name in ((1, "Prowler"), (2, "Sabre"), (3, "Vargur"), (4, "Widow")):
        db.merge(EntityName(entity_id=tid, name=name, category="inventory_type"))
    jump._set_json(db, VOLUMES_KEY, {"1": 20_000, "2": 5_000, "3": 50_000, "4": 50_000})
    for rid, (tid, _u, qty) in enumerate(SHIPS, start=1):           # all on the pickup in B
        db.add(ContractItem(record_id=rid, contract_id=7, type_id=tid, quantity=qty, is_included=True))
    db.get(__import__("app.models", fromlist=["Contract"]).Contract, 7).volume_m3 = 1_210_000
    db.commit()
    run = board.plan_selection(db, [job.id], [])
    loads = [st for st in run["steps"] if st["kind"] == "load" and st["system"] == "B"]
    packed = [(name, m3, st["cargo"][name]) for st in loads for name, m3 in st["m3"].items()]
    assert sum(m3 for _n, m3, _c in packed) == 1_210_000
    hold = max(p.hold for p in run["pilots"])
    assert all(m3 <= hold + 1 for _n, m3, _c in packed)
    units = {}
    for _n, _m, c in packed:
        for item, n in c["lines"]:
            units[item] = units.get(item, 0) + n
    assert units == {"Prowler": 16, "Sabre": 18, "Vargur": 10, "Widow": 6}
    assert not run["errors"]


def test_hull_loads_plan_the_whole_job_ahead_and_show_in_the_drawer(center, monkeypatch):
    test_the_manifest_says_what_each_hull_loads(center, monkeypatch)
    db, job = center
    h = board.hull_loads(db, job)
    assert h["whole"] and h["hull"] == "jump freighter" and h["left"] == 0
    units = {}
    for hold in h["holds"]:
        assert hold["m3"] <= hold["capacity"] + 1
        for name, n in hold["lines"]:
            units[name] = units.get(name, 0) + n
    assert units == {"Prowler": 16, "Sabre": 18, "Vargur": 10, "Widow": 6}
    card = board.card(db, f"job:{job.id}")
    assert card["hulls"]["holds"] and any(r["m3"] > 0 for r in card["cargo"]["rows"])   # volumes known now


def test_hull_loads_of_small_items_read_the_same_as_the_flight_manifest(center, monkeypatch):
    """515,000 m³ of small items, two hulls: the manifest flies 257,500 m³ each on 2 ORE expanders
    (cheaper than one full hull and one part-loaded), and the Hull loads tab says the same."""
    from app.models import Contract, ContractItem
    from app.services import jump
    from app.services.bulk_plan import VOLUMES_KEY
    from app.services.hauling_v2 import fleet
    from tests.test_hauling_v2_planner import _pilot
    db, job = center
    monkeypatch.setattr(fleet, "detect", lambda db, s=None: [_pilot("Lucretia", 1), _pilot("Nyxx", 2)])
    jump._set_json(db, VOLUMES_KEY, {"9": 1.0})
    db.get(Contract, 6).volume_m3 = 0.0
    db.get(Contract, 7).volume_m3 = 515_000.0
    db.add(ContractItem(record_id=90, contract_id=7, type_id=9, quantity=515_000, is_included=True))
    db.commit()
    run = board.plan_selection(db, [job.id], [])
    flown = [(round(m3), st["expanders"].get(name, 0)) for st in run["steps"] if st["kind"] == "load"
             for name, m3 in st["m3"].items()]
    assert flown == [(257_500, 2), (257_500, 2)] and not run["errors"]
    h = board.card(db, f"job:{job.id}")["hulls"]
    assert h["as_flown"] and [(round(x["m3"]), x["ore"]) for x in h["holds"]] == flown
    assert all(x["m3"] <= x["capacity"] + 1 for x in h["holds"])
    from app.web.templating import templates
    html = templates.get_template("partials/hv2_hulls.html").render(H=h)
    assert html.count("ORE REFIT · 2") == 2 and "split for the least fuel" in html


def test_a_two_way_shuttle_packs_whole_ships_and_refits_only_when_the_fit_changes(center):
    from app.models import ContractItem, EntityName
    from app.services import hauls, jump
    from app.services.bulk_plan import VOLUMES_KEY
    from app.services.hauling_v2 import planner as pl
    from tests.test_hauling_v2_center import _contract
    db, _job = center
    db.merge(EntityName(entity_id=11, name="Raven", category="inventory_type"))
    jump._set_json(db, VOLUMES_KEY, {"11": 50_000})
    out_c = _contract(db, 30, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=101, volume=1_500_000)
    back_c = _contract(db, 31, issuer=9006, name="Bulk Bob", corp=5006, kind="item_exchange", frm=104, volume=700_000)
    db.add(ContractItem(record_id=900, contract_id=30, type_id=11, quantity=30, is_included=True))   # 30 Ravens out
    big, small = hauls.take_in(db, out_c, None), hauls.take_in(db, back_c, None)
    big.dest_system_id, small.dest_system_id = 4, 1
    db.commit()
    run = board.plan_selection(db, [big.id, small.id], [])
    assert run["pair"] and not run["errors"]
    steps = run["steps"]
    outs = [st for st in steps if st["kind"] == "load" and st["system"] == "AC2E-3"]
    assert outs and all(m3 % 50_000 == 0 for st in outs for m3 in st["m3"].values())          # whole hulls only
    ravens = sum(n for st in outs for name, m3 in st["m3"].items() for _i, n in st["cargo"][name]["lines"])
    assert ravens == 30
    fit, regains = {}, 0
    for i, st in enumerate(steps):
        nxt = steps[i + 1] if i + 1 < len(steps) else None
        if st["kind"] == "unload" and nxt is not None and nxt["kind"] == "load" and nxt["system_id"] == st["system_id"]:
            assert pl.BADGE_ECON not in st["badges"] or st["econ"]          # delivered and loading again: expanders stay
            regains += 1
        if st["kind"] == "load":
            for name, k in st["expanders"].items():
                assert k > fit.get(name, 0)                                  # a refit only when it needs more room
                fit[name] = k
        if st["kind"] == "unload":
            if pl.BADGE_ECON in st["badges"]:
                for name in (st["econ"] or st["m3"]):
                    fit[name] = 0
    assert regains >= 2
    last = next(st for st in reversed(steps) if st["kind"] == "unload")
    assert pl.BADGE_ECON in last["badges"]                            # the run ends empty: economizers back on
