"""Industry › Assets and Industry › Materials."""
from collections import defaultdict
from typing import NamedTuple

from fastapi import APIRouter, Depends, Form, Request
import json

from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import func, select, or_
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.models import (
    Asset, AssetNode, AssetWatch, Character, Corporation, Location, MaterialTarget, PlaceTarget,
    Setting,
    TypeInfo,
)
from app.security import require_csrf, require_user
from app.services import assets as svc
from app.services.assets import material_lines
from app.services import industry, prices, sync_info
from app.models.manufacturing import SdeType
from app.services.places import is_system
from app.web.templating import flash, render

router = APIRouter(prefix="/industry", dependencies=[Depends(require_user)])
MAX_LINES = 1500


# ------------------------------------------------------------------ shared lookups

def _context(db: Session) -> dict:
    corps = {c.corporation_id: c for c in db.scalars(select(Corporation))}
    return {
        "locations": {loc.location_id: loc for loc in db.scalars(select(Location))},
        "pilots": {c.character_id: c.name for c in db.scalars(select(Character))},
        "corps": corps,
        "divs": {cid: industry.division_names(db, cid) for cid in corps},
        "containers": {n.item_id: n for n in db.scalars(select(AssetNode))},
    }


def site_label(ctx: dict, site_id: int) -> tuple[str, str]:
    """(place name, system name)"""
    loc = ctx["locations"].get(site_id)
    if loc and loc.name:
        return loc.name, loc.system_name or ""
    if is_system(site_id):
        return "In space", ""
    return f"Unknown structure {site_id}", (loc.system_name if loc else "") or ""


def owner_label(ctx: dict, owner_type: str, owner_id: int, division: str) -> str:
    if owner_type == "character":
        return f"{ctx['pilots'].get(owner_id, owner_id)} (personal)"
    corp = ctx["corps"].get(owner_id)
    tick = f"[{corp.ticker}] " if corp and corp.ticker else ""
    if not division:
        return f"{tick}Corp (outside hangars)"
    return f"{tick}{ctx['divs'].get(owner_id, {}).get(division, division)}"


def container_label(ctx: dict, item_id: int | None) -> str:
    if not item_id:
        return ""
    n = ctx["containers"].get(item_id)
    return (n.name if n and n.name else "Container") if n else "Container"


# Item kinds for the type filter: ESI category ids, with a name fallback for types whose
# category hasn't been looked up yet.
KINDS = {
    "bp": ("Blueprints", {9}, (" Blueprint",)),
    "skin": ("SKINs", {91}, ()),
    "ship": ("Ships", {6}, ()),
    "module": ("Modules", {7}, ()),
    "material": ("Materials", {4, 25, 43}, ()),
}


def kind_list(value: str) -> list[str]:
    """'bp,ship' -> ['bp', 'ship'] (known kinds only)."""
    out = []
    for k in (value or "").split(","):
        if k in KINDS and k not in out:
            out.append(k)
    return out


def _who_filter(stmt, who: str):
    """who: '' everyone, 'corp', 'personal', or 'char:<id>'."""
    if who == "corp":
        return stmt.where(Asset.owner_type == "corporation")
    if who == "personal":
        return stmt.where(Asset.owner_type == "character")
    if who.startswith("char:") and who[5:].isdigit():
        return stmt.where(Asset.owner_type == "character", Asset.owner_id == int(who[5:]))
    return stmt


def fitted_ships(db: Session) -> set[int]:
    """Item ids of assembled ships (whatever is fitted or carried sits inside them)."""
    ship_types = select(TypeInfo.type_id).where(TypeInfo.category_id == 6)
    return set(db.scalars(select(Asset.item_id).where(Asset.is_singleton.is_(True),
                                                      Asset.type_id.in_(ship_types))))


def _without_ships(stmt, ships: set[int]):
    """Leave out assembled ships, their fittings and their cargo."""
    if not ships:
        return stmt
    ids = list(ships)
    return stmt.where(Asset.item_id.not_in(ids), Asset.location_id.not_in(ids),
                      or_(Asset.container_id.is_(None), Asset.container_id.not_in(ids)))


def _in_scope(db: Session, stmt, site: int, owner: str, division: str, container: int, watched: bool, who: str):
    """The page's place and owner filters, on a statement over Asset."""
    if watched:
        stmt = stmt.where(svc.watch_filter(db))
    if site:
        stmt = stmt.where(Asset.site_id == site)
    if owner:
        otype, _, oid = owner.partition(":")
        if oid.isdigit():
            stmt = stmt.where(Asset.owner_type == otype, Asset.owner_id == int(oid))
    if division:
        stmt = stmt.where(Asset.division == division)
    if container:
        stmt = stmt.where(Asset.container_path.like(f"%,{container},%"))
    return _who_filter(stmt, who)


def _filtered(db: Session, q: str, site: int, owner: str, division: str, container: int,
              watched: bool, who: str = "", kind: str = "", ships: set[int] | None = None,
              skip: str = ""):
    # Added up in the database: one row per item kind, place and holder, with how many stacks
    # it stands for (.stacks), instead of one row per stack to add up here.
    stmt = select(Asset.type_id, func.sum(Asset.quantity).label("quantity"), Asset.site_id, Asset.is_bpc,
                  Asset.owner_type, Asset.owner_id, Asset.division, func.count().label("stacks"))
    if ships:
        stmt = _without_ships(stmt, ships)
    stmt = _in_scope(db, stmt, site, owner, division, container, watched, who)
    rows = db.execute(stmt.group_by(Asset.type_id, Asset.is_bpc, Asset.site_id, Asset.owner_type,
                                    Asset.owner_id, Asset.division)).all()
    names = svc.type_names(db, {a.type_id for a in rows})
    want, leave = kind_list(kind), [k for k in kind_list(skip) if k not in kind_list(kind)]
    if want or leave:
        cat_of = {t.type_id: t.category_id for t in db.scalars(
            select(TypeInfo).where(TypeInfo.type_id.in_({a.type_id for a in rows})))}

        def is_kind(k, tid):
            _label, cats, suffixes = KINDS[k]
            c = cat_of.get(tid)
            if c is not None:
                return c in cats
            name = names.get(tid, "")
            if k == "skin":
                return " SKIN" in name          # e.g. "Nomad Ironblood SKIN (Permanent)"
            return any(name.endswith(sfx) for sfx in suffixes)
        # Ticked kinds (green) are added together; crossed-out ones (red) are taken away.
        rows = [a for a in rows if (not want or any(is_kind(k, a.type_id) for k in want))
                and not any(is_kind(k, a.type_id) for k in leave)]
    if q:
        needle = q.lower()
        rows = [a for a in rows if needle in names.get(a.type_id, "").lower()]
    return rows, names


def _aggregate(rows, names, ctx, cats: dict | None = None) -> list[svc.Line]:
    """One line per item type; blueprint copies get their own line, like in game."""
    lines: dict[tuple[int, bool], svc.Line] = {}
    holders: dict[tuple, str] = {}
    sites: dict[int, str] = {}
    cats = cats or {}
    for type_id, quantity, site_id, is_bpc, owner_type, owner_id, division, stacks in rows:
        key = (type_id, bool(is_bpc))
        ln = lines.get(key)
        if ln is None:
            name = names.get(type_id, f"Type {type_id}")
            ln = lines[key] = svc.Line(type_id, name + (" (Copy)" if is_bpc else ""))
            ln.icon = svc.icon_variant(name, cats.get(type_id), bool(is_bpc))
        ln.quantity += quantity
        ln.stacks += stacks
        where = sites.get(site_id)
        if where is None:
            where = sites[site_id] = site_label(ctx, site_id)[0]
        ln.places[where] = ln.places.get(where, 0) + quantity
        held = (owner_type, owner_id, division)
        label = holders.get(held)
        if label is None:
            label = holders[held] = owner_label(ctx, *held)
        ln.holders[label] = ln.holders.get(label, 0) + quantity
    return sorted(lines.values(), key=lambda x: x.name.lower())


