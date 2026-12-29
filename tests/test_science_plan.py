"""Copies and invention a build needs first: what the science slots run before its jobs."""
import re
from types import SimpleNamespace

import pytest

from tests.test_characters import client, seeded      # noqa: F401 (fixtures)
from tests.test_manufacturing import HULL, PART, _as_logged_in_pilot, _naglfar_x2   # noqa: F401


def test_attempts_are_the_number_that_is_enough_nine_times_in_ten():
    from app.services.science_plan import attempts_for
    assert attempts_for(13, 0.496) == 33          # 27 on average, which falls short half the time
    assert attempts_for(1, 0.34) == 6 and attempts_for(5, 0.4) == 18
    assert attempts_for(3, 1.0) == 3 and attempts_for(0, 0.5) == 0 and attempts_for(4, 0.0) == 0
    assert attempts_for(13, 0.496, sure=0.5) <= 27 < attempts_for(13, 0.496, sure=0.99)


def test_copying_from_your_original_is_planned_and_counted_in_the_finish(client, seeded, monkeypatch):
    """Two hulls are two 1-run jobs, each from its own copy. With the original in hand the
    copies are yours to make: the Blueprints step lists them with the time they take, and
    "Finishes in" on the Plan step counts that time in front of the jobs."""
    from app.models import Blueprint, Character, SdeActivity
    from app.services import mfg, research_cost, science_plan
    from tests.test_db_locking import CHARS
    from tests.test_manufacturing import _skills
    _naglfar_x2(client, seeded, monkeypatch)
    for cid in CHARS:                                     # builders, so the jobs have a schedule and a finish
        seeded.get(Character, cid).track_slots = True
        _skills(seeded, cid, {"Industry": 5, "Advanced Industry": 5, "Mass Production": 4, "Reactions": 5,
                              "Capital Ship Construction": 3})
    seeded.commit()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    hull_bp = res.plan.steps[0].recipe.blueprint_type_id
    cost_without = res.total_before
    assert not res.bpc_own and res.bpc_cost == 0
    assert science_plan.plan(seeded, res)["rows"] == []                 # no original: not yours to make (the Orchard or the market)
    assert "Copy and invent first" not in client.get("/industry/build/blueprints").text
    seeded.add(Blueprint(item_id=50, owner_type="character", owner_id=1, type_id=hull_bp, location_id=1, location_flag="Hangar",
                         quantity=-1, material_efficiency=0, time_efficiency=0, runs=-1))
    seeded.add(SdeActivity(blueprint_type_id=hull_bp, activity="copying", time=36_000))
    seeded.commit()
    mfg.clear_caches()
    res = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    cov = next(d for d in res.coverage if d["blueprint_type_id"] == hull_bp)
    assert cov["status"] == "original" and cov["uncovered"] == [1, 1] and cov["short_jobs"] == 0
    sp = science_plan.plan(seeded, res)
    role = research_cost.facility(seeded, None)["role_time"] / 100
    # Science is not trained (0), Advanced Industry is 5: the levels of your science character.
    assert not sp["assumed"] and (sp["sci"], sp["adv"]) == (0, 5)
    one = 36_000 * (1 - 0.05 * sp["sci"]) * (1 - 0.03 * sp["adv"]) * (1 - role)
    row = sp["rows"][0]
    assert (row["kind"], row["copies"], row["runs"]) == ("copy", 2, 2)
    assert row["each"] == pytest.approx(one) and row["seconds"] == pytest.approx(2 * one)
    # What the copy jobs cost to install: 2% of the hull's estimated value a run, times the
    # system's copying index (less the structure's cut) plus tax and surcharge. It is in the
    # build's cost too, as the hull's copy cost a run.
    from app.services import mfg_calc as calc
    rec = mfg.recipes(seeded)[HULL]
    eiv = calc.eiv(rec.materials, 1, mfg.adjusted_prices(seeded, set(rec.materials)))
    fac = research_cost.facility(seeded, None)
    index = mfg.cost_index(seeded, fac["system_id"], "copying")[0] if fac["system_id"] else 0.0
    rate = index * (1 - fac["cost"] / 100) + (fac["tax"] + calc.SCC_SURCHARGE) / 100
    assert eiv > 0 and row["fee"] == pytest.approx(eiv * 0.02 * rate * 2) and sp["fees"] == pytest.approx(row["fee"])
    assert res.bpc_own == {HULL: pytest.approx(eiv * 0.02 * rate)} and res.bpc_cost == pytest.approx(row["fee"])
    from app.services import invention_advisor
    assert invention_advisor.t1_copy_fee(seeded, hull_bp) == pytest.approx(eiv * 0.02 * rate)   # the same fee prices a Tech I copy run in invention
    assert res.total_before == pytest.approx(cost_without + row["fee"])       # the copies' fee, and nothing else
    slots = max(1, sp["slots"]["free"] or sp["slots"]["total"] or 1)
    assert sp["seconds"] == pytest.approx(max(one, 2 * one / slots))      # spread over the free science slots, never under one job
    bps = client.get("/industry/build/blueprints").text
    block = bps.split('id="bw-science"')[1].split("</table>")[0]
    assert "Copy and invent first" in block and ">Copy</i>" in block and "before the jobs" in block
    assert '<span data-copy="Naglfar">Naglfar</span>' in block
    assert "Job fees</th>" in block and "in job fees" in block
    # A copy cost you typed yourself stands: the fee is not put over it.
    csrf = client.get("/industry/build/plan").text.split('name="csrf" value="')[1].split('"')[0]
    client.post("/industry/manufacturing/note", data={"csrf": csrf, "kind": "bpc", "type_id": HULL, "value": "150m"})
    seeded.expire_all()
    typed = mfg.compute(seeded, mfg.project_data(mfg.draft(seeded)))
    assert typed.bpc_each[HULL] == 150e6 and not typed.bpc_own
    plan = client.get("/industry/build/plan").text
    kpi = plan.split('<span class="k-l">Finishes in</span>')[1].split("</div>")[0]
    assert "copies first" in kpi and 'href="/industry/build/blueprints#bw-science"' in kpi
    assert re.search(r'\["Science first", "[^"]+", "\d+ jobs"\]', plan.replace("&#34;", '"'))
    # Planned on the original itself (one job, no copies): nothing to copy.
    cov_orig = [dict(d, bpo_planned=True, uncovered=[]) for d in res.coverage]
    assert science_plan.plan(seeded, SimpleNamespace(coverage=cov_orig, names=res.names, bpc_auto={}))["rows"] == []


