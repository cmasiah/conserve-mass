"""Cherry Repository: stock kept in containers you paste in from the game.

There's no ESI link: the game can't show what's inside a corp's containers to a script, so you
open a container, copy its contents and paste them under that container's name. Everything is
kept in its own tables, apart from the Assets, Materials and Blueprints pages.

The page answers three questions at a glance: how many copies of each capital hull we hold,
how many of each part, and where a given item sits.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import CherryBox, CherryItem, SdeGroup, SdeProduct, SdeType, Setting

CATS_KEY = "cherry:cats"                # {category: [keywords]}
ITEM_CAT_KEY = "cherry:itemcat"         # {type_id: category}
ITEM_MIN_KEY = "cherry:min"             # {type_id: minimum}
CAT_MIN_KEY = "cherry:catmin"           # {category: default minimum}
HULL_MIN_KEY = "cherry:hullmin"         # default minimum copies per hull
KNOWN_KEY = "cherry:known"              # types ever seen (so "out of X" still shows)
NEURO = "Neuro & Genetics"
DEFAULT_CATS = {"FTLs": ["FTL"], "Core Temps": ["Core Temperature"], "Triggers": ["Trigger"],
                NEURO: ["Genetic", "Neurolink Protection", "Neurolink Enhancer", "Programmable Purification"]}
DEFAULT_HULL_MIN = 2                    # the alert fires when only one is left
OTHER = "Other parts"
UNSORTED = OTHER
COMPONENTS = "Capital components"
STRUCTURES = "Structures"

# Hull classes, from the SDE group of what the blueprint makes. A few hulls are placed by name
# because their group is shared with ships that aren't capital hulls (or isn't what you'd expect).
HULL_CLASSES = [
    ("Carriers", {"Carrier"}),
    ("Dreadnoughts", {"Dreadnought", "Lancer Dreadnought"}),
    ("Force Auxiliaries", {"Force Auxiliary"}),
    ("Freighters", {"Freighter"}),
    ("Industrial", {"Industrial Command Ship", "Capital Industrial Ship"}),
    ("Jump Freighters", {"Jump Freighter"}),
    ("Supers & Titans", {"Supercarrier", "Titan"}),
]
NAME_CLASS = {"Avalanche": "Freighters", "Rorqual": "Industrial", "Orca": "Industrial",
              "Bowhead": "Industrial", "Squall": "Industrial"}
NOT_LISTED_UNOWNED = {"Industrial Command Ship"}    # groups that also hold small ships (Porpoise)
COMPONENT_GROUP = "Capital Construction"
STRUCTURE_CATEGORIES = {65, 66}


# ------------------------------------------------------------------ settings helpers

def _get(db: Session, key: str, default=None):
    row = db.get(Setting, key)
    if row is None or not row.value:
        return default
    try:
        return json.loads(row.value)
    except ValueError:
        return default


def _put(db: Session, key: str, value) -> None:
    db.merge(Setting(key=key, value=json.dumps(value)))


def cats(db: Session) -> dict[str, list[str]]:
    saved = _get(db, CATS_KEY, None)
    if not saved:
        return dict(DEFAULT_CATS)
    if "Genetics" in saved and NEURO not in saved:       # renamed: keep its place and words
        saved = {(NEURO if k == "Genetics" else k): (v if k != "Genetics" else sorted(set(v) | set(DEFAULT_CATS[NEURO])))
                 for k, v in saved.items()}
    return saved


def hull_min(db: Session) -> int:
    v = _get(db, HULL_MIN_KEY, None)
    return DEFAULT_HULL_MIN if v is None else int(v)


# ------------------------------------------------------------------ names

def type_names(db: Session, type_ids: set[int]) -> dict[int, str]:
    from app.services.assets import type_names as _tn
    names = _tn(db, type_ids)
    missing = {t for t in type_ids if t not in names}
    if missing:
        for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(missing))):
            names[t.type_id] = t.name
    return names


# ------------------------------------------------------------------ pasting

_COPY = re.compile(r"\(\s*copy\s*\)|\bBPC\b", re.I)
_ORIG = re.compile(r"\(\s*original\s*\)|\bBPO\b", re.I)


def parse_paste(db: Session, text: str) -> tuple[dict[tuple[int, str], int], list[str]]:
    """An in-game inventory copy (or `name qty` lines) -> {(type, kind): units}, unread lines.
    Blueprints count as copies unless the line says (Original)."""
    from app.services.jump import parse_items
    out: dict[tuple[int, str], int] = defaultdict(int)
    bad: list[str] = []
    rows: list[tuple[str, int, bool]] = []
    for raw in (text or "").splitlines():
        if not raw.strip():
            continue
        orig = bool(_ORIG.search(raw))
        items, b = parse_items(_ORIG.sub("", _COPY.sub("", raw)))
        bad += b
        rows += [(it.name, int(it.qty), orig) for it in items]
    ids = {t.name.lower(): t.type_id for t in db.scalars(
        select(SdeType).where(func.lower(SdeType.name).in_({n.lower() for n, _q, _o in rows})))} if rows else {}
    for name, qty, orig in rows:
        tid = ids.get(name.lower())
        if tid is None:
            bad.append(name)
        elif qty > 0:
            kind = ("bpo" if orig else "bpc") if name.lower().endswith("blueprint") else "item"
            out[(tid, kind)] += qty
    return dict(out), bad


def _clean(name: str) -> str:
    return " ".join((name or "").split())[:200]


def add_boxes(db: Session, text: str) -> tuple[int, int]:
    """One container name per line -> (created, already there)."""
    have = {n.lower() for n in db.scalars(select(CherryBox.name))}
    made = dup = 0
    for line in (text or "").splitlines():
        # an in-game list copy is tab separated: the name comes first
        name = _clean(line.split("\t")[0])
        if not name:
            continue
        if name.lower() in have:
            dup += 1
            continue
        db.add(CherryBox(name=name))
        have.add(name.lower())
        made += 1
    db.flush()
    return made, dup


def fill_box(db: Session, box: CherryBox, text: str) -> tuple[int, int, list[str]]:
    """Replace what a container holds with a paste. Returns (item types, units, unread).
    Nothing changes when the paste has no known items, so a bad paste can't empty a box."""
    stock, bad = parse_paste(db, text)
    if not stock:
        return 0, 0, bad
    box.items.clear()
    db.flush()
    for (tid, kind), qty in sorted(stock.items()):
        box.items.append(CherryItem(type_id=tid, quantity=qty, kind=kind))
    box.pasted_at = utcnow()
    known = set(_get(db, KNOWN_KEY, []))
    _put(db, KNOWN_KEY, sorted(known | {t for t, _k in stock}))
    db.flush()
    return len(stock), sum(stock.values()), bad