def _cards(lines: list) -> None:
    """What a row's hover cards say, as ready JSON, for the rows that are drawn: where it is
    (six biggest places) and who holds it (four biggest). The amount and the stack count are
    already in the row, so the card does not repeat them."""
    from jinja2.utils import htmlsafe_json_dumps
    from markupsafe import Markup
    for ln in lines:
        places = sorted(ln.places.items(), key=lambda kv: (-kv[1], kv[0]))
        held = sorted(ln.holders.items(), key=lambda kv: (-kv[1], kv[0]))
        ln.first, ln.n_places = (places[0][0] if places else ""), len(places)
        ln.card = Markup(htmlsafe_json_dumps(
            [["In" if i == 0 else "", p, f"{n:,}"] for i, (p, n) in enumerate(places[:6])]
            + [["Held by" if i == 0 else "", h, f"{n:,}"] for i, (h, n) in enumerate(held[:4])]))
        ln.note = f"+ {len(places) - 6} more places" if len(places) > 6 else ""
        ln.more_card = Markup(htmlsafe_json_dumps([[p, f"{n:,}", ""] for p, n in places])) if len(places) > 1 else ""


# The item list for one set of filters, kept for a minute while nothing is written: clicking
# around the page (a place, back, the same search) does not add the hangar up again.
_KEPT: dict[tuple, tuple[float, list, int]] = {}
_KEEP_S, _KEEP_N = 60.0, 24


def _lines_for(db: Session, ctx: dict, q: str, site: int, owner: str, division: str, container: int,
               watched: bool, who: str, kind: str, hidden: set[int], skip: str) -> tuple[list, int]:
    """(the page's lines, how many stacks they add up)."""
    import time
    from app.db import write_generation
    from app.services import owner as account
    from app.web import timing
    key = (account.current(), write_generation(), q, site, owner, division, container, watched, who, kind,
           skip, len(hidden), hash(frozenset(hidden)))
    hit = _KEPT.get(key)
    now = time.monotonic()
    if hit is not None and now - hit[0] < _KEEP_S and not (db.new or db.dirty or db.deleted):
        timing.note("lines", "kept")
        return hit[1], hit[2]
    with timing.span("rows"):
        rows, names = _filtered(db, q, site, owner, division, container, watched, who, kind, hidden, skip)
    with timing.span("lines"):
        lines = _aggregate(rows, names, ctx, svc.categories(db, {a.type_id for a in rows}))
        _cards(lines[:MAX_LINES])
    stacks = sum(a.stacks for a in rows)
    for k in [k for k, v in _KEPT.items() if now - v[0] >= _KEEP_S or k[1] != key[1]]:
        _KEPT.pop(k, None)
    while len(_KEPT) >= _KEEP_N:
        _KEPT.pop(min(_KEPT, key=lambda k: _KEPT[k][0]), None)
    _KEPT[key] = (now, lines, stacks)
    return lines, stacks


def forget_lines() -> None:
    _KEPT.clear()


PINS_KEY = "assets:pinned_systems"


def pinned(db: Session) -> list[str]:
    row = db.get(Setting, PINS_KEY)
    try:
        return list(json.loads(row.value)) if row else []
    except ValueError:
        return []


# ------------------------------------------------------------------ places tree

def places_tree(db: Session, ctx: dict, who: str = "", ships: set[int] | None = None) -> list[dict]:
    """system -> site -> owner/division -> containers, with item counts and watch state."""
    watches = db.scalars(select(AssetWatch)).all()
    w_sys = {w.target_id for w in watches if w.kind == "system"}
    w_site = {w.target_id for w in watches if w.kind == "site"}
    w_div = {(w.target_id, w.owner_id, w.division) for w in watches if w.kind == "division"}
    w_pers = {(w.target_id, w.owner_id) for w in watches if w.kind == "personal"}
    w_cont = {w.target_id for w in watches if w.kind == "container"}

    groups = db.execute(_without_ships(_who_filter(select(
        Asset.site_id, Asset.owner_type, Asset.owner_id, Asset.division, Asset.container_id,
        func.count(), func.sum(Asset.quantity)), who), ships or set()).group_by(
        Asset.site_id, Asset.owner_type, Asset.owner_id, Asset.division,
        Asset.container_id)).all()
    systems: dict[str, dict] = {}
    for site_id, otype, oid, div, cont, n, _qty in groups:
        name, sysname = site_label(ctx, site_id)
        loc = ctx["locations"].get(site_id)
        sys_key = sysname or "Unknown system"
        s = systems.setdefault(sys_key, {"name": sys_key, "system_id": loc.system_id if loc else None,
                                         "sites": {}, "count": 0})
        s["watched"] = bool(s.get("system_id")) and s["system_id"] in w_sys
        site = s["sites"].setdefault(site_id, {"id": site_id, "name": name, "owners": {},
                                               "count": 0, "watched": site_id in w_site})
        okey = (otype, oid, div if otype == "corporation" else "")
        owner = site["owners"].setdefault(okey, {
            "type": otype, "id": oid, "division": okey[2],
            "label": owner_label(ctx, otype, oid, okey[2]), "containers": {}, "count": 0,
            "watched": ((site_id, oid, okey[2]) in w_div) if otype == "corporation"
            else ((site_id, oid) in w_pers)})
        if cont:
            node = ctx["containers"].get(cont)
            c = owner["containers"].setdefault(cont, {"id": cont, "label": container_label(ctx, cont),
                                                      "type_id": (node.type_id if node else None) or 17366,
                                                      "count": 0, "watched": cont in w_cont})
            c["count"] += n
        owner["count"] += n
        site["count"] += n
        s["count"] += n
    # Partly watched: something inside is watched, but not the place itself (outline star).
    for s in systems.values():
        for site in s["sites"].values():
            for o in site["owners"].values():
                o["partial"] = not o["watched"] and any(c["watched"] for c in o["containers"].values())
            site["partial"] = not site["watched"] and any(
                o["watched"] or o["partial"] for o in site["owners"].values())
        s["partial"] = not s.get("watched") and any(
            site["watched"] or site["partial"] for site in s["sites"].values())
    pins = pinned(db)
    for s in systems.values():
        s["pinned"] = s["name"] in pins
    # Pinned systems first (in the order pinned), then the busiest.
    out = sorted(systems.values(), key=lambda s: (
        pins.index(s["name"]) if s["pinned"] else len(pins), -s["count"], s["name"]))
    for s in out:
        s["sites"] = sorted(s["sites"].values(), key=lambda x: (-x["count"], x["name"]))
        for site in s["sites"]:
            site["owners"] = sorted(site["owners"].values(), key=lambda o: (o["type"], o["label"]))
            for o in site["owners"]:
                o["containers"] = sorted(o["containers"].values(), key=lambda c: c["label"])
    return out


# ------------------------------------------------------------------ Assets page

def _owners(db: Session, ctx: dict) -> list[tuple[int, str]]:
    """Characters that own synced assets, for the owner filter."""
    ids = db.scalars(select(Asset.owner_id).where(Asset.owner_type == "character").distinct())
    return sorted(((i, ctx["pilots"].get(i, str(i))) for i in ids), key=lambda x: x[1].lower())


