"""Cherry Repository: one other corp's blueprint copies and hangar stock.

A single character (linked from the Cherry page, role left as it was) reads that corp's
blueprints and assets straight from ESI. Everything lands in its own tables and settings, so
none of it reaches the Assets, Materials, Blueprints or stockpile pages, and none of the
app's own corp syncs use the character's token.

ESI decides what the character may see from its in-game roles; if it refuses, the page
says so instead of failing quietly.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.esi import client as esi
from app.esi import resolver
from app.models import (CherryAsset, CherryBlueprint, Character, EsiToken, SdeGroup, SdeProduct,
                        SdeType, SyncState, Setting)

log = logging.getLogger(__name__)

CHAR_KEY = "cherry:character_id"
STATUS_KEY = "cherry:status"
DIVISIONS_KEY = "cherry:divisions"      # "1,2" -> watched; empty = every division
CATS_KEY = "cherry:cats"                # {category: [keywords]}
ITEM_CAT_KEY = "cherry:itemcat"         # {type_id: category}
ITEM_MIN_KEY = "cherry:min"             # {type_id: minimum}
CAT_MIN_KEY = "cherry:catmin"           # {category: default minimum}
KNOWN_KEY = "cherry:known"              # part types ever seen (so "out of X" still shows)
DEFAULT_CATS = {"FTLs": [], "Core Temps": [], "Genetics": []}
UNSORTED = "Not sorted yet"

# Hull classes on the Hulls tab, from the SDE group of what the blueprint makes.
HULL_CLASSES = [
    ("Dreadnoughts", {"Dreadnought", "Lancer Dreadnought"}),
    ("Industrial", {"Freighter", "Industrial Command Ship", "Capital Industrial Ship"}),
    ("Jump Freighters", {"Jump Freighter"}),
    ("Carriers", {"Carrier"}),
    ("Other capitals", {"Supercarrier", "Titan", "Force Auxiliary"}),
]
INDUSTRIAL_NAMES = {"Avalanche"}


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


def character_id(db: Session) -> int | None:
    row = db.get(Setting, CHAR_KEY)
    return int(row.value) if row and row.value else None


def status(db: Session) -> dict:
    return _get(db, STATUS_KEY, {}) or {}


def watched_divisions(db: Session) -> set[int] | None:
    row = db.get(Setting, DIVISIONS_KEY)
    if row is None or not row.value:
        return None
    return {int(x) for x in row.value.split(",") if x.strip().isdigit()}


def set_divisions(db: Session, divs: list[int]) -> None:
    value = ",".join(str(d) for d in sorted(set(divs)) if 1 <= d <= 7)
    if value == ",".join(str(n) for n in range(1, 8)):
        value = ""   # all ticked = no filter
    db.merge(Setting(key=DIVISIONS_KEY, value=value))


def division_names(db: Session) -> dict[int, str]:
    out = {}
    for n in range(1, 8):
        row = db.get(Setting, f"cherry:divname:{n}")
        out[n] = row.value if row and row.value else f"Division {n}"
    return out


def _in_view(division: int | None, watched: set[int] | None) -> bool:
    return watched is None or (division is not None and division in watched)


# ------------------------------------------------------------------ sync

def _walk(item: dict, by_id: dict[int, dict]) -> tuple[int | None, list[int]]:
    """(division, container ids innermost first) for an item or a blueprint row."""
    parents: list[int] = []
    cur, seen = item, set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        flag = cur.get("location_flag") or ""
        if flag.startswith("CorpSAG") and flag[7:].isdigit():
            return int(flag[7:]), parents
        parent = by_id.get(cur.get("location_id"))
        if parent is not None:
            parents.append(parent["item_id"])
        cur = parent
    return None, parents


def _fail(db: Session, msg: str) -> None:
    _put(db, STATUS_KEY, {"ok": False, "msg": msg, "at": utcnow().isoformat()})
    db.commit()


async def sync_cherry() -> None:
    with session_scope() as db:
        cid = character_id(db)
        if cid is None:
            return
        ch, tok = db.get(Character, cid), db.get(EsiToken, cid)
        if ch is None or tok is None or not tok.is_valid:
            return _fail(db, "The linked character needs to be linked again.")
        from app.esi.sso import CHERRY_SCOPES
        missing = [s for s in CHERRY_SCOPES if s not in tok.scope_set]
        if missing:
            return _fail(db, "Link the character again from this page to grant the corp scopes.")
        corp = ch.corporation_id
        try:
            token = await esi.access_token(db, cid)
            bps = await esi.get_cached_paged(db, f"cherry:bps:{corp}",
                                             f"/corporations/{corp}/blueprints", token=token)
            assets = await esi.get_cached_paged(db, f"cherry:assets:{corp}",
                                                f"/corporations/{corp}/assets", token=token)
            if assets.not_modified and not bps.not_modified:
                # Places are worked out from the assets, so read them in full again.
                state = db.get(SyncState, f"cherry:assets:{corp}")
                if state is not None:
                    state.etag, state.expires_at = None, None
                    db.flush()
                assets = await esi.get_cached_paged(db, f"cherry:assets:{corp}",
                                                    f"/corporations/{corp}/assets", token=token)
        except esi.NoValidToken:
            return _fail(db, "The linked character needs to be linked again.")
        except esi.EsiError as e:
            if e.status in (401, 403):
                return _fail(db, f"ESI refused {ch.name}: his in-game corp roles don't allow "
                                 "reading blueprints or hangars.")
            log.warning("Cherry sync failed: %s", e)
            return _fail(db, f"ESI error: {e}")
        db.commit()

        names: dict[int, str] = {}
        if not assets.not_modified or not bps.not_modified:
            by_id = {a["item_id"]: a for a in assets.data} if not assets.not_modified else {}
            container_ids = {a["location_id"] for a in by_id.values() if a["location_id"] in by_id}
            if container_ids:
                try:
                    for n in await esi.post(f"/corporations/{corp}/assets/names",
                                            sorted(container_ids)[:1000], token=token):
                        if n.get("name") and n["name"] != "None":
                            names[n["item_id"]] = n["name"]
                except esi.EsiError as e:
                    log.info("Cherry container names unavailable: %s", e)
            await _divisions(db, corp, token)
            _store(db, bps, assets, by_id, names)

        ids = set(db.scalars(select(CherryBlueprint.type_id).distinct())) | set(
            db.scalars(select(CherryAsset.type_id).distinct())) | set(_get(db, KNOWN_KEY, []))
        await resolver.resolve_names(db, ids)
        from app.services.type_info import resolve_types
        await resolve_types(db, ids, budget=200)
        _put(db, STATUS_KEY, {"ok": True, "at": utcnow().isoformat(), "char": ch.name,
                              "blueprints": db.scalar(select(func.count()).select_from(CherryBlueprint)) or 0,
                              "assets": db.scalar(select(func.count()).select_from(CherryAsset)) or 0})
        db.commit()


async def _divisions(db: Session, corp: int, token: str) -> None:
    try:
        res = await esi.get_cached_paged(db, f"cherry:divisions:{corp}",
                                         f"/corporations/{corp}/divisions", token=token,
                                         paged=False)
    except (esi.EsiError, esi.NoValidToken):
        return   # names need a role the character may lack; "Division n" is fine
    if res.not_modified or not isinstance(res.data, dict):
        return
    for d in res.data.get("hangar", []):
        if d.get("division"):
            db.merge(Setting(key=f"cherry:divname:{d['division']}",
                             value=d.get("name") or f"Division {d['division']}"))
    db.commit()


def _place(parents: list[int], names: dict[int, str], by_id: dict[int, dict]) -> str:
    bits = [names.get(p) or "container" for p in reversed(parents)
            if by_id.get(p, {}).get("location_type") != "station"]
    return " › ".join(bits)[:200]


def _store(db: Session, bps, assets, by_id: dict[int, dict], names: dict[int, str]) -> None:
    now = utcnow()
    if not assets.not_modified:
        bp_ids = {b["item_id"] for b in bps.data}
        parents_of = {a["location_id"] for a in by_id.values()}
        db.execute(delete(CherryAsset).where(CherryAsset.source == "esi"))   # pasted containers stay
        known = set(_get(db, KNOWN_KEY, []))
        for a in assets.data:
            if a["item_id"] in bp_ids or a["item_id"] in parents_of:
                continue   # blueprints are listed apart; containers aren't stock
            div, parents = _walk(a, by_id)
            if div is None:
                continue
            db.add(CherryAsset(item_id=a["item_id"], type_id=a["type_id"],
                               quantity=a.get("quantity", 1), division=div,
                               place=_place(parents, names, by_id), updated_at=now))
            known.add(a["type_id"])
        _put(db, KNOWN_KEY, sorted(known))
    if not bps.not_modified:
        db.execute(delete(CherryBlueprint))
        for b in bps.data:
            div, parents = _walk(b, by_id)
            db.add(CherryBlueprint(
                item_id=b["item_id"], type_id=b["type_id"], quantity=b.get("quantity", -1),
                material_efficiency=b.get("material_efficiency", 0),
                time_efficiency=b.get("time_efficiency", 0), runs=b.get("runs", -1),
                division=div, place=_place(parents, names, by_id), updated_at=now))
    db.commit()


# ------------------------------------------------------------------ names

def type_names(db: Session, type_ids: set[int]) -> dict[int, str]:
    from app.services.assets import type_names as _tn
    return _tn(db, type_ids)


# ------------------------------------------------------------------ blueprints

@dataclass
class Line:
    type_id: int
    name: str
    is_copy: bool
    me: int
    te: int
    runs: int
    count: int
    where: dict[str, int]


def blueprint_lines(db: Session, q: str = "", kind: str = "all") -> tuple[list[Line], int]:
    watched = watched_divisions(db)
    rows = [b for b in db.scalars(select(CherryBlueprint)) if _in_view(b.division, watched)]
    names = type_names(db, {b.type_id for b in rows})
    divs = division_names(db)
    merged: dict[tuple, Line] = {}
    for b in rows:
        copy = b.quantity == -2
        if kind == "bpc" and not copy or kind == "bpo" and copy:
            continue
        name = names.get(b.type_id, f"Type {b.type_id}")
        if q and q.lower() not in name.lower():
            continue
        n = b.quantity if b.quantity > 0 else 1
        key = (b.type_id, copy, b.material_efficiency, b.time_efficiency,
               b.runs if copy else -1)
        line = merged.get(key) or merged.setdefault(
            key, Line(b.type_id, name, copy, b.material_efficiency, b.time_efficiency,
                      b.runs if copy else -1, 0, defaultdict(int)))
        line.count += n
        where = divs.get(b.division, "?") if b.division else "?"
        line.where[f"{where} › {b.place}" if b.place else where] += n
    lines = sorted(merged.values(), key=lambda x: (-x.count, x.name, x.is_copy))
    return lines, sum(x.count for x in lines)


# ------------------------------------------------------------------ hulls

def hull_class(group: str | None, product_name: str) -> str | None:
    for label, groups in HULL_CLASSES:
        if group in groups:
            return label
    if product_name in INDUSTRIAL_NAMES:
        return "Industrial"
    return None


def hull_groups(db: Session) -> list[dict]:
    """[{label, total, hulls: [{type_id, name, count, runs}]}] for copies of capital hulls."""
    watched = watched_divisions(db)
    rows = [b for b in db.scalars(select(CherryBlueprint).where(CherryBlueprint.quantity == -2))
            if _in_view(b.division, watched)]
    if not rows:
        return []
    bp_ids = {b.type_id for b in rows}
    product = dict(db.execute(select(SdeProduct.blueprint_type_id, SdeProduct.type_id)
                              .where(SdeProduct.activity == "manufacturing",
                                     SdeProduct.blueprint_type_id.in_(bp_ids))).all())
    ptypes = {t.type_id: t for t in db.scalars(select(SdeType).where(
        SdeType.type_id.in_(set(product.values()))))}
    groups = {g.group_id: g.name for g in db.scalars(select(SdeGroup))}
    per: dict[str, dict[int, dict]] = defaultdict(dict)
    for b in rows:
        pt = ptypes.get(product.get(b.type_id))
        pname = pt.name if pt else ""
        label = hull_class(groups.get(pt.group_id) if pt else None, pname)
        if label is None:
            continue
        hull = per[label].setdefault(product[b.type_id], {
            "type_id": b.type_id, "name": pname, "count": 0, "runs": 0})
        hull["count"] += 1
        hull["runs"] += max(b.runs, 0)
    out = []
    for label, _g in HULL_CLASSES:
        if label in per:
            hulls = sorted(per[label].values(), key=lambda h: (-h["count"], h["name"]))
            out.append({"label": label, "total": sum(h["count"] for h in hulls), "hulls": hulls})
    return out


# ------------------------------------------------------------------ parts and stock rules

def cats(db: Session) -> dict[str, list[str]]:
    return _get(db, CATS_KEY, None) or dict(DEFAULT_CATS)


def category_of(name: str, type_id: int, cat_map: dict, item_cat: dict) -> str:
    chosen = item_cat.get(str(type_id))
    if chosen and (chosen in cat_map or chosen == UNSORTED):
        return chosen
    low = name.lower()
    for cat, words in cat_map.items():
        if any(w and w.lower() in low for w in words):
            return cat
    return UNSORTED


def parts(db: Session) -> list[dict]:
    """Stock by item type across the watched divisions, with its category and minimum."""
    watched = watched_divisions(db)
    have: dict[int, int] = defaultdict(int)
    for a in db.scalars(select(CherryAsset)):
        if a.source == "paste" or _in_view(a.division, watched):
            have[a.type_id] += a.quantity
    item_min = _get(db, ITEM_MIN_KEY, {})
    cat_min = _get(db, CAT_MIN_KEY, {})
    item_cat = _get(db, ITEM_CAT_KEY, {})
    cat_map = cats(db)
    ids = set(have) | {int(k) for k in item_min} | {int(k) for k in item_cat} | set(
        _get(db, KNOWN_KEY, []))
    names = type_names(db, ids)
    out = []
    for t in ids:
        name = names.get(t, f"Type {t}")
        cat = category_of(name, t, cat_map, item_cat)
        own = item_min.get(str(t))
        minimum = int(own) if own not in (None, "") else int(cat_min.get(cat) or 0)
        qty = have.get(t, 0)
        out.append({"type_id": t, "name": name, "category": cat, "have": qty,
                    "min": minimum, "own_min": own, "low": bool(minimum) and qty < minimum})
    out.sort(key=lambda p: (p["category"] == UNSORTED, p["category"], not p["low"], p["name"]))
    return out


def low_parts(db: Session) -> list[dict]:
    if not db.scalar(select(CherryAsset.item_id).limit(1)):
        return []   # nothing synced (or ESI refused): zero stock would be a false alarm
    return [p for p in parts(db) if p["low"]]


def save_rules(db: Session, form: dict) -> None:
    """Categories (name + keywords), category minimums and per-item category / minimum."""
    cat_map = cats(db)
    if "cats" in form:
        cat_map = {}
        for line in str(form["cats"]).splitlines():
            name, _, words = line.partition(":")
            name = name.strip()
            if name and name != UNSORTED:
                cat_map[name] = [w.strip() for w in words.split(",") if w.strip()]
        _put(db, CATS_KEY, cat_map or dict(DEFAULT_CATS))
    cat_min = _get(db, CAT_MIN_KEY, {})
    item_cat = _get(db, ITEM_CAT_KEY, {})
    item_min = _get(db, ITEM_MIN_KEY, {})
    for key, val in form.items():
        if key.startswith("catmin:"):
            c = key[7:]
            _set_num(cat_min, c, val)
        elif key.startswith("itemcat:"):
            t = key[8:]
            if val:
                item_cat[t] = val
            else:
                item_cat.pop(t, None)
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


# ------------------------------------------------------------------ pasted containers

def containers(db: Session) -> list[dict]:
    """Containers you pasted in: name, item types, units, when."""
    out = []
    for place, kinds, units, at in db.execute(
            select(CherryAsset.place, func.count(), func.sum(CherryAsset.quantity), func.max(CherryAsset.updated_at))
            .where(CherryAsset.source == "paste").group_by(CherryAsset.place).order_by(CherryAsset.place)):
        out.append({"label": place, "kinds": kinds, "units": int(units or 0), "at": at})
    return out


def import_container(db: Session, label: str, text: str) -> tuple[int, list[str]]:
    """Save what an in-game inventory copy holds as one named container (pasting the same
    name again replaces it). Returns (item types saved, names that aren't items)."""
    from app.services.mfg_supply import manual_stock
    label = " ".join((label or "").split())[:200] or "Container"
    stock, bad = manual_stock(db, text)
    if not stock:
        return 0, bad
    db.execute(delete(CherryAsset).where(CherryAsset.source == "paste", CherryAsset.place == label))
    low = db.scalar(select(func.min(CherryAsset.item_id))) or 0
    now = utcnow()
    for n, (tid, qty) in enumerate(sorted(stock.items()), start=1):
        db.add(CherryAsset(item_id=min(low, 0) - n, type_id=tid, quantity=qty, division=None,
                           place=label, source="paste", updated_at=now))
    known = set(_get(db, KNOWN_KEY, []))
    _put(db, KNOWN_KEY, sorted(known | set(stock)))
    db.flush()
    return len(stock), bad


def remove_container(db: Session, label: str) -> int:
    return db.execute(delete(CherryAsset).where(CherryAsset.source == "paste",
                                                CherryAsset.place == label)).rowcount or 0
