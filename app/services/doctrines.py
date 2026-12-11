"""Initiative doctrines: the ships and fits you're required to have, against what you own.

Each doctrine is an EFT fit (pasted from the game or Pyfa). The fits that came with the app
live in app/data/doctrines/*.eft; edits made on the page are kept in the settings table and
win over the bundled ones.

For every doctrine the page shows the best matching hulls you own (any character or corp
hangar), who owns each and where it sits, and for each one what the fit is missing or has
wrong. A doctrine with no hull at all is marked missing, priced at Jita sell (hull, fit and
drones), and everything missing adds up to one "to be fully ready" figure. Cargo (ammo,
scripts, spares) is a separate checklist with its own price.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Asset, EntityName, Setting, TypeInfo
from app.models.manufacturing import SdeType

BUNDLED = Path(__file__).resolve().parent.parent / "data" / "doctrines"
KEY = "doctrines:list"            # [{key, name, need, eft}] once anything is edited on the page
SLOT_FLAGS = ("LoSlot", "MedSlot", "HiSlot", "RigSlot", "SubSystemSlot")
DRONE_FLAGS = ("DroneBay", "FighterBay", "FighterTube")
CHARGE_CAT, DRONE_CATS = 8, (18, 87)
NAMES = {"volleyballers": "VolleyBallers", "stoat": "STOAT"}   # spelled as the corp spells them
_QTY = re.compile(r"^(.*\S)\s+x(\d+)$")
BANK_ORDER = ("Low", "Mid", "High", "Rig", "Subsystem")    # the order EFT writes its slot sections in
_EMPTY = re.compile(r"^\[empty (low|med|mid|high|rig|subsystem)", re.I)
_BANK_WORD = {"low": "Low", "med": "Mid", "mid": "Mid", "high": "High", "rig": "Rig", "subsystem": "Subsystem"}


# ------------------------------------------------------------------ reading a fit

@dataclass
class Fit:
    hull: str
    name: str
    modules: Counter = field(default_factory=Counter)      # by name
    drones: Counter = field(default_factory=Counter)
    cargo: Counter = field(default_factory=Counter)
    error: str = ""
    banks: dict = field(default_factory=dict)              # module name -> Low | Mid | High | Rig | Subsystem


def parse_eft(text: str, categories: dict[str, int] | None = None) -> Fit:
    """An EFT block: [Hull, Name], then slot sections (one module per line, an optional
    ", charge" after it), then drones and cargo as "Name xN". Drones are told from cargo by
    their item category when known, otherwise the first quantity section is the drones."""
    lines = [ln.rstrip() for ln in (text or "").strip().splitlines()]
    head = re.match(r"^\[(.+?),\s*(.*)\]$", lines[0].strip()) if lines else None
    if not head:
        return Fit("", "", error="The first line must be [Hull, Fit name]")
    fit = Fit(head.group(1).strip(), head.group(2).strip())
    blocks, cur = [], []
    for ln in lines[1:]:
        if ln.strip():
            cur.append(ln.strip())
        elif cur:
            blocks.append(cur)
            cur = []
    if cur:
        blocks.append(cur)
    qty_blocks, n_qty = 0, sum(1 for b in blocks if all(_QTY.match(ln) for ln in b))
    mod_blocks = 0
    for block in blocks:
        rows = [_QTY.match(ln) for ln in block]
        if all(rows):                                          # drones or cargo
            qty_blocks += 1
            for m in rows:
                name, n = m.group(1).strip(), int(m.group(2))
                cat = (categories or {}).get(name.lower())
                is_drone = cat in DRONE_CATS if cat is not None else qty_blocks == 1 and n_qty > 1
                (fit.drones if is_drone else fit.cargo)[name] += n
            continue
        # Which bank this section is: an "[Empty Med slot]" line says so, else its place in the
        # usual order (low, mid, high, rigs, subsystems).
        said = next((_BANK_WORD[m.group(1).lower()] for m in map(_EMPTY.match, block) if m), None)
        bank = said or (BANK_ORDER[mod_blocks] if mod_blocks < len(BANK_ORDER) else "")
        mod_blocks += 1
        for ln in block:
            if ln.startswith("[Empty") or ln.startswith("[empty"):
                continue
            m = _QTY.match(ln)
            if m:                                              # a stray "x1" among modules: cargo
                fit.cargo[m.group(1).strip()] += int(m.group(2))
                continue
            name = ln.split(",")[0].replace("/OFFLINE", "").strip()
            fit.modules[name] += 1
            fit.banks.setdefault(name, bank)
    return fit


# ------------------------------------------------------------------ the list

def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "fit"


def bundled() -> list[dict]:
    out = []
    for p in sorted(BUNDLED.glob("*.eft")):
        eft = p.read_text()
        f = parse_eft(eft)
        stem = re.sub(r"^\d+-", "", p.stem)
        name = NAMES.get(stem) or stem.replace("-", " ").title()
        out.append({"key": _slug(name), "name": name, "need": 1, "eft": eft, "hull": f.hull})
    return out


def listing(db: Session) -> list[dict]:
    row = db.get(Setting, KEY)
    if row is None:
        return bundled()
    try:
        return json.loads(row.value) or []
    except ValueError:
        return bundled()


def save_listing(db: Session, items: list[dict]) -> None:
    row = db.get(Setting, KEY) or Setting(key=KEY, value="[]")
    row.value = json.dumps(items)
    db.merge(row)


def upsert(db: Session, key: str, name: str, need: int, eft: str) -> str:
    """Add or replace one doctrine; returns its key."""
    items = listing(db)
    f = parse_eft(eft)
    if f.error:
        raise ValueError(f.error)
    name = name.strip() or f.name or f.hull
    key = key or _slug(name)
    entry = {"key": key, "name": name, "need": max(1, min(50, need)), "eft": eft.strip() + "\n", "hull": f.hull}
    for i, it in enumerate(items):
        if it["key"] == key:
            items[i] = entry
            break
    else:
        if any(it["key"] == key for it in items):
            key = entry["key"] = f"{key}-{len(items)}"
        items.append(entry)
    save_listing(db, items)
    return key


def remove(db: Session, key: str) -> None:
    save_listing(db, [it for it in listing(db) if it["key"] != key])


# ------------------------------------------------------------------ names to item types

def type_ids(db: Session, names: set[str]) -> dict[str, int]:
    """Item names (any case) → type ids, from CCP's static data, then names seen before."""
    want = {n.lower(): n for n in names}
    out: dict[str, int] = {}
    keys = list(want)
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        for tid, nm in db.execute(select(SdeType.type_id, SdeType.name).where(func.lower(SdeType.name).in_(chunk))):
            out.setdefault(nm.lower(), tid)
        for tid, nm in db.execute(select(EntityName.entity_id, EntityName.name).where(
                func.lower(EntityName.name).in_([k for k in chunk if k not in out]))):
            out.setdefault(nm.lower(), tid)
    return {want[k]: v for k, v in out.items() if k in want}