@router.get("/assets")
def assets_page(request: Request, q: str = "", site: int = 0, owner: str = "",
                division: str = "", container: int = 0, watched: int = 0, who: str = "",
                kind: str = "", skip: str = "", ships: str = "", db: Session = Depends(get_db, scope="function")):
    from app.web import timing
    with timing.span("places"):
        ctx = _context(db)
    kind = ",".join(kind_list(kind))
    skip = ",".join(k for k in kind_list(skip) if k not in kind_list(kind))
    # Assembled ships (and what's fitted / in their holds) are hidden unless asked for;
    # the choice is remembered in a cookie.
    if ships not in ("show", "hide"):
        ships = request.cookies.get(SHIPS_COOKIE, "hide")
    hidden = fitted_ships(db) if ships == "hide" else set()
    if container and container in hidden:
        hidden = set()          # you opened a ship: show what's in it
    lines, shown_stacks = _lines_for(db, ctx, q, site, owner, division, container, bool(watched), who, kind, hidden, skip)
    with timing.span("tree"):
        tree = places_tree(db, ctx, who, hidden)
    total_stacks = db.scalar(select(func.count()).select_from(Asset)) or 0
    scope = []
    if who:
        scope.append({"corp": "Corp hangars", "personal": "Personal"}.get(
            who, ctx["pilots"].get(int(who[5:]), who) if who[5:].isdigit() else who))
    if kind:
        scope.append(" + ".join(KINDS[k][0] for k in kind_list(kind)))
    if skip:
        scope.append("without " + ", ".join(KINDS[k][0] for k in kind_list(skip)))
    if watched:
        scope.append("watched places")
    if site:
        scope.append(site_label(ctx, site)[0])
    if owner:
        otype, _, oid = owner.partition(":")
        scope.append(owner_label(ctx, otype, int(oid), division) if oid.isdigit() else owner)
    if container:
        scope.append(container_label(ctx, container))
    ship_hits = 0
    if q:
        needle = q.lower()
        ship_hits = sum(1 for r in ship_list(db, ctx, who)
                        if needle in r["type"].lower() or needle in r["name"].lower())
    fit = None
    if container:
        node = ctx["containers"].get(container)
        cat = db.scalar(select(TypeInfo.category_id).where(TypeInfo.type_id == node.type_id)) if node else None
        if cat == 6:
            fit = ship_contents(db, {container}).get(container)
            if fit is not None:
                fit["name"] = node.name or ""
                fit["type"] = svc.type_names(db, {node.type_id}).get(node.type_id, "")
                fit["type_id"] = node.type_id
                fit["item_id"] = container
    resp = render(request, "industry_assets.html", lines=lines[:MAX_LINES], ships=ships,
                  ship_hits=ship_hits, fit=fit, cyno_label=CYNO_LABEL,
                  hidden_ships=len(hidden),
                  more=max(0, len(lines) - MAX_LINES), shown_stacks=shown_stacks,
                  total_stacks=total_stacks, tree=tree, q=q, site=site,
                  owner=owner, division=division, container=container, watched=watched,
                  who=who, kind=kind, skip=skip, kinds=KINDS, owners=_owners(db, ctx),
                  scope=scope, clip=svc.clipboard_text([(ln.name, ln.quantity) for ln in lines]),
                  watch_count=db.scalar(select(func.count()).select_from(AssetWatch)) or 0,
                  watches=db.scalars(select(AssetWatch).order_by(AssetWatch.label)).all(),
                  now=utcnow(), sync_feeds=sync_info.feeds(db, "industry"))
    if request.query_params.get("ships") in ("show", "hide"):
        resp.set_cookie(SHIPS_COOKIE, ships, max_age=365 * 86400, samesite="lax")
    return resp


SHIPS_COOKIE = "assets_ships"


# ------------------------------------------------------------------ ships and fits

SLOT_GROUPS = (("HiSlot", "High slots"), ("MedSlot", "Mid slots"), ("LoSlot", "Low slots"),
               ("RigSlot", "Rigs"), ("SubSystemSlot", "Subsystems"), ("ServiceSlot", "Service slots"))
BAYS = {"DroneBay": "Drone bay", "FighterBay": "Fighter bay", "Cargo": "Cargo hold",
        "SpecializedFuelBay": "Fuel bay", "FleetHangar": "Fleet hangar", "ShipHangar": "Ship hangar",
        "SpecializedOreHold": "Ore hold", "SpecializedAmmoHold": "Ammo hold",
        "SpecializedGasHold": "Gas hold", "SpecializedMineralHold": "Mineral hold",
        "SpecializedSalvageHold": "Salvage hold", "SpecializedShipHold": "Ship hold",
        "SpecializedCommandCenterHold": "Command center hold", "SpecializedPlanetaryCommoditiesHold": "PI hold",
        "SpecializedIndustrialShipHold": "Industrial ship hold", "QuafeBay": "Quafe bay",
        "FrigateEscapeBay": "Frigate escape bay", "InfrastructureHangar": "Infrastructure hangar",
        "MobileDepotHold": "Mobile depot hold", "BoosterBay": "Booster bay", "CorpseBay": "Corpse bay",
        "StructureDeedBay": "Deed bay", "SpecializedAsteroidHold": "Asteroid hold"}
CYNO_KINDS = (("Covert Cynosural Field Generator", "covert"), ("Industrial Cynosural Field Generator", "industrial"),
              ("Cynosural Field Generator", "cyno"))
CYNO_LABEL = {"cyno": "Cyno", "covert": "Covert cyno", "industrial": "Industrial cyno"}
CYNO_TIP = {"cyno": "Normal cyno generator fitted", "covert": "Covert cyno generator fitted",
            "industrial": "Industrial cyno generator fitted"}
OZONE = "Liquid Ozone"


def slot_group(flag: str) -> tuple[str, bool]:
    """(where in the ship, fitted?) for an ESI location flag."""
    for prefix, label in SLOT_GROUPS:
        if flag.startswith(prefix):
            return label, True
    if flag.startswith("FighterTube"):
        return "Fighter tubes", False
    return BAYS.get(flag, flag or "Inside"), False


def ship_contents(db: Session, ship_ids: set[int]) -> dict[int, dict]:
    """Per ship: what's fitted (by slot group) and what's carried (by bay), and its cyno."""
    if not ship_ids:
        return {}
    rows = db.execute(select(Asset.location_id, Asset.type_id, Asset.quantity, Asset.location_flag)
                      .where(Asset.location_id.in_(list(ship_ids)))).all()
    names = svc.type_names(db, {r.type_id for r in rows})
    order = {label: i for i, (_p, label) in enumerate(SLOT_GROUPS)}
    out: dict[int, dict] = {i: {"fitted": {}, "carried": {}, "cyno": None, "ozone": 0, "modules": 0} for i in ship_ids}
    for r in rows:
        group, fitted = slot_group(r.location_flag or "")
        name = names.get(r.type_id, f"Type {r.type_id}")
        bucket = out[r.location_id]["fitted" if fitted else "carried"].setdefault(group, {})
        key = (r.type_id, name)
        bucket[key] = bucket.get(key, 0) + r.quantity
        if fitted:
            out[r.location_id]["modules"] += r.quantity
            for needle, kind in CYNO_KINDS:
                if needle in name and out[r.location_id]["cyno"] is None:
                    out[r.location_id]["cyno"] = kind
                    break
        if name == OZONE:
            out[r.location_id]["ozone"] += r.quantity
    for d in out.values():
        d["fitted"] = sorted(((g, sorted(((t, n, q) for (t, n), q in items.items()), key=lambda x: x[1]))
                              for g, items in d["fitted"].items()), key=lambda x: order.get(x[0], 99))
        d["carried"] = sorted(((g, sorted(((t, n, q) for (t, n), q in items.items()), key=lambda x: x[1]))
                               for g, items in d["carried"].items()), key=lambda x: x[0])
    return out