def test_invention_is_planned_for_the_attempts_that_are_enough_and_the_tech_one_copies(seeded):
    """A Tech II item with no copy: the copies to invent, the attempts that are enough nine
    times in ten, the time they take, and the Tech I copy runs they eat (copied too when you
    hold that original)."""
    from app.models import Blueprint, SdeActivity, SdeProduct, SdeType
    from app.services import science_plan
    T1_BP, T2_BP, T2 = 880001, 880002, 880003
    for tid, name in ((T1_BP, "Widget I Blueprint"), (T2_BP, "Widget II Blueprint"), (T2, "Widget II")):
        seeded.add(SdeType(type_id=tid, name=name, group_id=1, category_id=7, volume=1.0, published=True))
    seeded.add(SdeProduct(blueprint_type_id=T2_BP, activity="manufacturing", type_id=T2, quantity=1))
    seeded.add(SdeProduct(blueprint_type_id=T1_BP, activity="invention", type_id=T2_BP, quantity=10, probability=0.34))
    seeded.add(SdeActivity(blueprint_type_id=T1_BP, activity="invention", time=60_000))
    seeded.add(SdeActivity(blueprint_type_id=T1_BP, activity="copying", time=1_000))
    seeded.commit()
    cov = [{"blueprint_type_id": T2_BP, "products": [T2], "activity": "manufacturing", "bpo_planned": False,
            "originals": 0, "uncovered": [10, 10, 10, 5], "status": "missing"}]
    res = SimpleNamespace(coverage=cov, names={T2: "Widget II"}, bpc_auto={T2: {"chance": 0.496, "runs": 10, "decryptor": "No decryptor"}})
    sp = science_plan.plan(seeded, res)
    row = sp["rows"][0]
    assert (row["kind"], row["copies"], row["runs"]) == ("invent", 4, 35)        # 35 runs, 10 to a copy
    assert row["attempts"] == science_plan.attempts_for(4, 0.496) and row["attempts_avg"] == 9 and row["attempts"] > row["attempts_avg"]
    inv = 60_000 * (1 - 0.03 * 4)
    assert row["each"] == pytest.approx(inv) and row["seconds"] == pytest.approx(inv * row["attempts"])
    assert row["t1"] == {"state": "none", "runs": row["attempts"], "seconds": 0.0}  # no Tech I blueprint: the runs to get
    # A few Tech I copies in the hangar: only what they do not cover is short.
    seeded.add(Blueprint(item_id=60, owner_type="character", owner_id=1, type_id=T1_BP, location_id=1, location_flag="Hangar",
                         quantity=-2, material_efficiency=0, time_efficiency=0, runs=5))
    seeded.commit()
    assert science_plan.plan(seeded, res)["rows"][0]["t1"] == {"state": "copies", "runs": row["attempts"] - 5, "seconds": 0.0}
    # The Tech I original: its copies are made too, one run an attempt, and that time counts.
    seeded.add(Blueprint(item_id=61, owner_type="character", owner_id=1, type_id=T1_BP, location_id=1, location_flag="Hangar",
                         quantity=-1, material_efficiency=0, time_efficiency=0, runs=-1))
    seeded.commit()
    # The advisor prices the Tech I copy run an attempt uses at its copy job's fee (it was free).
    from app.services import invention_advisor
    assert invention_advisor.t1_copy_fee(seeded, T1_BP) == 0.0          # this made-up item has no recipe: no value, no fee
    with_orig = science_plan.plan(seeded, res)["rows"][0]
    t1_time = 1_000 * row["attempts"] * (1 - 0.05 * 4) * (1 - 0.03 * 4)
    assert with_orig["t1"]["state"] == "original" and with_orig["t1"]["seconds"] == pytest.approx(t1_time)
    assert with_orig["seconds"] == pytest.approx(inv * row["attempts"] + t1_time)