def categories(db: Session, ids: set[int]) -> dict[int, int]:
    cats = {t: c for t, c in db.execute(select(SdeType.type_id, SdeType.category_id).where(SdeType.type_id.in_(ids))) if c}
    for t, c in db.execute(select(TypeInfo.type_id, TypeInfo.category_id).where(TypeInfo.type_id.in_(ids))):
        if c and t not in cats:
            cats[t] = c
    return cats


async def learn_names(db: Session, names: set[str]) -> int:
    """Ask ESI for item names the static data doesn't know; remembers them as names seen."""
    from app.esi import client as esi
    missing = sorted(set(names) - set(type_ids(db, names)))
    if not missing:
        return 0
    try:
        res = await esi.post("/universe/ids", missing[:500])
    except Exception:  # noqa: BLE001 — offline: the page lists them as unknown
        return 0
    got = 0
    for it in (res or {}).get("inventory_types") or []:
        if db.get(EntityName, it["id"]) is None:
            db.add(EntityName(entity_id=it["id"], name=it["name"], category="inventory_type"))
            got += 1
    db.commit()
    return got


# ------------------------------------------------------------------ against what you own

def _contents(db: Session, ship_ids: list[int]) -> dict[int, dict[str, Counter]]:
    """Per ship: fitted modules, drones and everything else aboard (by type id)."""
    out: dict[int, dict[str, Counter]] = {i: {"modules": Counter(), "drones": Counter(), "cargo": Counter(),
                                              "rigs": Counter()} for i in ship_ids}
    if not ship_ids:
        return out
    rows = db.execute(select(Asset.item_id, Asset.location_id, Asset.type_id, Asset.quantity, Asset.location_flag)
                      .where(Asset.location_id.in_(ship_ids))).all()
    cats = categories(db, {r.type_id for r in rows})
    inner_of: dict[int, int] = {}
    for r in rows:
        flag = r.location_flag or ""
        box = out[r.location_id]
        if any(flag.startswith(p) and flag[len(p):].isdigit() for p in SLOT_FLAGS):
            box["cargo" if cats.get(r.type_id) == CHARGE_CAT else "modules"][r.type_id] += r.quantity if cats.get(r.type_id) == CHARGE_CAT else 1
            if flag.startswith("RigSlot"):
                box["rigs"][r.type_id] += 1
        elif flag in DRONE_FLAGS:
            box["drones"][r.type_id] += r.quantity
        else:
            box["cargo"][r.type_id] += r.quantity
            inner_of[r.item_id] = r.location_id
    frontier = list(inner_of)
    for _ in range(3):                                         # what sits in containers aboard
        if not frontier:
            break
        nxt = {}
        for r in db.execute(select(Asset.item_id, Asset.location_id, Asset.type_id, Asset.quantity)
                            .where(Asset.location_id.in_(frontier))):
            ship = inner_of[r.location_id]
            out[ship]["cargo"][r.type_id] += r.quantity
            nxt[r.item_id] = ship
        inner_of, frontier = nxt, list(nxt)
    return out


