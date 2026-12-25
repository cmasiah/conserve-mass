"""A big made-up build for the Manufacturing page: three capital hulls over deep, shared chains
(parts -> composites -> intermediates -> fuel blocks), about the size of a real capital order."""
import random

from tests.test_manufacturing import GAS, PYE, TRIT, _naglfar_x2

HULLS = (70001, 70002, 70003)


def big_build(client, seeded, monkeypatch) -> str:
    """Three hulls on the build list (5, 5 and 3 of them). Returns the csrf token."""
    from app.db import utcnow
    from app.models import (AdjustedPrice, MarketPrice, SdeActivity, SdeBlueprint, SdeMaterial, SdeProduct, SdeType)
    from app.services import mfg
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    db, rnd = seeded, random.Random(7)
    raws = [TRIT, PYE, GAS] + list(range(71000, 71040))            # minerals, moon goo, PI
    fuel = list(range(72000, 72004))                               # fuel blocks: 9 raws each
    inter = list(range(73000, 73030))                              # intermediates: 2 raws + a fuel block
    comp = list(range(74000, 74040))                               # composites: 2 intermediates + a fuel block
    parts = list(range(75000, 75030))                              # capital parts: 5 raws + 4 composites
    made: dict[int, tuple[str, dict[int, int], int]] = {}
    for t in fuel:
        made[t] = ("manufacturing", {m: 50 for m in rnd.sample(raws, 9)}, 40)
    for t in inter:
        made[t] = ("reaction", {**{m: 100 for m in rnd.sample(raws, 2)}, rnd.choice(fuel): 5}, 200)
    for t in comp:
        made[t] = ("reaction", {**{m: 100 for m in rnd.sample(inter, 2)}, rnd.choice(fuel): 5}, 300)
    for t in parts:
        made[t] = ("manufacturing", {**{m: 5000 for m in rnd.sample(raws, 5)}, **{m: 40 for m in rnd.sample(comp, 4)}}, 1)
    for t in HULLS:
        made[t] = ("manufacturing", {**{m: 10 for m in rnd.sample(parts, 22)}, **{m: 90000 for m in rnd.sample(raws, 4)}}, 1)
    names = {**{t: f"Raw {t}" for t in raws[3:]}, **{t: f"Fuel Block {t}" for t in fuel},
             **{t: f"Intermediate {t}" for t in inter}, **{t: f"Composite {t}" for t in comp},
             **{t: f"Capital Part {t}" for t in parts}, **{t: f"Hull {t}" for t in HULLS}}
    group = {**{t: 18 for t in raws}, **{t: 873 for t in fuel + parts}, **{t: 429 for t in inter + comp},
             **{t: 485 for t in HULLS}}
    now = utcnow()
    for t, n in names.items():
        db.add(SdeType(type_id=t, name=n, group_id=group[t], category_id=6 if t in HULLS else 4, volume=1.0,
                       packaged_volume=1.0, portion_size=1, published=True))
        db.add(AdjustedPrice(type_id=t, adjusted=100.0, average=100.0, updated_at=now))
        db.add(MarketPrice(type_id=t, jita_buy=100.0, jita_sell=110.0, source="fuzzwork", updated_at=now))
    for t, (act, mats, per_run) in made.items():
        bp = t + 100_000
        db.add(SdeType(type_id=bp, name=f"{names[t]} Blueprint", group_id=1888 if act == "reaction" else 105,
                       category_id=9, volume=0.01, portion_size=1, published=True))
        db.add(SdeBlueprint(blueprint_type_id=bp, max_runs=1 if t in HULLS else 40))
        db.add(SdeActivity(blueprint_type_id=bp, activity=act, time=3600))
        db.add(SdeProduct(blueprint_type_id=bp, activity=act, type_id=t, quantity=per_run))
        for m, q in mats.items():
            db.add(SdeMaterial(blueprint_type_id=bp, activity=act, type_id=m, quantity=q))
    db.commit()
    mfg.clear_caches()
    client.post("/industry/manufacturing/row/0", data={"csrf": csrf, "delete": "1"})
    for t, n in zip(HULLS, (5, 5, 3)):
        client.post("/industry/manufacturing/add", data={"csrf": csrf, "type_id": t, "units": str(n), "me": "0", "te": "0"})
        client.post(f"/industry/manufacturing/price-skip/{t}", data={"csrf": csrf})     # no sale-price prompt
    db.expire_all()
    return csrf