def ship_list(db: Session, ctx: dict, who: str = "") -> list[dict]:
    """Every assembled ship: type, name, owner, where, and its fit."""
    ship_types = select(TypeInfo.type_id).where(TypeInfo.category_id == 6)
    stmt = _who_filter(select(Asset).where(Asset.is_singleton.is_(True), Asset.type_id.in_(ship_types)), who)
    ships = list(db.scalars(stmt))
    if not ships:
        return []
    names = svc.type_names(db, {a.type_id for a in ships})
    groups = {t.type_id: t.group_name for t in db.scalars(select(TypeInfo).where(
        TypeInfo.type_id.in_({a.type_id for a in ships})))}
    inside = ship_contents(db, {a.item_id for a in ships})
    out = []
    for a in ships:
        node = ctx["containers"].get(a.item_id)
        place, system = site_label(ctx, a.site_id)
        holder = ctx["containers"].get(a.container_id) if a.container_id else None
        d = inside.get(a.item_id, {})
        type_name = names.get(a.type_id, f"Type {a.type_id}")
        out.append({"item_id": a.item_id, "type_id": a.type_id, "type": type_name,
                    "group": groups.get(a.type_id) or "", "name": (node.name if node and node.name else ""),
                    "owner": owner_label(ctx, a.owner_type, a.owner_id, a.division),
                    "owner_type": a.owner_type, "place": place, "system": system, "site_id": a.site_id,
                    "inside": (holder.name if holder and holder.name else "") if a.container_id else "",
                    "cyno": d.get("cyno"), "ozone": d.get("ozone", 0), "modules": d.get("modules", 0),
                    "fitted": d.get("fitted", []), "carried": d.get("carried", [])})
    return sorted(out, key=lambda x: (x["type"].lower(), x["name"].lower()))


# Clock positions on the in-game ring (degrees clockwise from 12 o'clock): (flag prefix, label,
# first slot's angle, step per slot, radius %). Highs start at 11 and run clockwise, mids from 2 past 3, lows start
# at 6 and climb back toward 4, rigs sit at 10 heading toward 9, subsystems inside near 11.
RING = (("HiSlot", "High", -30, 9, 45), ("MedSlot", "Mid", 58, 9, 45), ("LoSlot", "Low", 180, -9, 45),
        ("RigSlot", "Rig", 300, -9, 45), ("SubSystemSlot", "Subsystem", 210, 12, 45))


def ship_ring(db: Session, ship_id: int) -> list[dict]:
    """Fitted items placed around the ship like the in-game fitting window: each bank has
    fixed positions on the ring, so a slot keeps its place. A loaded charge (ammo, crystals,
    scripts) is a separate asset with the same slot flag; it's told apart by its category,
    not its count, and drawn as a small icon tucked against its gun."""
    import math
    rows = db.execute(select(Asset.type_id, Asset.quantity, Asset.location_flag)
                      .where(Asset.location_id == ship_id)).all()
    ids = {r.type_id for r in rows}
    names = svc.type_names(db, ids)
    cats = {t.type_id: t.category_id for t in db.scalars(select(TypeInfo).where(TypeInfo.type_id.in_(ids)))}
    for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids))):
        if cats.get(t.type_id) is None:
            cats[t.type_id] = t.category_id
    nm = lambda t: names.get(t, f"Type {t}")  # noqa: E731
    out = []
    for prefix, label, a0, step, rad in RING:
        slots: dict[int, list] = {}
        for r in rows:
            f = r.location_flag or ""
            if f.startswith(prefix) and f[len(prefix):].isdigit():
                slots.setdefault(int(f[len(prefix):]), []).append(r)
        for idx, items in sorted(slots.items()):
            mods = [r for r in items if cats.get(r.type_id) != 8]
            charges = [r for r in items if cats.get(r.type_id) == 8]
            mod = (mods or items)[0]
            if not mods:
                charges = items[1:]
            ang = math.radians(a0 + step * idx)
            x, y = round(50 + rad * math.sin(ang), 2), round(50 - rad * math.cos(ang), 2)
            d = {"bank": label, "idx": idx, "type_id": mod.type_id, "name": nm(mod.type_id),
                 "charge": None, "x": x, "y": y}
            if charges:
                c = max(charges, key=lambda r: r.quantity)
                # tuck the ammo icon toward the middle of the ring, just overlapping its gun
                ux, uy = (50 - x), (50 - y)
                n = math.hypot(ux, uy) or 1
                d["charge"] = {"type_id": c.type_id, "name": nm(c.type_id), "qty": sum(r.quantity for r in charges if r.type_id == c.type_id),
                               "dx": round(ux / n * 24), "dy": round(uy / n * 24)}
            out.append(d)
    return out


def ship_items(db: Session, ship_id: int) -> list[tuple[int, int, str]]:
    """Everything in a ship as (type_id, quantity, slot flag): fitted modules, charges,
    drones, cargo and the other bays, plus what sits inside containers carried in them
    (up to three levels, flagged Cargo)."""
    rows = db.execute(select(Asset.item_id, Asset.type_id, Asset.quantity, Asset.location_flag)
                      .where(Asset.location_id == ship_id)).all()
    out = [(r.type_id, r.quantity, r.location_flag or "") for r in rows]
    frontier = [r.item_id for r in rows if r.item_id]
    for _ in range(3):
        if not frontier:
            break
        inner = db.execute(select(Asset.item_id, Asset.type_id, Asset.quantity)
                           .where(Asset.location_id.in_(frontier))).all()
        out += [(r.type_id, r.quantity, "Cargo") for r in inner]
        frontier = [r.item_id for r in inner if r.item_id]
    return out


def ship_value(db: Session, ship_type_id: int, ship_id: int) -> tuple[float, int]:
    """Jita sell value of hull + everything fitted + everything carried, and how many
    item types had no price (counted as 0, so the value is at least this much)."""
    items = ship_items(db, ship_id)
    ids = {t for t, _q, _f in items} | {ship_type_id}
    px = prices.jita_sell(db, ids)
    total = px.get(ship_type_id, 0) + sum(px.get(t, 0) * q for t, q, _f in items)
    return total, len([i for i in ids if not px.get(i)])


BANKS = (("LoSlot", "Low"), ("MedSlot", "Mid"), ("HiSlot", "High"), ("RigSlot", "Rig"), ("SubSystemSlot", "Subsystem"))
DRONE_FLAGS = ("DroneBay", "FighterBay", "FighterTube")


def ship_exports(db: Session, ship_type_id: int, ship_id: int, fit_name: str | None) -> tuple[str, str]:
    """(EFT fit, multi-buy list) for one ship. EFT: [Hull, name], then low, mid, high, rigs,
    subsystems, drones, cargo; a charge follows its module after a comma. The multi-buy
    list is every item in the ship, hull included, one 'Name quantity' line per type."""
    from collections import Counter
    items = ship_items(db, ship_id)
    ids = {t for t, _q, _f in items} | {ship_type_id}
    names = svc.type_names(db, ids)
    cats = {t.type_id: t.category_id for t in db.scalars(select(TypeInfo).where(TypeInfo.type_id.in_(ids)))}
    for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids))):
        if cats.get(t.type_id) is None:
            cats[t.type_id] = t.category_id
    nm = lambda t: names.get(t, f"Type {t}")  # noqa: E731
    slots: dict[str, dict[int, dict]] = {p: {} for p, _l in BANKS}
    drones: Counter = Counter()
    cargo: Counter = Counter()
    for t, q, f in items:
        bank = next((p for p, _l in BANKS if f.startswith(p) and f[len(p):].isdigit()), None)
        if bank:
            slot = slots[bank].setdefault(int(f[len(bank):]), {"mod": None, "charge": None})
            slot["charge" if cats.get(t) == 8 else "mod"] = t
        elif f in DRONE_FLAGS:
            drones[t] += q
        else:
            cargo[t] += q
    blocks = []
    for prefix, label in BANKS:
        got = slots[prefix]
        if not got:
            continue
        lines = []
        for i in range(max(got) + 1):
            sl = got.get(i)
            if not sl or not sl["mod"]:
                lines.append(f"[Empty {label} slot]")
            else:
                lines.append(nm(sl["mod"]) + (f", {nm(sl['charge'])}" if sl["charge"] else ""))
        blocks.append("\n".join(lines))
    if drones:
        blocks.append("\n".join(f"{nm(t)} x{q}" for t, q in sorted(drones.items(), key=lambda x: nm(x[0]))))
    if cargo:
        blocks.append("\n".join(f"{nm(t)} x{q}" for t, q in sorted(cargo.items(), key=lambda x: nm(x[0]))))
    header = f"[{nm(ship_type_id)}, {fit_name or nm(ship_type_id)}]"
    eft = header + "\n" + "\n\n".join(blocks) + "\n"
    total: Counter = Counter({ship_type_id: 1})
    for t, q, _f in items:
        total[t] += q
    multi = "\n".join(f"{nm(t)} {q}" for t, q in sorted(total.items(), key=lambda x: nm(x[0]))) + "\n"
    return eft, multi


