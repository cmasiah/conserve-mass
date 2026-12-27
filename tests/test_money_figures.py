"""Money figures: the real extra on each buy line, and contract sales in a build's actual profit."""
import pytest

from tests.test_characters import client, seeded      # noqa: F401 (fixtures)
from tests.test_manufacturing import _as_logged_in_pilot   # noqa: F401  (pages run as the test pilot)


# ------------------------------------------------------------------ L3: the extra you set against the extra you buy

def test_each_buy_line_shows_what_the_extra_and_the_rounding_really_add(client, seeded, monkeypatch):
    """The amount gets the extra %, then rounds up a tidy step, so 15% can really be 30%. The
    amounts stay as they are; each line now says what was really added, and an amount typed
    under the need shows as a shortfall."""
    import re
    from app.services import mfg, mfg_supply as supply
    from tests.test_manufacturing import _naglfar_x2
    csrf = _naglfar_x2(client, seeded, monkeypatch)
    assert mfg.buffered(456, 15) == 600 and mfg.buffered(1150, 15) == 1400       # the ladder itself is unchanged
    seeded.expire_all()
    data = mfg.project_data(mfg.draft(seeded))
    res = mfg.compute(seeded, data)
    pct = float(mfg.settings(seeded).get("buy_buffer_pct", 15) or 0)
    grp = supply.groups_for(seeded, set(res.plan.buy))
    want = {}
    for t, n in res.plan.buy.items():
        if n > 0:
            rule = supply.round_rule((res.price_detail.get(t) or {}).get("category"), grp.get(t))
            want[t] = (mfg.buffered(n, pct, rule) - n) / n * 100
    assert want and any(v > pct + 0.05 for v in want.values())        # the test world has a line that rounds past the extra
    page = client.get("/industry/build/buy").text
    assert ">Extra</th>" in page
    shown = [float(x) for x in re.findall(r'<td class="num (?:dim|warn|neg)" data-v="(-?[\d.]+)" data-tip-head="Extra"', page)]
    assert {round(v, 2) for v in shown} == {round(v, 2) for v in want.values()}      # every line, its own figure
    worst = max(want.values())
    assert f"{worst:+.1f}%" in page and "Really added" in page

    # An amount typed under the need: the line says how far short it is.
    tid, need = next((t, n) for t, n in res.plan.buy.items() if n >= 10)
    client.post("/industry/manufacturing/buy-qty", data={"csrf": csrf, "type_id": tid, "qty": str(need // 2)})
    page = client.get("/industry/build/buy").text
    short = (need // 2 - need) / need * 100
    assert f'class="num neg" data-v="{short:.2f}"' in page and f"{short:+.1f}%" in page