def _diff(need: Counter, have: Counter) -> tuple[Counter, Counter]:
    return need - have, have - need


T2_META = 2                     # CCP's meta group for Tech II


def _meta(db: Session, ids: set[int]) -> dict[int, tuple]:
    """type id → (name, market group, meta group) from the static data."""
    return {t: (n, mg, meta) for t, n, mg, meta in db.execute(
        select(SdeType.type_id, SdeType.name, SdeType.market_group_id, SdeType.meta_group_id).where(SdeType.type_id.in_(ids)))}


def is_upgrade(need: tuple | None, have: tuple | None) -> bool:
    """Is the fitted module the Tech II version of the one the fit asks for? "X I" → "X II",
    or the same market group (the same module, any size and kind) going from a Tech I /
    meta variant to Tech II. Faction and officer versions are not counted as upgrades."""
    if not need or not have:
        return False
    (n_name, n_mg, n_meta), (h_name, h_mg, h_meta) = need, have
    if n_name.endswith(" I") and h_name == n_name + "I":
        return True
    return bool(n_mg and n_mg == h_mg and h_meta == T2_META and (n_meta or 1) == 1)


def _pair_upgrades(miss: Counter, extra: Counter, meta: dict[int, tuple], rigs: Counter | None = None) -> Counter:
    """Counts a Tech II rig fitted in place of the fit's Tech I rig as the right one (a free
    upgrade; SRP pays the Tech I price): takes each such pair out of missing and wrong.
    Rigs only: for other modules the fit's exact choice stands (a meta module may be asked
    for on purpose, and SRP checks the fit). Returns {fitted upgrade: count}."""
    ups = Counter()
    for need_t in list(miss):
        for have_t in list(extra):
            if rigs is not None and not rigs.get(have_t):
                continue
            if miss[need_t] and extra[have_t] and is_upgrade(meta.get(need_t), meta.get(have_t)):
                n = min(miss[need_t], extra[have_t])
                miss[need_t] -= n
                extra[have_t] -= n
                ups[have_t] += n
    miss += Counter()
    extra += Counter()
    return ups