@router.get("/ships/{item_id}/fit")
async def ship_fit(request: Request, item_id: int, doctrine: str = "", db: Session = Depends(get_db, scope="function")):
    """The fit pop-up for one assembled ship (loaded into a dialog on the Ships page). When a
    doctrine is for this hull, the modules it doesn't ask for are crossed out: `doctrine` picks
    which one (the Doctrines tab), else the closest."""
    from fastapi import HTTPException
    a = db.scalar(select(Asset).where(Asset.item_id == item_id, Asset.is_singleton.is_(True)))
    ctx = _context(db)
    row = next((r for r in ship_list(db, ctx, "") if r["item_id"] == item_id), None) if a else None
    if not row:
        raise HTTPException(404)
    # Price everything in the ship now (anything missing or over an hour old), so the value
    # never rests on a price that was not fetched.
    await prices.ensure({t for t, _q, _f in ship_items(db, item_id)} | {row["type_id"]})
    db.expire_all()
    value, unpriced = ship_value(db, row["type_id"], item_id)
    eft, multi = ship_exports(db, row["type_id"], item_id, row.get("name"))
    from app.services import doctrines
    ring = ship_ring(db, item_id)
    chk = doctrines.ring_check(db, ring, item_id, row["type_id"], doctrine[:80])
    return render(request, "ship_fit.html", r=row, ring=ring, chk=chk, value=value,
                  unpriced=unpriced, eft=eft, multibuy=multi)


@router.get("/ships")
def ships_page(request: Request, q: str = "", cyno: str = "", who: str = "", system: str = "",
               db: Session = Depends(get_db, scope="function")):
    """Ship browser: every assembled ship with where it is and what's fitted; cyno ships."""
    ctx = _context(db)
    all_ships = ship_list(db, ctx, who)
    rows = all_ships
    if q:
        needle = q.lower()
        rows = [r for r in rows if needle in r["type"].lower() or needle in r["name"].lower()
                or needle in r["group"].lower() or needle in r["place"].lower() or needle in r["system"].lower()]
    if cyno in ("any", "cyno", "covert", "industrial"):
        rows = [r for r in rows if r["cyno"] and (cyno == "any" or r["cyno"] == cyno)]
    if system:
        rows = [r for r in rows if r["system"] == system]
    counts = {k: sum(1 for r in all_ships if r["cyno"] == k) for k in CYNO_LABEL}
    systems = sorted({r["system"] for r in all_ships if r["system"]})
    return render(request, "industry_ships.html", ships=rows, total=len(all_ships), q=q, cyno=cyno,
                  who=who, system=system, systems=systems, counts=counts, cyno_label=CYNO_LABEL, cyno_tip=CYNO_TIP,
                  owners=_owners(db, ctx), now=utcnow(), sync_feeds=sync_info.feeds(db, "industry"))


# ------------------------------------------------------------------ Ships › Doctrines

async def _doctrine_status(db: Session) -> tuple[dict, dict]:
    """The Doctrines tab: required fits against what everyone owns, priced at Jita sell."""
    import asyncio
    from app.services import doctrines
    ctx = _context(db)
    ships = ship_list(db, ctx, "")
    first = doctrines.status(db, ships)
    if first["unknown"]:                                  # names the static data doesn't know: ask ESI once
        if await doctrines.learn_names(db, set(first["unknown"])):
            first = doctrines.status(db, ships)
    nameless = {r["type_id"] for row in first["rows"] for sl in row["slots"]
                for k in ("missing", "wrong", "drones", "cargo", "upgrades") for r in sl[k] if r["name"].startswith("Type ")}
    if nameless:                                          # fitted items nobody has named yet: ask ESI
        try:
            from app.esi.resolver import resolve_names
            await asyncio.wait_for(resolve_names(db, nameless), timeout=8)
        except Exception:  # noqa: BLE001 — shown by number until next time
            pass
    try:
        await prices.ensure_quick(first["type_ids"])          # waits only for items never priced
    except Exception:  # noqa: BLE001 — priced with what's cached
        pass
    db.expire_all()
    st = doctrines.status(db, ships, prices.jita_sell(db, first["type_ids"]))
    for row in st["rows"]:
        for sl in row["slots"]:
            sh = sl["ship"]
            if sh and sl["packaged"]:
                sh["place"], sh["system"] = site_label(ctx, sh["site_id"])
                sh["owner"] = owner_label(ctx, sh["owner_type"], sh["owner_id"], sh.get("division", ""))
    st["source"] = prices.source_of(db, st["type_ids"])
    return st, ctx


@router.get("/ships/doctrines")
async def doctrines_page(request: Request, edit: str = "", db: Session = Depends(get_db, scope="function")):
    from app.services import doctrines
    st, _ctx = await _doctrine_status(db)
    editing = next((it for it in doctrines.listing(db) if it["key"] == edit), None) if edit and edit != "new" else None
    return render(request, "doctrines.html", st=st, edit=edit, editing=editing, now=utcnow(),
                  sync_feeds=sync_info.feeds(db, "industry"))


@router.post("/ships/doctrines/save")
def doctrine_save(request: Request, csrf: str = Form(""), key: str = Form(""), name: str = Form(""),
                  need: int = Form(1), eft: str = Form(""), db: Session = Depends(get_db, scope="function")):
    from app.services import doctrines
    require_csrf(request, csrf)
    try:
        k = doctrines.upsert(db, key, name, need, eft)
    except ValueError as e:
        flash(request, str(e), "error")
        return RedirectResponse(f"/industry/ships/doctrines?edit={key or 'new'}", status_code=303)
    db.commit()
    flash(request, "Doctrine saved.")
    return RedirectResponse(f"/industry/ships/doctrines#d-{k}", status_code=303)


@router.post("/ships/doctrines/delete")
def doctrine_delete(request: Request, csrf: str = Form(""), key: str = Form(""), db: Session = Depends(get_db, scope="function")):
    from app.services import doctrines
    require_csrf(request, csrf)
    doctrines.remove(db, key)
    db.commit()
    flash(request, "Doctrine removed.")
    return RedirectResponse("/industry/ships/doctrines", status_code=303)


HANGARS = {"Hangar": "Hangar", "HangarAll": "Hangar", "Deliveries": "Deliveries", "CorpDeliveries": "Deliveries",
           "AssetSafety": "Asset safety", "Unlocked": "Hangar", "Locked": "Hangar", "OfficeFolder": "Hangar", "AutoFit": "Hangar"}


