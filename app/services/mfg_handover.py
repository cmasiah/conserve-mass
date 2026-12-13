"""Who can reach the stock: hand-overs between hangars in the same structure.

The plan counts every watched stack in a structure as on hand. In the game a stack sits in
someone's hangar: a character's own hangar only that character can use; a corp's divisions
only its members. Each job's builder comes from the slot plan, so for every structure we
check that the builder can reach what their jobs take, and list what has to change hands:

  before  stock in another owner's hangar (Synthetic Synapses in your main's hangar that a
          home-corp character needs)
  after   items one builder makes that another builder uses (gas reactions made in the corp
          hangar, used by your main's Genetics jobs)
  deliver hauled or bought goods that end with a builder outside the home corps (they arrive
          in a corp hangar; the builder needs them in their own)

Home-corp builders are taken to run corp jobs (output in the corp hangar); anyone else runs
personal jobs (output in their own hangar).
"""
from __future__ import annotations

import math
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Character, Corporation


def _site_of(res, st) -> int | None:
    if st.recipe.activity == "reaction":
        return res.react_site or res.build_site
    return (res.item_site or {}).get(st.type_id, res.build_site)


def pockets(db: Session) -> dict[tuple[int, str, int], dict[int, int]]:
    from app.web.routes.assets import watched_pockets
    return watched_pockets(db)