def ring_check(db: Session, ring: list[dict], ship_id: int, hull_id: int, key: str = "") -> dict | None:
    """One ship's fitted slots against a doctrine, for the fit window: marks each slot of `ring`
    (assets.ship_ring) that holds a module the doctrine doesn't ask for (`wrong`), with what
    belongs there (`want`), and each Tech II rig counted in place of a Tech I one (`upgrade`).

    `key` picks the doctrine (opened from the Doctrines tab); without it, the doctrine for this
    hull that the ship is closest to. None when no doctrine is for this hull.

    What belongs in a wrong slot is a module the fit is missing from the same bank (the same
    kind of module first: a Damage Control I goes to the Damage Control II the fit asks for).
    Returns {key, name, fit, wrong, missing: [{type_id, name, n}] still missing with no slot to
    blame, checked: True}."""
    raw = [(it, parse_eft(it["eft"])) for it in listing(db) if not key or it["key"] == key]
    names: set[str] = set()
    for _it, f in raw:
        names |= {f.hull, *f.modules}
    ids = type_ids(db, names)
    cands = [(it, f) for it, f in raw if f.hull and ids.get(f.hull) == hull_id]
    if not cands:
        return None
    have = _contents(db, [ship_id])[ship_id]
    best = None
    for it, f in cands:
        need = Counter()
        for n, q in f.modules.items():
            if n in ids:
                need[ids[n]] += q
        miss, extra = _diff(need, have["modules"])
        meta = _meta(db, set(need) | set(have["modules"]))
        ups = _pair_upgrades(miss, extra, meta, have["rigs"])
        score = sum(miss.values()) * 3 + sum(extra.values())
        if best is None or score < best[0]:
            best = (score, it, f, miss, extra, ups, meta)
    _score, it, f, miss, extra, ups, meta = best
    name_of = {t: n for n, t in ids.items()}
    bank_of = {ids[n]: b for n, b in f.banks.items() if n in ids}
    seen = db.execute(select(Asset.type_id, Asset.location_flag).where(           # where it is fitted on any ship you own
        Asset.type_id.in_(set(miss) or {0}), Asset.location_flag.is_not(None))).all()
    for t, flag in seen:
        for prefix, label in (("LoSlot", "Low"), ("MedSlot", "Mid"), ("HiSlot", "High"), ("RigSlot", "Rig"), ("SubSystemSlot", "Subsystem")):
            if flag.startswith(prefix) and flag[len(prefix):].isdigit():
                bank_of[t] = label
    group = lambda t: (meta.get(t) or (None, None, None))[1]            # noqa: E731

    def belongs(bank: str, fitted: int) -> int | None:
        left = [t for t, q in miss.items() if q > 0]
        same_kind = [t for t in left if group(t) and group(t) == group(fitted) and bank_of.get(t, bank) in (bank, "")]
        in_bank = [t for t in left if bank_of.get(t) == bank]
        pick = (same_kind or in_bank or [None])[0]
        if pick is not None:
            miss[pick] -= 1
        return pick

    wrong = 0
    for s in sorted(ring, key=lambda s: -s["idx"]):             # the later slot of a pair is the odd one out
        t = s["type_id"]
        if extra.get(t, 0) > 0:
            extra[t] -= 1
            w = belongs(s["bank"], t)
            s["wrong"], s["want"] = True, ({"type_id": w, "name": name_of.get(w, f"Type {w}")} if w is not None else None)
            wrong += 1
        elif ups.get(t, 0) > 0:
            ups[t] -= 1
            s["upgrade"] = True
    left = [{"type_id": t, "name": name_of.get(t, f"Type {t}"), "n": q} for t, q in miss.items() if q > 0]
    return {"key": it["key"], "name": it["name"], "fit": f.name, "wrong": wrong, "checked": True,
            "missing": sorted(left, key=lambda r: r["name"])}