def box_named(db: Session, name: str, create: bool = True) -> CherryBox | None:
    name = _clean(name)
    box = db.scalar(select(CherryBox).where(func.lower(CherryBox.name) == name.lower()))
    if box is None and create and name:
        box = CherryBox(name=name)
        db.add(box)
        db.flush()
    return box


def remove_box(db: Session, box_id: int) -> None:
    box = db.get(CherryBox, box_id)
    if box:
        db.delete(box)


def export_text(db: Session) -> str:
    """Every container's stock as `name<TAB>qty` blocks, a backup you can paste back."""
    names = type_names(db, set(db.scalars(select(CherryItem.type_id))))
    out = []
    for box in db.scalars(select(CherryBox).order_by(CherryBox.name)):
        out.append(f"## {box.name}")
        out += [f"{names.get(i.type_id, i.type_id)}{' (Original)' if i.kind == 'bpo' else ''}\t{i.quantity}"
                for i in sorted(box.items, key=lambda i: names.get(i.type_id, ""))]
        out.append("")
    return "\n".join(out)


# ------------------------------------------------------------------ reading stock

def boxes(db: Session) -> list[dict]:
    names = {}
    out = []
    for b in db.scalars(select(CherryBox).order_by(CherryBox.name)):
        out.append({"id": b.id, "name": b.name, "kinds": len(b.items), "units": sum(i.quantity for i in b.items),
                    "copies": sum(i.quantity for i in b.items if i.kind != "item" and i.kind != "bpo"),
                    "at": b.pasted_at})
    del names
    return out


def _rows(db: Session):
    return db.execute(select(CherryItem.type_id, CherryItem.quantity, CherryItem.kind, CherryBox.name)
                      .join(CherryBox, CherryBox.id == CherryItem.box_id)).all()


def find(db: Session, q: str) -> list[dict]:
    """Where is it: every container holding an item whose name has all the words typed."""
    words = [w for w in q.lower().split() if w]
    if not words:
        return []
    rows = _rows(db)
    names = type_names(db, {r.type_id for r in rows})
    out = []
    for r in rows:
        name = names.get(r.type_id, f"Type {r.type_id}")
        if all(w in name.lower() for w in words):
            out.append({"type_id": r.type_id, "name": name, "kind": r.kind, "qty": r.quantity, "box": r.name})
    for (tid, kind), n in _deductions(db).items():
        name = names.get(tid)
        if name and all(w in name.lower() for w in words) and n:
            out.append({"type_id": tid, "name": name, "kind": kind, "qty": -n, "box": "On contracts (posted or accepted)"})
    out.sort(key=lambda x: (x["name"], -x["qty"]))
    return out