def plan(db: Session, res, slots, held: dict | None = None) -> dict:
    """{"moves": [...], "builders": {product: [names]}}. Each move: site, kind (before /
    after / deliver), from / to pocket labels, items [{type_id, name, qty, value, for}]."""
    if not res or not res.build_site or slots is None:
        return {"moves": [], "builders": {}}
    held = pockets(db) if held is None else held
    chars = {c.character_id: c for c in db.scalars(select(Character))}
    corps = {c.corporation_id: c for c in db.scalars(select(Corporation))}
    home_corps = {cid for cid, c in corps.items() if c.is_home}

    def corp_of(cid):
        c = chars.get(cid)
        return c.corporation_id if c else None

    def is_home(cid):
        return corp_of(cid) in home_corps

    def out_pocket(cid):
        return ("corp", corp_of(cid)) if is_home(cid) and corp_of(cid) else ("char", cid)

    def reach(cid):
        r = {("char", cid)}
        if corp_of(cid):
            r.add(("corp", corp_of(cid)))
        return r

    def label(p):
        kind, oid = p
        if kind == "corp":
            c = corps.get(oid)
            return f"{(c.ticker and '[' + c.ticker + '] ') or ''}{(c.name if c else None) or 'Corp'} corp hangar"
        if kind == "haul":
            return "the haul / purchase"
        c = chars.get(oid)
        return f"{c.name if c else oid}'s hangar"

    # Who runs each item, and how many runs.
    share: dict[int, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for b in slots.builders:
        for j in b.jobs:
            share[j["type_id"]][b.character.character_id] += j["runs"]
    names = res.names

    need = defaultdict(lambda: defaultdict(int))        # (site, cid) -> {type: n}
    made = defaultdict(lambda: defaultdict(int))        # (site, pocket) -> {type: n}
    feeds = defaultdict(lambda: defaultdict(set))       # (site, cid) -> {type: {product}}
    for st in res.plan.steps:
        site = _site_of(res, st)
        who = share.get(st.type_id) or {}
        total = sum(who.values()) or 0
        if not site or not total:
            continue
        for m, q in st.materials.items():
            for cid, n in _shares(q, who, total).items():
                need[(site, cid)][m] += n
                feeds[(site, cid)][m].add(st.type_id)
        for cid, runs in who.items():
            made[(site, out_pocket(cid))][st.type_id] += runs * st.recipe.units_per_run

    stock = defaultdict(lambda: defaultdict(int))       # (site, pocket) -> {type: n}
    for (site, kind, oid), d in held.items():
        for t, n in d.items():
            stock[(site, (kind, oid))][t] += n

    moves = defaultdict(lambda: defaultdict(int))       # (site, kind, from, to) -> {type: n}
    move_for = defaultdict(lambda: defaultdict(set))
    # Earlier waves first: what they make is there for the later ones.
    depth = {st.type_id: st.depth for st in res.plan.steps}
    order = sorted(need, key=lambda k: -max((depth.get(p, 0) for d in feeds[k].values() for p in d), default=0))
    for site, cid in order:
        mine = reach(cid)
        dest = out_pocket(cid) if is_home(cid) else ("char", cid)
        for t, n in sorted(need[(site, cid)].items()):
            left = n
            for pool, kind in ((stock, "before"), (made, "after")):
                pk = [k for k in pool if k[0] == site]
                # own hangars first, then anyone else's in the same structure
                for k in sorted(pk, key=lambda k: (k[1] not in mine, -pool[k].get(t, 0))):
                    if left <= 0:
                        break
                    take = min(left, pool[k].get(t, 0))
                    if take <= 0:
                        continue
                    pool[k][t] -= take
                    left -= take
                    if k[1] not in mine:
                        moves[(site, kind, k[1], dest)][t] += take
                        move_for[(site, kind, k[1], dest)][t] |= feeds[(site, cid)][t]
            if left > 0 and not is_home(cid):
                moves[(site, "deliver", ("haul", 0), dest)][t] += left
                move_for[(site, "deliver", ("haul", 0), dest)][t] |= feeds[(site, cid)][t]

    from app.services import mfg_supply as supply
    info = supply.site_info(db, {k[0] for k in moves})
    out = []
    for (site, kind, frm, to), items in moves.items():
        rows = [{"type_id": t, "name": names.get(t, str(t)), "qty": n, "value": n * (res.price.get(t) or 0),
                 "m3": n * _vol(res, t),
                 "for": sorted(names.get(p, str(p)) for p in move_for[(site, kind, frm, to)][t])}
                for t, n in sorted(items.items(), key=lambda kv: names.get(kv[0], "")) if n > 0]
        if not rows:
            continue
        s = info.get(site, {})
        out.append({"site": site, "site_label": s.get("name", str(site)), "system": s.get("system", ""),
                    "kind": kind, "from": frm, "to": to, "from_label": label(frm), "to_label": label(to),
                    "items": rows, "value": sum(r["value"] for r in rows), "m3": sum(r["m3"] for r in rows),
                    "key": f"hand:{site}:{kind}:{frm[0]}{frm[1]}>{to[0]}{to[1]}"})
    order_k = {"before": 0, "deliver": 1, "after": 2}
    out.sort(key=lambda m: (order_k[m["kind"]], -m["value"]))
    who_builds = {t: sorted(chars[c].name for c in d if c in chars) for t, d in share.items()}
    return {"moves": out, "builders": who_builds}


def _shares(q: int, who: dict[int, int], total: int) -> dict[int, int]:
    """q units split by each builder's runs, in whole units that add up to exactly q (the
    biggest leftovers get the spare units)."""
    exact = {cid: q * runs / total for cid, runs in who.items()}
    out = {cid: math.floor(v) for cid, v in exact.items()}
    for cid in sorted(exact, key=lambda c: (-(exact[c] - out[c]), c))[:q - sum(out.values())]:
        out[cid] += 1
    return out


def _vol(res, t: int) -> float:
    ty = (res.types or {}).get(t)
    return float((ty.packaged_volume or ty.volume or 0) if ty else 0)


def how(m: dict) -> str:
    """One line on how to make the hand-over happen in the game."""
    if m["kind"] == "deliver":
        return f"Hauled or bought items land in a corp hangar: contract them to {m['to_label'].replace(chr(39) + 's hangar', '')}."
    frm, to = m["from"], m["to"]
    if frm[0] == "char" and to[0] == "corp":
        return "Item exchange contract to the corporation (or a corp member takes a trade)."
    if frm[0] == "corp" and to[0] == "char":
        return f"A corp member contracts them to {m['to_label'].replace(chr(39) + 's hangar', '')}."
    return "Item exchange contract or a trade in the station."