def whereabouts(db: Session, ctx: dict, rows, ships: set[int]) -> list[dict]:
    """Where stacks are, one row per (station, who holds them, hangar, container or ship),
    biggest first. `ship`: inside an assembled ship (or one itself)."""
    kinds = svc.type_names(db, {n.type_id for n in ctx["containers"].values() if n.type_id})
    out: dict[tuple, dict] = {}
    for a in rows:
        holder = ctx["containers"].get(a.container_id) if a.container_id else None
        bay = "" if a.division else HANGARS.get(a.location_flag or "", "")
        inside = ""
        if a.container_id:
            kind = kinds.get(holder.type_id, "") if holder else ""
            name = holder.name if holder and holder.name else ""
            inside = f"{name} ({kind})" if name and kind and name != kind else name or kind or "Container"
            if a.container_id in ships:
                inside += " · " + slot_group(a.location_flag or "")[0]
        elif not a.division and not bay and a.location_flag:
            bay = slot_group(a.location_flag)[0]
        if a.owner_type == "corporation":
            corp = ctx["corps"].get(a.owner_id)
            who = (corp.name or corp.ticker) if corp else str(a.owner_id)
            hangar = ctx["divs"].get(a.owner_id, {}).get(a.division, a.division) if a.division else (bay or "Outside hangars")
        else:
            who, hangar = str(ctx["pilots"].get(a.owner_id, a.owner_id)), bay or "Hangar"
        key = (a.site_id, a.owner_type, a.owner_id, hangar, a.container_id, inside)
        row = out.get(key)
        if row is None:
            place, system = site_label(ctx, a.site_id)
            row = out[key] = {"place": place, "system": system, "who": who, "corp": a.owner_type == "corporation",
                              "hangar": hangar, "inside": inside, "quantity": 0, "stacks": 0,
                              "ship": a.item_id in ships or a.container_id in ships or a.location_id in ships,
                              "link": f"/industry/assets?site={a.site_id}&owner={a.owner_type}:{a.owner_id}"
                                      f"&division={a.division}&container={a.container_id or 0}"}
        row["quantity"] += a.quantity
        row["stacks"] += 1
    return sorted(out.values(), key=lambda r: (r["ship"], -r["quantity"], r["place"], r["who"]))


@router.get("/assets/item/{type_id}/window")
def asset_where(request: Request, type_id: int, bpc: int = 0, site: int = 0, owner: str = "", division: str = "",
                container: int = 0, watched: int = 0, who: str = "", ships: str = "", db: Session = Depends(get_db, scope="function")):
    """Where an item is, for the pop-up on the Assets page: each station, the character or corp
    hangar holding it, and the container or ship it's in. Follows the page's filters; what the
    page leaves out for being inside a ship is listed too, marked."""
    ctx = _context(db)
    if ships not in ("show", "hide"):
        ships = request.cookies.get(SHIPS_COOKIE, "hide")
    fitted = fitted_ships(db)
    stmt = _in_scope(db, select(Asset).where(Asset.type_id == type_id, Asset.is_bpc.is_(bool(bpc))),
                     site, owner, division, container, bool(watched), who)
    rows = whereabouts(db, ctx, db.scalars(stmt).all(), fitted)
    left_out = ships == "hide" and container not in fitted
    counted = [r for r in rows if not (left_out and r["ship"])]
    name = svc.type_names(db, {type_id}).get(type_id, f"Type {type_id}") + (" (Copy)" if bpc else "")
    return render(request, "partials/asset_pop.html", item=name, type_id=type_id, rows=rows, left_out=left_out,
                  total=sum(r["quantity"] for r in counted), aboard=sum(r["quantity"] for r in rows if r["ship"]),
                  icon=svc.icon_variant(name, svc.categories(db, {type_id}).get(type_id), bool(bpc)))


@router.get("/assets/export.txt", response_class=PlainTextResponse)
def assets_export(request: Request, q: str = "", site: int = 0, owner: str = "", division: str = "",
                  container: int = 0, watched: int = 0, who: str = "", kind: str = "",
                  skip: str = "", ships: str = "", db: Session = Depends(get_db, scope="function")):
    """The same selection as the page, as `Name Quantity` lines (for other tools)."""
    if ships not in ("show", "hide"):
        ships = request.cookies.get(SHIPS_COOKIE, "hide")
    rows, names = _filtered(db, q, site, owner, division, container, bool(watched), who,
                            ",".join(kind_list(kind)), fitted_ships(db) if ships == "hide" else set(), skip)
    return svc.clipboard_text([(ln.name, ln.quantity) for ln in _aggregate(rows, names, _context(db))])


def _quiet(request: Request) -> bool:
    """A background (fetch) request from the page: answer with JSON, no flash, no reload."""
    return request.headers.get("x-requested-with") == "fetch"


@router.post("/assets/watch")
def watch(request: Request, csrf: str = Form(""), kind: str = Form(""), target: int = Form(0),
          owner_id: int = Form(0), division: str = Form(""), label: str = Form(""),
          back: str = Form("/industry/assets"), db: Session = Depends(get_db, scope="function")):
    require_csrf(request, csrf)
    if kind not in ("system", "site", "division", "personal", "container") or not target:
        if _quiet(request):
            return JSONResponse({"ok": False, "error": "Unknown place."}, status_code=400)
        flash(request, "Unknown place.", "error")
    else:
        on = svc.toggle_watch(db, kind, target, owner_id or None, division, label)
        db.commit()
        if _quiet(request):
            return JSONResponse({"ok": True, "on": on})
        flash(request, f"{'Watching' if on else 'Stopped watching'} {label or 'that place'}."
                       + (" It now counts toward Materials." if on else ""))
    return RedirectResponse(back if back.startswith("/industry/") else "/industry/assets",
                            status_code=303)


@router.post("/assets/pin")
def pin(request: Request, csrf: str = Form(""), system: str = Form(""),
        back: str = Form("/industry/assets"), db: Session = Depends(get_db, scope="function")):
    """Pin a system to the top of the places list (or unpin it)."""
    require_csrf(request, csrf)
    pins = pinned(db)
    on = system not in pins
    pins = pins + [system] if on else [p for p in pins if p != system]
    row = db.get(Setting, PINS_KEY) or Setting(key=PINS_KEY, value="[]")
    row.value = json.dumps(pins)
    db.merge(row)
    db.commit()
    if _quiet(request):
        return JSONResponse({"ok": True, "on": on})
    return RedirectResponse(back if back.startswith("/industry/") else "/industry/assets",
                            status_code=303)


# ------------------------------------------------------------------ Materials page

def watch_covering(watches, ctx: dict, site, otype, oid, div, path) -> tuple[int | None, str]:
    """The watched place an asset line falls in (the most specific one): (watch id, label)."""
    ids = {int(x) for x in (path or "").strip(",").split(",") if x}
    loc = ctx["locations"].get(site)
    sys_id = loc.system_id if loc else None
    best = None
    for w in watches:
        rank = None
        if w.kind == "container" and w.target_id in ids:
            rank = 0
        elif w.kind == "division" and (site, otype, oid, div) == (w.target_id, "corporation", w.owner_id, w.division):
            rank = 1
        elif w.kind == "personal" and (site, otype, oid) == (w.target_id, "character", w.owner_id):
            rank = 1
        elif w.kind == "site" and site == w.target_id:
            rank = 2
        elif w.kind == "system" and w.target_id in (sys_id, site):
            rank = 3
        if rank is not None and (best is None or rank < best[0]):
            best = (rank, w.id, w.label or site_label(ctx, site)[0])
    return (best[1], best[2]) if best else (None, site_label(ctx, site)[0])