def hull_groups(db: Session) -> list[dict]:
    """[{label, total, hulls: [{type_id, bp_id, name, count, originals, boxes, min, state}]}]
    for every capital hull we hold, or have ever held (so "out" still shows)."""
    rows = _rows(db)
    ded = _deductions(db)
    known = {int(x) for x in _get(db, KNOWN_KEY, [])}
    groups = {g.group_id: g.name for g in db.scalars(select(SdeGroup))}
    # every capital hull that can be built, so ones we've never held show as 0 too
    want_groups = {g for _l, gs in HULL_CLASSES for g in gs} - NOT_LISTED_UNOWNED
    gids = {gid for gid, n in groups.items() if n in want_groups}
    hull_types = [t for t in db.scalars(select(SdeType).where(SdeType.published.is_(True))) if t.group_id in gids
                  or t.name in NAME_CLASS]
    unowned = dict(db.execute(select(SdeProduct.type_id, SdeProduct.blueprint_type_id)
                              .where(SdeProduct.activity == "manufacturing",
                                     SdeProduct.type_id.in_({t.type_id for t in hull_types}))).all()) if hull_types else {}
    bp_ids = {r.type_id for r in rows if r.kind in ("bpc", "bpo")} | known | set(unowned.values())
    if not bp_ids:
        return []
    product = dict(db.execute(select(SdeProduct.blueprint_type_id, SdeProduct.type_id)
                              .where(SdeProduct.activity == "manufacturing",
                                     SdeProduct.blueprint_type_id.in_(bp_ids))).all())
    ptypes = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(set(product.values()))))}
    per: dict[str, dict[int, dict]] = defaultdict(dict)
    default_min, item_min = hull_min(db), _get(db, ITEM_MIN_KEY, {})
    for bp in bp_ids:
        pt = ptypes.get(product.get(bp))
        if pt is None:
            continue
        label = _hull_class(groups.get(pt.group_id), pt.name)
        if label is None:
            continue
        own = item_min.get(str(pt.type_id))
        per[label][bp] = {"type_id": pt.type_id, "bp_id": bp, "name": pt.name, "count": 0, "originals": 0,
                          "boxes": defaultdict(int), "own_min": own,
                          "min": int(own) if own not in (None, "") else default_min}
    for r in rows:
        for label in per:
            h = per[label].get(r.type_id)
            if h and r.kind in ("bpc", "bpo", "item"):
                if r.kind == "bpo":
                    h["originals"] += r.quantity
                else:
                    h["count"] += r.quantity
                    h["boxes"][r.name] += r.quantity
    for g in per.values():
        for h in g.values():
            h["contracted"] = ded.get((h["bp_id"], "bpc"), 0)
            h["count"] = max(0, h["count"] - h["contracted"])
            h["originals"] = max(0, h["originals"] - ded.get((h["bp_id"], "bpo"), 0))
    out = []
    for label, _g in HULL_CLASSES:
        if label in per:
            hulls = sorted(per[label].values(), key=lambda h: (h["count"] == 0, -h["count"], h["name"]))
            for h in hulls:
                h["boxes"] = sorted(h["boxes"].items(), key=lambda kv: -kv[1])
                seen = h["bp_id"] in known or h["count"] or h["originals"] or h["contracted"]
                h["state"] = ("never" if not seen else "out") if h["count"] == 0 else (
                    "low" if h["min"] and h["count"] < h["min"] else "ok")
            out.append({"label": label, "total": sum(h["count"] for h in hulls), "hulls": hulls,
                        "low": sum(1 for h in hulls if h["state"] in ("low", "out"))})
    return out


def _deductions(db: Session) -> dict[tuple[int, str], int]:
    from app.services.cherry_contracts import deductions
    return deductions(db)


def _hull_class(group: str | None, product_name: str) -> str | None:
    if product_name in NAME_CLASS:
        return NAME_CLASS[product_name]
    for label, groups in HULL_CLASSES:
        if group in groups:
            return label
    return None


# ------------------------------------------------------------------ parts and stock rules

def category_of(name: str, type_id: int, group: str, cat_id: int | None, cat_map: dict, item_cat: dict) -> str:
    """Your own choice first; then what the thing really is (capital components, structures);
    then the keywords. Group and category are those of what a blueprint makes."""
    chosen = item_cat.get(str(type_id))
    if chosen and (chosen in cat_map or chosen in (OTHER, COMPONENTS, STRUCTURES)):
        return chosen
    if COMPONENT_GROUP in group:
        return COMPONENTS
    if cat_id in STRUCTURE_CATEGORIES or group.startswith("Structure") or "Standup" in name:
        return STRUCTURES
    low = name.lower()
    for cat, words in cat_map.items():
        if any(w and w.lower() in low for w in words):
            return cat
    return OTHER