def status(db: Session, ships: list[dict], prices: dict[int, float] | None = None) -> dict:
    """Everything the Doctrines tab shows. `ships` is the Ships page's list (assembled hulls
    with owner and place); packaged hulls are looked up here."""
    prices = prices or {}
    items = listing(db)
    all_names: set[str] = set()
    raw = [(it, parse_eft(it["eft"])) for it in items]
    for _it, f in raw:
        all_names |= {f.hull, *f.modules, *f.drones, *f.cargo}
    ids = type_ids(db, all_names)
    cats_by_id = categories(db, set(ids.values()))
    cat_by_name = {n.lower(): cats_by_id.get(t) for n, t in ids.items() if cats_by_id.get(t)}
    fits = [(it, parse_eft(it["eft"], cat_by_name)) for it, _f in raw]
    hull_ids = {ids[f.hull] for _it, f in fits if f.hull in ids}
    assembled = [s for s in ships if s["type_id"] in hull_ids]
    inside = _contents(db, [s["item_id"] for s in assembled])
    packaged: dict[int, list[Asset]] = {}
    for a in db.scalars(select(Asset).where(Asset.type_id.in_(hull_ids), Asset.is_singleton.is_(False))):
        packaged.setdefault(a.type_id, []).append(a)
    name_of = {v: k for k, v in ids.items()}
    aboard = {t for box in inside.values() for c in box.values() for t in c}
    meta = _meta(db, set(ids.values()) | aboard)
    from app.services.assets import type_names
    for t, nm in type_names(db, aboard - set(name_of)).items():        # what's fitted but not in any fit
        name_of.setdefault(t, nm)
    for t, (nm, _mg, _meta_g) in meta.items():
        name_of.setdefault(t, nm)
    px = lambda tid: prices.get(tid, 0.0)                     # noqa: E731
    unknown: set[str] = set()

    def by_id(c: Counter) -> Counter:
        out = Counter()
        for n, q in c.items():
            if n in ids:
                out[ids[n]] += q
            else:
                unknown.add(n)
        return out

    def named(c: Counter) -> list[dict]:
        return sorted(({"name": name_of.get(t, f"Type {t}"), "type_id": t, "n": q, "isk": px(t) * q} for t, q in c.items()),
                      key=lambda r: -r["isk"])

    rows, tot = [], {"ready": 0, "partial": 0, "missing": 0, "hulls_missing": 0, "fit_isk": 0.0, "cargo_isk": 0.0, "need": 0}
    for it, f in fits:
        need_mods, need_drones, need_cargo = by_id(f.modules), by_id(f.drones), by_id(f.cargo)
        hull_id = ids.get(f.hull)
        if hull_id is None:
            unknown.add(f.hull)
        full_fit_isk = px(hull_id or 0) + sum(px(t) * q for t, q in (need_mods + need_drones).items())
        cands = []
        for s in assembled:
            if s["type_id"] != hull_id:
                continue
            have = inside[s["item_id"]]
            miss_m, extra_m = _diff(need_mods, have["modules"])
            ups = _pair_upgrades(miss_m, extra_m, meta, have["rigs"])
            miss_d, _extra_d = _diff(need_drones, have["drones"])
            miss_c, _ = _diff(need_cargo, have["cargo"] + (have["modules"] - need_mods))
            cands.append({"ship": s, "packaged": False, "miss_mods": miss_m, "wrong": extra_m, "miss_drones": miss_d, "ups": ups,
                          "miss_cargo": miss_c, "score": sum(miss_m.values()) * 3 + sum(extra_m.values()) + sum(miss_d.values())})
        for a in packaged.get(hull_id, []) if hull_id else []:
            for _ in range(min(a.quantity, it.get("need", 1))):
                cands.append({"ship": {"item_id": a.item_id, "type": f.hull, "name": "", "owner_id": a.owner_id,
                                       "owner_type": a.owner_type, "site_id": a.site_id, "division": a.division}, "packaged": True,
                              "miss_mods": Counter(need_mods), "wrong": Counter(), "miss_drones": Counter(need_drones), "ups": Counter(),
                              "miss_cargo": Counter(need_cargo), "score": 10_000})
        cands.sort(key=lambda c: c["score"])
        need = max(1, int(it.get("need", 1)))
        tot["need"] += need
        picked, spare = cands[:need], cands[need:]
        slots = []
        for c in picked:
            mods_isk = sum(px(t) * q for t, q in (c["miss_mods"] + c["miss_drones"]).items())
            cargo_isk = sum(px(t) * q for t, q in c["miss_cargo"].items())
            state = "ready" if not (c["miss_mods"] or c["miss_drones"] or c["wrong"]) else "partial"
            slots.append({"state": state, "ship": c["ship"], "packaged": c["packaged"],
                          "missing": named(c["miss_mods"]), "wrong": named(c["wrong"]), "drones": named(c["miss_drones"]),
                          "upgrades": named(c["ups"]),
                          "cargo": named(c["miss_cargo"]), "fit_isk": mods_isk, "cargo_isk": cargo_isk})
            tot["fit_isk"] += mods_isk
            tot["cargo_isk"] += cargo_isk
        for _ in range(need - len(picked)):                   # no hull at all for this one
            cargo_isk = sum(px(t) * q for t, q in need_cargo.items())
            slots.append({"state": "missing", "ship": None, "packaged": False, "missing": [], "wrong": [], "drones": [], "upgrades": [],
                          "cargo": [], "fit_isk": full_fit_isk, "cargo_isk": cargo_isk,
                          "hull_isk": px(hull_id or 0)})
            tot["fit_isk"] += full_fit_isk
            tot["cargo_isk"] += cargo_isk
            tot["hulls_missing"] += 1
        worst = "missing" if any(s["state"] == "missing" for s in slots) else \
            "partial" if any(s["state"] == "partial" for s in slots) else "ready"
        tot[worst] += 1
        rows.append({"key": it["key"], "name": it["name"], "fit_name": f.name, "hull": f.hull, "hull_id": hull_id,
                     "need": need, "slots": slots, "state": worst, "spare": len(spare), "eft": it["eft"],
                     "full_isk": full_fit_isk, "modules": sum(f.modules.values()),
                     "cargo_lines": len(f.cargo), "error": f.error})
    return {"rows": rows, "totals": tot, "unknown": sorted(unknown),
            "type_ids": set(ids.values())}