class _Place(NamedTuple):
    name: str | None
    system_id: int | None
    system_name: str | None


def _place_ctx(db: Session, rows) -> dict:
    """Just the places named in these grouped asset rows (name, system), as plain tuples:
    enough for watch_covering and site_label without loading every Location."""
    ids = list({r[1] for r in rows if r[1] is not None})
    places: dict[int, _Place] = {}
    for i in range(0, len(ids), 500):
        q = select(Location.location_id, Location.name, Location.system_id, Location.system_name).where(
            Location.location_id.in_(ids[i:i + 500]))
        for lid, name, sys_id, sys_name in db.execute(q):
            places[lid] = _Place(name, sys_id, sys_name)
    return {"locations": places}


def watched_by_site(db: Session) -> dict[tuple[int, int], dict[int, int]]:
    """{(watch id, structure id): {type: units}} for everything in watched places."""
    stmt = select(Asset.type_id, Asset.site_id, Asset.owner_type, Asset.owner_id,
                  Asset.division, Asset.container_path, func.sum(Asset.quantity)).group_by(
        Asset.type_id, Asset.site_id, Asset.owner_type, Asset.owner_id, Asset.division,
        Asset.container_path).where(svc.watch_filter(db))
    watches = db.scalars(select(AssetWatch)).all()
    rows = db.execute(stmt).all()
    ctx = _place_ctx(db, rows)
    out: dict[tuple[int, int], dict[int, int]] = defaultdict(dict)
    for tid, site, otype, oid, div, path, qty in rows:
        wid, _label = watch_covering(watches, ctx, site, otype, oid, div, path)
        if wid is None or not qty or site is None:
            continue
        d = out[(wid, site)]
        d[tid] = d.get(tid, 0) + int(qty)
    return dict(out)


def watched_character_hangars(db: Session, flags: tuple[str, ...]) -> dict[tuple[int, int], dict[int, int]]:
    """{(character id, structure id): {type: units}}: what characters keep in their own
    hangars, counting only what sits inside a watched place (never the rest of their assets)."""
    stmt = select(Asset.type_id, Asset.site_id, Asset.owner_id, Asset.division, Asset.container_path,
                  func.sum(Asset.quantity)).where(
        svc.watch_filter(db), Asset.owner_type == "character", Asset.location_flag.in_(flags),
        Asset.is_bpc.is_(False)).group_by(Asset.type_id, Asset.site_id, Asset.owner_id, Asset.division,
                                          Asset.container_path)
    watches = db.scalars(select(AssetWatch)).all()
    rows = db.execute(stmt).all()
    ctx = _place_ctx(db, [(r[0], r[1]) for r in rows])
    out: dict[tuple[int, int], dict[int, int]] = defaultdict(dict)
    for tid, site, oid, div, path, qty in rows:
        wid, _label = watch_covering(watches, ctx, site, "character", oid, div, path)
        if wid is None or not qty or site is None:
            continue
        d = out[(oid, site)]
        d[tid] = d.get(tid, 0) + int(qty)
    return dict(out)


def watched_pockets(db: Session) -> dict[tuple[int, str, int], dict[int, int]]:
    """{(structure id, "char" | "corp", owner id): {type: units}}: watched stock split by who
    can reach it. A character's own assets (hangar, ships, containers) are theirs alone; a
    corp's divisions belong to its members."""
    stmt = select(Asset.type_id, Asset.site_id, Asset.owner_type, Asset.owner_id, Asset.division,
                  Asset.container_path, func.sum(Asset.quantity)).where(
        svc.watch_filter(db), Asset.is_bpc.is_(False)).group_by(
        Asset.type_id, Asset.site_id, Asset.owner_type, Asset.owner_id, Asset.division, Asset.container_path)
    watches = db.scalars(select(AssetWatch)).all()
    rows = db.execute(stmt).all()
    ctx = _place_ctx(db, [(r[0], r[1]) for r in rows])
    out: dict[tuple[int, str, int], dict[int, int]] = defaultdict(dict)
    for tid, site, otype, oid, div, path, qty in rows:
        wid, _label = watch_covering(watches, ctx, site, otype, oid, div, path)
        if wid is None or not qty or site is None or oid is None:
            continue
        d = out[(site, "corp" if otype in ("corporation", "corp") else "char", oid)]
        d[tid] = d.get(tid, 0) + int(qty)
    return dict(out)


def material_places(db: Session, scope: str, ctx: dict) -> dict[int, list[dict]]:
    """Per item type: how much is in each watched place (or, for all assets, each
    structure), biggest first. Goods reserved for open bulk jobs are a negative line, so
    the lines add up to the stock shown."""
    stmt = select(Asset.type_id, Asset.site_id, Asset.owner_type, Asset.owner_id,
                  Asset.division, Asset.container_path, func.sum(Asset.quantity)).group_by(
        Asset.type_id, Asset.site_id, Asset.owner_type, Asset.owner_id, Asset.division,
        Asset.container_path)
    watches = db.scalars(select(AssetWatch)).all()
    if scope != "all":
        stmt = stmt.where(svc.watch_filter(db))

    def covering(site, otype, oid, div, path) -> tuple[int | None, str]:
        return watch_covering(watches, ctx, site, otype, oid, div, path)

    out: dict[int, dict[tuple, int]] = defaultdict(lambda: defaultdict(int))
    for tid, site, otype, oid, div, path, qty in db.execute(stmt):
        key = covering(site, otype, oid, div, path) if scope != "all" else (None, site_label(ctx, site)[0])
        out[tid][key] += int(qty or 0)
    from app.services.bulk import reserved_quantities
    for tid, qty in reserved_quantities(db).items():
        if tid in out and qty:
            out[tid][(None, "Reserved for open bulk jobs (not yours)")] -= qty
    targets = {(t.type_id, t.watch_id): t for t in db.scalars(select(PlaceTarget))}
    result = {}
    for tid, d in out.items():
        rows = []
        for (wid, label), qty in sorted(d.items(), key=lambda kv: -kv[1]):
            t = targets.get((tid, wid)) if wid else None
            lo, hi = (t.min_qty, t.max_qty) if t else (None, None)
            rows.append({"label": label, "qty": qty, "watch_id": wid, "min_qty": lo, "max_qty": hi,
                         "short": max(0, lo - qty) if lo else 0,
                         "excess": max(0, qty - hi) if hi is not None else 0})
        result[tid] = rows
    return result


def _merged(lines: list[tuple]) -> list[tuple[str, int]]:
    """One line per item for multibuy / Janice: the all-places amount, or the stockpiles'
    amounts added up, whichever is more (they overlap, so they aren't added together)."""
    total: dict[str, int] = {}
    places: dict[str, int] = defaultdict(int)
    for name, qty, place in lines:
        if place is None:
            total[name] = qty
        else:
            places[name] += qty
    return sorted((n, max(total.get(n, 0), places.get(n, 0))) for n in set(total) | set(places))


def material_values(db: Session, every: list) -> tuple[dict[int, float], set[int]]:
    """ISK per unit for the Materials page: Jita buy, else Jita sell, else CCP's average.
    Also returns the types with no Jita price (or one older than an hour) to fetch."""
    from datetime import timedelta as _td
    from app.models import AdjustedPrice, MarketPrice
    ids = {ln.type_id for ln in every}
    if not ids:
        return {}, set()
    mp = {p.type_id: p for p in db.scalars(select(MarketPrice).where(MarketPrice.type_id.in_(ids)))}
    adj = {p.type_id: p.average or p.adjusted for p in db.scalars(
        select(AdjustedPrice).where(AdjustedPrice.type_id.in_(ids)))}
    unit, stale = {}, set()
    cutoff = utcnow() - _td(hours=1)
    for t in ids:
        p = mp.get(t)
        v = (p.jita_buy or p.jita_sell) if p else None
        unit[t] = v or adj.get(t) or 0.0
        if p is None or not p.updated_at or p.updated_at < cutoff:
            stale.add(t)
    return unit, stale