def parts(db: Session) -> list[dict]:
    """Stock by item type (hull copies excluded) with category and minimum."""
    rows = _rows(db)
    have: dict[int, int] = defaultdict(int)
    where: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    hulls = {h["bp_id"] for g in hull_groups(db) for h in g["hulls"]}
    ded = _deductions(db)
    for r in rows:
        have[r.type_id] += r.quantity
        where[r.type_id][r.name] += r.quantity
    item_min, cat_min = _get(db, ITEM_MIN_KEY, {}), _get(db, CAT_MIN_KEY, {})
    item_cat, cat_map = _get(db, ITEM_CAT_KEY, {}), cats(db)
    ids = (set(have) | {int(k) for k in item_min} | set(_get(db, KNOWN_KEY, []))) - hulls
    names = type_names(db, ids)
    made = dict(db.execute(select(SdeProduct.blueprint_type_id, SdeProduct.type_id)
                           .where(SdeProduct.activity == "manufacturing", SdeProduct.blueprint_type_id.in_(ids))).all()) if ids else {}
    types = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids | set(made.values()))))}
    gnames = {g.group_id: g.name for g in db.scalars(select(SdeGroup))}
    out = []
    for t in ids:
        name = names.get(t, f"Type {t}")
        eff = types.get(made.get(t, t))           # a blueprint is sorted by what it makes
        grp = gnames.get(eff.group_id, "") if eff else ""
        cat = category_of(name, t, grp, eff.category_id if eff else None, cat_map, item_cat)
        own = item_min.get(str(t))
        minimum = int(own) if own not in (None, "") else int(cat_min.get(cat) or 0)
        gone = ded.get((t, "item"), 0)
        qty = max(0, have.get(t, 0) - gone)
        out.append({"type_id": t, "name": name, "category": cat, "have": qty, "contracted": gone,
                    "min": minimum, "own_min": own,
                    "low": bool(minimum) and qty < minimum, "bp": name.endswith("Blueprint"),
                    "boxes": sorted(where[t].items(), key=lambda kv: -kv[1])})
    order = [COMPONENTS, *cat_map, STRUCTURES, OTHER]
    out.sort(key=lambda p: (order.index(p["category"]) if p["category"] in order else 50, not p["low"], p["name"]))
    return out


def part_groups(db: Session) -> list[dict]:
    by: dict[str, list[dict]] = {}
    for p in parts(db):                      # parts() is already in display order
        by.setdefault(p["category"], []).append(p)
    return [{"label": c, "rows": items, "have": sum(p["have"] for p in items),
             "low": sum(1 for p in items if p["low"])} for c, items in by.items()]


def low_parts(db: Session) -> list[dict]:
    """Parts and hulls under their minimum (for the Home list and alerts)."""
    if not db.scalar(select(CherryItem.id).limit(1)):
        return []   # nothing pasted yet: zero stock would be a false alarm
    out = [p for p in parts(db) if p["low"]]
    for g in hull_groups(db):
        for h in g["hulls"]:
            if h["state"] in ("low", "out"):
                out.append({"type_id": h["type_id"], "name": f"{h['name']} hull copies", "category": g["label"],
                            "have": h["count"], "min": h["min"], "low": True})
    return out


def save_rules(db: Session, form: dict) -> None:
    """Categories (name + keywords), minimums and per-item category / minimum."""
    cat_map = cats(db)
    if "cats" in form:
        cat_map = {}
        for line in str(form["cats"]).splitlines():
            name, _, words = line.partition(":")
            name = name.strip()
            if name and name not in (OTHER, COMPONENTS, STRUCTURES):
                cat_map[name] = [w.strip() for w in words.split(",") if w.strip()]
        _put(db, CATS_KEY, cat_map or dict(DEFAULT_CATS))
    cat_min = _get(db, CAT_MIN_KEY, {})
    item_cat = _get(db, ITEM_CAT_KEY, {})
    item_min = _get(db, ITEM_MIN_KEY, {})
    for key, val in form.items():
        if key == "hullmin":
            v = str(val).strip()
            if v.isdigit():
                _put(db, HULL_MIN_KEY, int(v))
        elif key.startswith("catmin:"):
            _set_num(cat_min, key[7:], val)
        elif key.startswith("itemcat:"):
            if val:
                item_cat[key[8:]] = val
            else:
                item_cat.pop(key[8:], None)
        elif key.startswith("itemmin:"):
            _set_num(item_min, key[8:], val)
    _put(db, CAT_MIN_KEY, cat_min)
    _put(db, ITEM_CAT_KEY, item_cat)
    _put(db, ITEM_MIN_KEY, item_min)


def _set_num(target: dict, key: str, val) -> None:
    v = str(val).strip().lower().replace(",", "")
    mult = 1
    if v.endswith("k"):
        v, mult = v[:-1], 1000
    elif v.endswith("m"):
        v, mult = v[:-1], 1_000_000
    try:
        n = int(float(v) * mult)
    except ValueError:
        n = None
    if n is None or n < 0:
        target.pop(key, None)
    else:
        target[key] = n