_price_tasks: set = set()


@router.get("/materials")
async def materials_page(request: Request, scope: str = "watched", mode: str = "",
                         db: Session = Depends(get_db, scope="function")):
    sections, every = material_lines(db, scope)
    where = material_places(db, scope, _context(db))
    cats = svc.categories(db, {ln.type_id for ln in every})
    unit, stale = material_values(db, every)
    for ln in every:
        ln.where = where.get(ln.type_id, [])
        ln.icon = svc.icon_variant(ln.name, cats.get(ln.type_id))
        ln.unit = unit.get(ln.type_id, 0.0)
        ln.value = ln.quantity * ln.unit
    totals = {g: sum(ln.value for ln in lines) for g, lines in sections.items()}
    grand = sum(totals.values())
    if stale:
        import asyncio
        from app.services import prices
        t = asyncio.get_running_loop().create_task(prices.ensure(stale))
        _price_tasks.add(t)
        t.add_done_callback(_price_tasks.discard)
    # Stock levels per stockpile (several watched places) on top of the all-places ones.
    place_shop = [(ln.name, p["short"], p["label"]) for ln in every if len(ln.where) > 1
                  for p in ln.where if p["short"]]
    place_sell = [(ln.name, p["excess"], p["label"]) for ln in every if len(ln.where) > 1
                  for p in ln.where if p["excess"]]
    shopping = sorted([(ln.name, ln.short, None) for ln in every if ln.short] + place_shop)
    selling = sorted([(ln.name, ln.excess, None) for ln in every if ln.excess] + place_sell)
    from app.models import Setting
    from app.services import restock
    db.commit()
    return render(request, "industry_materials.html", sections=sections, scope=scope,
                  totals=totals, grand=grand, pricing=bool(stale),
                  shop_mode=mode == "shop", restock=restock.plan(db) if scope != "all" else [],
                  restock_auto=db.get(Setting, RESTOCK_AUTO_KEY) is not None,
                  shopping=shopping, selling=selling,
                  clip_all=svc.clipboard_text([(ln.name, ln.quantity) for ln in sorted(
                      every, key=lambda x: x.name.lower())]),
                  clip_shop=svc.clipboard_text(_merged(shopping)),
                  clip_sell=svc.clipboard_text(_merged(selling)),
                  watch_count=db.scalar(select(func.count()).select_from(AssetWatch)) or 0,
                  now=utcnow(), sync_feeds=sync_info.feeds(db, "industry"))


RESTOCK_AUTO_KEY = "restock:auto_tasks"


@router.post("/materials/restock")
def restock_action(request: Request, csrf: str = Form(""), action: str = Form(""),
                   db: Session = Depends(get_db, scope="function")):
    """Create haul tasks for stockpiles under their minimum, or switch doing it
    automatically (after each asset sync) on or off."""
    from app.models import Setting
    from app.services import restock
    require_csrf(request, csrf)
    if action == "tasks":
        n = restock.create_tasks(db)
        flash(request, f"Added {n} haul task{'s' if n != 1 else ''} (Manufacturing › Tasks)." if n
              else "Nothing new to haul: open restock tasks already cover it, or no place has spare stock.")
    elif action in ("auto_on", "auto_off"):
        row = db.get(Setting, RESTOCK_AUTO_KEY)
        if action == "auto_on" and row is None:
            db.add(Setting(key=RESTOCK_AUTO_KEY, value="1"))
        elif action == "auto_off" and row is not None:
            db.delete(row)
    db.commit()
    return RedirectResponse("/industry/materials#restock", status_code=303)


@router.post("/materials/janice")
def materials_janice(request: Request, csrf: str = Form(""), scope: str = Form("watched"),
                     db: Session = Depends(get_db, scope="function")):
    """The buy list (what Copy buy list copies) as a saved Janice appraisal at Jita buy, as a link."""
    from app.services import janice_usage, prices
    from app.services.hauling_v2 import janice
    require_csrf(request, csrf)
    text, key = _export_text(db, "shopping", scope), prices.janice_key(db)
    db.close()                                          # Janice can take a while: hold nothing open meanwhile
    try:
        url = janice.create(text, key, pricing="buy")
    except janice.JaniceError as e:
        return JSONResponse({"ok": False, "msg": f"No link: {e}."})
    finally:
        try:
            janice_usage.flush(db)
            db.commit()
        except Exception:  # noqa: BLE001 - the count is nice to have, the link is the point
            db.rollback()
    return JSONResponse({"ok": True, "url": url, "msg": "Janice link ready, priced at Jita buy."})


def _export_text(db: Session, list: str, scope: str) -> str:
    _sections, every = material_lines(db, scope)
    where = material_places(db, scope, _context(db)) if list in ("shopping", "sell") else {}
    if list in ("shopping", "sell"):
        key = "short" if list == "shopping" else "excess"
        lines = [(ln.name, getattr(ln, key), None) for ln in every if getattr(ln, key)]
        lines += [(ln.name, p[key], p["label"]) for ln in every
                  if len(where.get(ln.type_id, [])) > 1 for p in where[ln.type_id] if p[key]]
        pairs = _merged(lines)
    else:
        pairs = [(ln.name, ln.quantity) for ln in every]
    return svc.clipboard_text(sorted(pairs))


@router.get("/materials/export.txt", response_class=PlainTextResponse)
def materials_export(list: str = "all", scope: str = "watched", db: Session = Depends(get_db, scope="function")):
    return _export_text(db, list, scope)


def _qty(v: str) -> int | None:
    from app.utils import parse_amount
    n = parse_amount(v)
    return None if n is None else int(n)


@router.post("/materials/targets")
async def save_targets(request: Request, db: Session = Depends(get_db, scope="function")):
    form = await request.form()
    require_csrf(request, str(form.get("csrf", "")))
    changed = 0
    ids = {int(k.split("_", 1)[1]) for k in form if k.startswith(("min_", "max_"))
           and k.split("_", 1)[1].isdigit()}
    for tid in ids:
        lo, hi = _qty(str(form.get(f"min_{tid}", ""))), _qty(str(form.get(f"max_{tid}", "")))
        row = db.get(MaterialTarget, tid)
        if lo is None and hi is None:
            if row:
                db.delete(row)
                changed += 1
            continue
        row = row or MaterialTarget(type_id=tid)
        if (row.min_qty, row.max_qty) != (lo, hi):
            changed += 1
        row.min_qty, row.max_qty = lo, hi
        db.add(row)
    keys = {tuple(int(x) for x in k.split("_")[1:3]) for k in form
            if k.startswith(("pmin_", "pmax_")) and all(x.isdigit() for x in k.split("_")[1:3])}
    for tid, wid in keys:
        lo = _qty(str(form.get(f"pmin_{tid}_{wid}", "")))
        hi = _qty(str(form.get(f"pmax_{tid}_{wid}", "")))
        row = db.get(PlaceTarget, (tid, wid))
        if lo is None and hi is None:
            if row:
                db.delete(row)
                changed += 1
            continue
        if db.get(AssetWatch, wid) is None:
            continue
        row = row or PlaceTarget(type_id=tid, watch_id=wid)
        if (row.min_qty, row.max_qty) != (lo, hi):
            changed += 1
        row.min_qty, row.max_qty = lo, hi
        db.add(row)
    db.commit()
    flash(request, f"Saved stock levels ({changed} changed).")
    scope = str(form.get("scope", "watched"))
    return RedirectResponse(f"/industry/materials?scope={scope}&mode=shop", status_code=303)
