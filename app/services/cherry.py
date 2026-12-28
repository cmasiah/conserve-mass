"""Cherry Orchard: stock kept in containers you paste in from the game.

There's no ESI link: the game can't show what's inside a corp's containers to a script, so you
open a container, copy its contents and paste them under that container's name. Everything is
kept in its own tables, apart from the Assets, Materials and Blueprints pages.

The page answers three questions at a glance: how many copies of each capital hull we hold,
how many of each part, and where a given item sits.
"""
from __future__ import annotations

import copy
import json
import re
from collections import defaultdict
from datetime import timedelta

from sqlalchemy import delete, event, func, or_, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import CherryBox, CherryItem, CherryPaste, SdeProduct, SdeType, Setting

CATS_KEY = "cherry:cats"                # {category: [keywords]}
ITEM_CAT_KEY = "cherry:itemcat"         # {type_id: category}
TH_PARTS_KEY = "cherry:th_parts"        # [yellow, orange, red]: a count at or under each number
TH_HULLS_KEY = "cherry:th_hulls"
ALERT_HULLS_KEY = "cherry:alert_hulls"  # send an alert when a hull reaches the red number
ALERT_PARTS_KEY = "cherry:alert_parts"
KNOWN_KEY = "cherry:known"              # types ever seen (so "out of X" still shows)
NEURO = "Neuro & Genetics"
CORE = "Core Temps, Life & Autos"
DEFAULT_CATS = {"FTLs": ["FTL"], CORE: ["Core Temperature", "Life Support Backup", "Auto-Integrity"], "Triggers": ["Trigger"],
                NEURO: ["Genetic", "Neurolink Protection", "Neurolink Enhancer", "Programmable Purification"]}
DEFAULT_TH = {"parts": [40, 20, 10], "hulls": [3, 2, 1]}
OTHER = "Other parts"
UNSORTED = OTHER
COMPONENTS = "Capital components"
STRUCTURES = "Structures"
T2_PROD = "Capital T2 production"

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
ADVANCED_CLASSES = {"Supers & Titans", "Jump Freighters"}
FACTION_META = 4
ADVANCED_NAMES = {"Zirnitra"}         # hulls to hide with "advanced ships" whatever their meta group
MUTE_CATS_KEY = "cherry:mute_cats"
MUTE_ITEMS_KEY = "cherry:mute_items"
NAME_CLASS = {"Avalanche": "Freighters", "Rorqual": "Industrial", "Orca": "Industrial",
              "Bowhead": "Industrial", "Squall": "Industrial"}
NOT_LISTED_UNOWNED = {"Industrial Command Ship"}    # groups that also hold small ships (Porpoise)
COMPONENT_GROUP = "Advanced Capital Construction Components"   # the normal carrier / dread / freighter parts
T2_GROUP = "Capital Construction Components"                    # T2 capital production products
STRUCTURE_CATEGORIES = {65, 66}


# ------------------------------------------------------------------ settings helpers

def _get(db: Session, key: str, default=None):
    from app.services import memo
    raw = memo.setting(db, key)           # once a request, also when the row does not exist
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _put(db: Session, key: str, value) -> None:
    db.merge(Setting(key=key, value=json.dumps(value)))


def cats(db: Session) -> dict[str, list[str]]:
    saved = _get(db, CATS_KEY, None)
    if not saved:
        return dict(DEFAULT_CATS)
    renames = {"Genetics": NEURO, "Core Temps": CORE}   # renamed in code: keep their place, add the new words
    if any(k in saved and v not in saved for k, v in renames.items()):
        saved = {renames[k] if k in renames and renames[k] not in saved else k:
                 (sorted(set(w) | set(DEFAULT_CATS[renames[k]])) if k in renames and renames[k] not in saved else w)
                 for k, w in saved.items()}
    return saved


def thresholds(db: Session) -> dict[str, list[int]]:
    out = {}
    for key, name in ((TH_PARTS_KEY, "parts"), (TH_HULLS_KEY, "hulls")):
        v = _get(db, key, None)
        out[name] = [int(x) for x in v] if isinstance(v, list) and len(v) == 3 else list(DEFAULT_TH[name])
    return out


def band(n: int, th: list[int]) -> int:
    """0 fine, 1 yellow, 2 orange, 3 red: the count is at or under that tier's number."""
    return 3 if n <= th[2] else 2 if n <= th[1] else 1 if n <= th[0] else 0


def alert_flags(db: Session) -> dict[str, bool]:
    return {"hulls": _get(db, ALERT_HULLS_KEY, True), "parts": _get(db, ALERT_PARTS_KEY, False)}


def muted(db: Session) -> dict:
    """Categories (keys like 'hull:Carriers' / 'part:Other parts') and type ids left out of every alert."""
    return {"cats": set(_get(db, MUTE_CATS_KEY, [])), "skip": {int(t) for t in _get(db, MUTE_ITEMS_KEY, [])}}


def save_alerts(db: Session, form) -> None:
    """The Alerts pane: the two switches and the items left out."""
    _put(db, ALERT_HULLS_KEY, form.get("alert_hulls") == "1")
    _put(db, ALERT_PARTS_KEY, form.get("alert_parts") == "1")
    _put(db, MUTE_ITEMS_KEY, sorted({int(t) for t in form.getlist("mute_item") if str(t).isdigit()}))


def alert_items(hulls: list[dict], groups: list[dict]) -> list[dict]:
    """Every tracked item for the Alerts pane's "leave out" list: reds first, then by name."""
    rows = [{"type_id": h["type_id"], "name": h["name"] + " hull", "group": g["label"], "have": h["count"], "band": h["band"]}
            for g in hulls for h in g["hulls"]]
    rows += [{"type_id": p["type_id"], "name": p["name"].replace(" Blueprint", ""), "group": g["label"], "have": p["have"], "band": p["band"]}
             for g in groups for p in g["rows"]]
    rows.sort(key=lambda r: (-r["band"], r["name"].lower()))
    return rows


def mute_item(db: Session, type_id: int) -> None:
    """Leave one item out of every alert and report; it stays listed in the Alerts pane so it can be brought back."""
    _put(db, MUTE_ITEMS_KEY, sorted({int(t) for t in _get(db, MUTE_ITEMS_KEY, [])} | {int(type_id)}))


def attention(db: Session, hulls: list[dict], groups: list[dict]) -> list[dict]:
    """Everything needing a look: out, red, orange or yellow, and not silenced. Worst first."""
    th = thresholds(db)
    out = []
    for g in hulls:
        for h in g["hulls"]:
            if not h["muted"] and (h["count"] == 0 or h["band"]):
                out.append({"type_id": h["type_id"], "name": h["name"] + " hull", "have": h["count"], "band": h["band"] or 3,
                            "min": th["hulls"][{1: 0, 2: 1, 3: 2}[h["band"] or 3]], "adv": h["advanced"], "group": g["label"]})
    for g in groups:
        for p in g["rows"]:
            if not p["muted"] and (p["have"] == 0 or p["band"]):
                b = p["band"] or 3
                out.append({"type_id": p["type_id"], "name": p["name"].replace(" Blueprint", ""), "have": p["have"], "band": b,
                            "min": th["parts"][{1: 0, 2: 1, 3: 2}[b]], "adv": False, "group": g["label"]})
    out.sort(key=lambda r: (-r["band"], r["have"], r["name"].lower()))
    return out


def toggle_mute_cat(db: Session, key: str) -> bool:
    """Flip one category's alarms; returns True when it is now muted."""
    cur = set(_get(db, MUTE_CATS_KEY, []))
    now = key not in cur
    cur.symmetric_difference_update({key})
    _put(db, MUTE_CATS_KEY, sorted(cur))
    return now


# ------------------------------------------------------------------ names

def _group_names(db: Session) -> dict[int, str]:
    from app.services import mfg       # imported late: mfg pulls in most of the app
    return mfg.group_names(db)


COPYING = 5        # ESI industry activity: copying


def _left(seconds: float) -> str:
    s = max(0, int(seconds))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m:02d}m" if h else f"{m}m"


def cooking(db: Session) -> dict[int, dict]:
    """Blueprint copies being made right now: {blueprint type: {copies, pct, left, jobs}} from
    the copying jobs the app can see (linked characters' own, and tracked corporations'),
    kept to the blueprint holder's corporation when that is known. pct and left are those of
    the job finishing first; jobs = [{copies, pct, left, who, done}] soonest first."""
    from app.models import Character, CherryCopyJob, EntityName, IndustryJob
    from app.services import orchard
    rows = list(db.scalars(select(IndustryJob).where(IndustryJob.activity_id == COPYING,
                                                     IndustryJob.status.in_(("active", "ready")))))
    seen = {j.job_id for j in rows}
    # a corp's copying jobs read just for this (see Corporations on the Characters page)
    for c in db.scalars(select(CherryCopyJob).where(CherryCopyJob.status.in_(("active", "ready")))):
        if c.job_id not in seen:
            rows.append(IndustryJob(job_id=c.job_id, owner_type="corporation", owner_id=c.corporation_id,
                                    installer_id=c.installer_id, activity_id=COPYING,
                                    blueprint_type_id=c.blueprint_type_id, runs=c.runs, status=c.status,
                                    start_date=c.start_date, end_date=c.end_date))
    if not rows:
        return {}
    corp = orchard.corp(db)[0]
    chars = {c.character_id: c for c in db.scalars(select(Character).where(
        Character.character_id.in_({j.installer_id for j in rows})))}
    if corp:
        rows = [j for j in rows if (j.owner_type == "corporation" and j.owner_id == corp)
                or (j.installer_id in chars and chars[j.installer_id].corporation_id == corp)]
    names = {e.entity_id: e.name for e in db.scalars(select(EntityName).where(
        EntityName.entity_id.in_({j.installer_id for j in rows})))} if rows else {}
    now = utcnow()
    out: dict[int, dict] = {}
    for j in sorted(rows, key=lambda j: j.end_date):
        start, end = j.start_date.replace(tzinfo=None), j.end_date.replace(tzinfo=None)
        n = now.replace(tzinfo=None)
        total = max(1.0, (end - start).total_seconds())
        done = j.status == "ready" or n >= end
        pct = 1.0 if done else min(1.0, max(0.0, (n - start).total_seconds() / total))
        who = (chars[j.installer_id].name if j.installer_id in chars else names.get(j.installer_id)) or "someone"
        job = {"copies": j.runs, "pct": pct, "done": done, "who": who,
               "left": "ready to deliver" if done else _left((end - n).total_seconds()) + " left"}
        slot = out.setdefault(j.blueprint_type_id, {"copies": 0, "jobs": []})
        slot["copies"] += j.runs
        slot["jobs"].append(job)
    for slot in out.values():
        first = slot["jobs"][0]
        slot["pct"], slot["left"] = first["pct"], first["left"]
        slot["tip"] = " · ".join(f"+{jb['copies']} copying, {jb['who']}, {jb['left']}" for jb in slot["jobs"])
    return out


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


def empty_box(db: Session, box: CherryBox) -> None:
    """The container holds nothing now (its contents were moved elsewhere): a deliberate
    choice, never what a blank or unreadable paste does."""
    box.items.clear()
    box.pasted_at = utcnow()
    db.flush()


def box_named(db: Session, name: str, create: bool = True) -> CherryBox | None:
    name = _clean(name)
    box = db.scalar(select(CherryBox).where(func.lower(CherryBox.name) == name.lower()))
    if box is None and create and name:
        box = CherryBox(name=name)
        db.add(box)
        db.flush()
    return box


def set_excluded(db: Session, box_id: int, excluded: bool) -> CherryBox | None:
    """Leave a container out of the numbers (or count it again). It stays searchable."""
    box = db.get(CherryBox, box_id)
    if box is not None:
        box.excluded = bool(excluded)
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


# ------------------------------------------------------------------ export
# The Export pop-up: what needs refilling, everything in stock, or the containers as they were
# pasted. Each comes as a table for the pop-up, as text to copy, and as a .txt or .csv file.

EXPORTS = {"needed": "Needed", "all": "All", "backup": "By container"}
_LEVEL = {"out": "Out", 3: "Low", 2: "Warn", 1: "Attention", 0: "OK"}       # the page's own words
_LEVEL_ORDER = {"Out": 0, "Low": 1, "Warn": 2, "Attention": 3}


def stock_lines(db: Session) -> list[dict]:
    """Every hull blueprint and part on the page, one line each: {name, category, have,
    level (Out / Low / Warn / Attention / OK / Muted), lvl, refill}. `refill` is how many more
    bring it back over the first colour number, so nothing flags it; 0 when it is fine or
    silenced. Advanced hulls never held are left out, as on the report."""
    th = thresholds(db)
    groups = hull_groups(db)
    bp_names = type_names(db, {h["bp_id"] for g in groups for h in g["hulls"]})
    out = []

    def line(name: str, category: str, have: int, band_: int, quiet: bool, first: int) -> dict:
        lvl = 0 if quiet else ("out" if have == 0 else band_)
        return {"name": name, "category": category, "have": have, "lvl": lvl,
                "level": "Muted" if quiet else _LEVEL[lvl], "refill": max(0, first + 1 - have) if lvl else 0}
    for g in groups:
        for h in g["hulls"]:
            if h["state"] == "never" and h["advanced"]:
                continue
            out.append(line(bp_names.get(h["bp_id"]) or f"{h['name']} Blueprint", g["label"], h["count"],
                            band(h["count"], th["hulls"]), h["muted"], th["hulls"][0]))
    for p in parts(db):
        out.append(line(p["name"], p["category"], p["have"], band(p["have"], th["parts"]), p["muted"], th["parts"][0]))
    return out


def export_table(db: Session, what: str) -> dict:
    """One export, ready for the pop-up and the files: {what, label, cols: [{key, label,
    num}], rows: [{...}], count, text (to copy: a header line and tab-separated lines; the
    containers' own paste-back blocks for "backup"), stamp, file (a name without extension)}."""
    now = utcnow()
    if what == "backup":
        names = type_names(db, set(db.scalars(select(CherryItem.type_id))))
        rows = [{"container": box.name, "name": f"{names.get(i.type_id, i.type_id)}{' (Original)' if i.kind == 'bpo' else ''}",
                 "have": i.quantity}
                for box in db.scalars(select(CherryBox).order_by(CherryBox.name))
                for i in sorted(box.items, key=lambda i: names.get(i.type_id, ""))]
        cols = [{"key": "container", "label": "Container"}, {"key": "name", "label": "Item"},
                {"key": "have", "label": "Quantity", "num": True}]
        text = export_text(db)
    else:
        rows = stock_lines(db)
        if what == "needed":
            rows = sorted((r for r in rows if r["level"] in _LEVEL_ORDER),
                          key=lambda r: (_LEVEL_ORDER[r["level"]], r["category"], r["name"].lower()))
        cols = [{"key": "name", "label": "Item"}, {"key": "have", "label": "Have", "num": True},
                {"key": "refill", "label": "Refill", "num": True}, {"key": "level", "label": "Level"},
                {"key": "category", "label": "Category"}]
        text = "\n".join(["\t".join(c["label"] for c in cols)]
                         + ["\t".join(str(r[c["key"]]) for c in cols) for r in rows]) + "\n"
    return {"what": what, "label": EXPORTS[what], "cols": cols, "rows": rows, "count": len(rows), "text": text,
            "stamp": f"{now:%Y-%m-%d %H:%M} EVE", "file": f"cherry-orchard-{what}-{now:%Y-%m-%d}"}


def export_csv(table: dict) -> str:
    """The same rows as a .csv file. A text cell that a spreadsheet would run as a formula
    (it starts with = + - or @: a container can be named anything) gets a leading quote."""
    import csv
    import io

    def cell(v):
        return "'" + v if isinstance(v, str) and v[:1] in "=+-@" else v
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow([c["label"] for c in table["cols"]])
    for r in table["rows"]:
        w.writerow([cell(r[c["key"]]) for c in table["cols"]])
    return buf.getvalue()


# ------------------------------------------------------------------ reading stock

def boxes(db: Session) -> list[dict]:
    names = {}
    out = []
    for b in db.scalars(select(CherryBox).order_by(CherryBox.name)):
        out.append({"id": b.id, "name": b.name, "kinds": len(b.items), "units": sum(i.quantity for i in b.items),
                    "copies": sum(i.quantity for i in b.items if i.kind != "item" and i.kind != "bpo"),
                    "at": b.pasted_at, "excluded": bool(b.excluded)})
    del names
    return out


# ------------------------------------------------------------------ one answer per request
# The page, the alerts, the report and the members' view each ask for the hulls and parts
# several times over (critical, part_groups, visibility...). Within one database session the
# answer can't change until something is written, so it is worked out once and handed out as
# a copy; any flush, commit or rollback forgets it.

_MEMO = "cherry.memo"


def _memo(db: Session, name: str, fn):
    m = db.info.setdefault(_MEMO, {})
    if name not in m:
        m[name] = fn()
    return copy.deepcopy(m[name])


def forget(db: Session) -> None:
    db.info.pop(_MEMO, None)


@event.listens_for(Session, "after_flush")
@event.listens_for(Session, "after_commit")
@event.listens_for(Session, "after_rollback")
def _forget_on_write(session, *_args) -> None:
    session.info.pop(_MEMO, None)


def _aside(db: Session) -> dict[int, list[tuple[str, int]]]:
    """What excluded containers hold, by type: [(container, quantity)], biggest first. Shown on
    the tiles as "not counted" so they can be found; never in a number."""
    out: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in _rows(db, counted=False):
        if r.excluded and r.kind != "bpo":
            out[r.type_id][r.name] += r.quantity
    return {t: sorted(b.items(), key=lambda kv: -kv[1]) for t, b in out.items()}


def _rows(db: Session, counted: bool = True):
    """Every item in the containers. `counted`: only containers that count toward the numbers
    (an excluded container, say copies with poor ME/TE or few runs, is still found by search)."""
    q = select(CherryItem.type_id, CherryItem.quantity, CherryItem.kind, CherryBox.name, CherryBox.excluded) \
        .join(CherryBox, CherryBox.id == CherryItem.box_id)
    if counted:
        q = q.where(CherryBox.excluded.is_(False))
    return db.execute(q).all()


def find(db: Session, q: str) -> list[dict]:
    """Where is it: every container holding an item whose name has all the words typed."""
    words = [w for w in q.lower().split() if w]
    if not words:
        return []
    rows = _rows(db, counted=False)                 # search sees every container, counted or not
    names = type_names(db, {r.type_id for r in rows})
    out = []
    for r in rows:
        name = names.get(r.type_id, f"Type {r.type_id}")
        if all(w in name.lower() for w in words):
            out.append({"type_id": r.type_id, "name": name, "kind": r.kind, "qty": r.quantity, "box": r.name,
                        "excluded": bool(r.excluded)})
    for (tid, kind), n in _deductions(db).items():
        name = names.get(tid)
        if name and all(w in name.lower() for w in words) and n:
            out.append({"type_id": tid, "name": name, "kind": kind, "qty": -n, "box": "On contracts (posted or accepted)"})
    out.sort(key=lambda x: (x["name"], -x["qty"]))
    return out


def hull_groups(db: Session) -> list[dict]:
    return _memo(db, "hull_groups", lambda: _hull_groups(db))


def _hull_groups(db: Session) -> list[dict]:
    """[{label, total, hulls: [{type_id, bp_id, name, count, originals, boxes, min, state}]}]
    for every capital hull we hold, or have ever held (so "out" still shows)."""
    rows = _rows(db)
    aside = _aside(db)
    ded = _deductions(db)
    known = {int(x) for x in _get(db, KNOWN_KEY, [])}
    groups = _group_names(db)
    # every capital hull that can be built, so ones we've never held show as 0 too
    want_groups = {g for _l, gs in HULL_CLASSES for g in gs} - NOT_LISTED_UNOWNED
    gids = {gid for gid, n in groups.items() if n in want_groups}
    hull_types = list(db.scalars(select(SdeType).where(SdeType.published.is_(True),     # in SQL: not every type in EVE
                                                       or_(SdeType.group_id.in_(gids or {0}), SdeType.name.in_(list(NAME_CLASS))))))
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
    th = thresholds(db)["hulls"]
    for bp in bp_ids:
        pt = ptypes.get(product.get(bp))
        if pt is None:
            continue
        label = _hull_class(groups.get(pt.group_id), pt.name)
        if label is None:
            continue
        per[label][bp] = {"type_id": pt.type_id, "bp_id": bp, "name": pt.name, "count": 0, "originals": 0,
                          "boxes": defaultdict(int),
                          "advanced": label in ADVANCED_CLASSES or groups.get(pt.group_id) == "Lancer Dreadnought"
                          or pt.meta_group_id == FACTION_META or pt.name in ADVANCED_NAMES}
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
    mute = muted(db)
    out = []
    for label, _g in HULL_CLASSES:
        if label in per:
            hulls = sorted(per[label].values(), key=lambda h: (h["count"] != 0, -h["count"], h["name"]))
            for h in hulls:
                h["boxes"] = sorted(h["boxes"].items(), key=lambda kv: -kv[1])
                h["aside"] = aside.get(h["bp_id"], [])
                seen = h["bp_id"] in known or h["count"] or h["originals"] or h["contracted"] or h["aside"]
                h["band"] = band(h["count"], th)
                h["state"] = ("never" if not seen else "out") if h["count"] == 0 else ("low" if h["band"] == 3 else "ok")
                h["muted"] = f"hull:{label}" in mute["cats"] or h["type_id"] in mute["skip"]
                if h["state"] == "never" or h["muted"]:      # silenced or never held: plain, no colour, no flag
                    h["band"] = 0
                    if h["muted"] and h["state"] != "never":
                        h["state"] = "ok"
            out.append({"label": label, "total": sum(h["count"] for h in hulls), "hulls": hulls,
                        "advanced": label in ADVANCED_CLASSES,
                        "low": sum(1 for h in hulls if h["state"] in ("low", "out"))})
    return out


def _deductions(db: Session) -> dict[tuple[int, str], int]:
    from app.services.cherry_contracts import deductions
    return _memo(db, "deductions", lambda: deductions(db))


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
    if chosen and (chosen in cat_map or chosen in (OTHER, COMPONENTS, STRUCTURES, T2_PROD)):
        return chosen
    low = name.lower()
    keyword = next((cat for cat, words in cat_map.items() if any(w and w.lower() in low for w in words)), None)
    if group in (COMPONENT_GROUP, T2_GROUP):
        if keyword and "thermonuclear trigger" not in low:    # FTLs, Neurolink cells, core temps...: your own group first
            return keyword
        return T2_PROD if group == COMPONENT_GROUP else COMPONENTS
    if cat_id in STRUCTURE_CATEGORIES or group.startswith("Structure") or "Standup" in name:
        return STRUCTURES
    if keyword:
        return keyword
    return OTHER


def parts(db: Session) -> list[dict]:
    return _memo(db, "parts", lambda: _parts(db))


def _parts(db: Session) -> list[dict]:
    """Stock by item type (hull copies excluded) with category and minimum."""
    rows = _rows(db)
    have: dict[int, int] = defaultdict(int)
    where: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    hulls = {h["bp_id"] for g in hull_groups(db) for h in g["hulls"]}
    ded = _deductions(db)
    for r in rows:
        have[r.type_id] += r.quantity
        where[r.type_id][r.name] += r.quantity
    th = thresholds(db)["parts"]
    mute = muted(db)
    aside = _aside(db)
    item_cat, cat_map = _get(db, ITEM_CAT_KEY, {}), cats(db)
    ids = (set(have) | set(_get(db, KNOWN_KEY, [])) | set(aside)) - hulls       # held only in excluded containers: a 0 tile
    names = type_names(db, ids)
    made = dict(db.execute(select(SdeProduct.blueprint_type_id, SdeProduct.type_id)
                           .where(SdeProduct.activity == "manufacturing", SdeProduct.blueprint_type_id.in_(ids))).all()) if ids else {}
    types = {t.type_id: t for t in db.scalars(select(SdeType).where(SdeType.type_id.in_(ids | set(made.values()))))}
    gnames = _group_names(db)
    out = []
    for t in ids:
        name = names.get(t, f"Type {t}")
        eff = types.get(made.get(t, t))           # a blueprint is sorted by what it makes
        grp = gnames.get(eff.group_id, "") if eff else ""
        cat = category_of(name, t, grp, eff.category_id if eff else None, cat_map, item_cat)
        gone = ded.get((t, "bpc"), 0) + ded.get((t, "item"), 0)
        qty = max(0, have.get(t, 0) - gone)
        quiet = f"part:{cat}" in mute["cats"] or t in mute["skip"]
        bnd = 0 if quiet else band(qty, th)
        out.append({"type_id": t, "name": name, "category": cat, "have": qty, "contracted": gone, "muted": quiet,
                    "band": bnd, "low": bnd == 3, "bp": name.endswith("Blueprint"),
                    "boxes": sorted(where[t].items(), key=lambda kv: -kv[1]), "aside": aside.get(t, [])})
    order = [COMPONENTS, *cat_map, T2_PROD, STRUCTURES, OTHER]
    out.sort(key=lambda p: (order.index(p["category"]) if p["category"] in order else 50, p["have"] > 0, p["name"]))
    return out


def part_groups(db: Session) -> list[dict]:
    by: dict[str, list[dict]] = {}
    for p in parts(db):                      # parts() is already in display order
        by.setdefault(p["category"], []).append(p)
    return [{"label": c, "rows": items, "have": sum(p["have"] for p in items),
             "low": sum(1 for p in items if p["low"])} for c, items in by.items()]


REPORT_SHORT = {"Force Auxiliaries": "FAX", "Dreadnoughts": "Dreads", COMPONENTS: "Components"}      # class names as the corp says them


REPORT_LEVELS = (("out", "out", "🔴 OUT"), ("crit", "low", "🟠 LOW"), ("warn", "warn", "🟡 WARN"), ("head", "attention", "🔵 ATTENTION"))


def report_parts(db: Session) -> dict:
    """The stock report in pieces, so the page can build it live from what is switched on:
    {title, rule, levels: [{key, word, label, n, n_muted, text, text_muted}], marked: {n, text}}.
    Each level's text comes twice: as alerted on, and with the muted items added (tagged).
    Advanced hulls never held are in neither: nobody expects them."""
    th = thresholds(db)
    found: dict[str, list] = {k: [] for k, _w, _l in REPORT_LEVELS}
    for g in hull_groups(db):
        for h in g["hulls"]:
            if h["state"] == "never" and h["advanced"]:
                continue
            lvl = "out" if h["count"] == 0 else {3: "crit", 2: "warn", 1: "head"}.get(band(h["count"], th["hulls"]) if h["muted"] else h["band"])
            if lvl:
                found[lvl].append((h["name"], REPORT_SHORT.get(g["label"], g["label"]), h["count"], bool(h["muted"])))
    for p in parts(db):
        lvl = "out" if p["have"] == 0 else {3: "crit", 2: "warn", 1: "head"}.get(band(p["have"], th["parts"]) if p["muted"] else p["band"])
        if lvl:
            found[lvl].append((p["name"].replace(" Blueprint", ""), REPORT_SHORT.get(p["category"], p["category"]), p["have"], bool(p["muted"])))
    limit = {"crit": 2, "warn": 1, "head": 0}

    def block(key: str, label: str, with_muted: bool) -> tuple[int, str]:
        items = sorted((x for x in found[key] if with_muted or not x[3]), key=lambda x: (x[1], x[2], x[0].lower()))
        if not items:
            return 0, ""
        # Each level is a small header: Discord then spaces the levels evenly by itself, where a blank
        # line after a bullet list leaves a wide gap. (A black circle can't be seen on Discord's dark page.)
        head = f"### {label}" + (f" — parts ≤ {th['parts'][limit[key]]}, hulls ≤ {th['hulls'][limit[key]]}" if key in limit else "")
        lines = [f"{head} ({len(items)})"]
        by: dict[str, list[str]] = {}
        for name, cat, n, quiet in items:
            by.setdefault(cat, []).append((name if key == "out" else f"{name} ({n:,})") + (" (muted)" if quiet else ""))
        for cat, names in by.items():
            lines.append(f"__**{cat}:**__")
            lines.extend(f"* {n}" for n in names)
        return len(items), "\n".join(lines)
    levels = []
    for key, word, label in REPORT_LEVELS:
        n, text = block(key, label, False)
        n_all, text_all = block(key, label, True)
        levels.append({"key": key, "word": word, "label": label.split(" ", 1)[1], "n": n, "n_muted": n_all - n, "text": text, "text_muted": text_all})
    from app.services import orchard
    off = orchard.marked(db)
    mark_names = {m["type_id"]: m for m in orchard.mark_log(db) if m["unavailable"]}
    marked = [f"### ⛔ MARKED UNAVAILABLE ({len(off)})"] + [
        f"* {mark_names.get(tid, {}).get('name') or tid} — {m.by_name or '?'}, {m.at:%Y-%m-%d}" for tid, m in sorted(off.items(), key=lambda kv: kv[1].at)]
    return {"title": f"## Cherry Orchard stock report — {utcnow():%Y-%m-%d %H:%M} UTC", "rule": "─" * 24, "levels": levels,
            "marked": {"n": len(off), "text": "\n".join(marked) if off else ""}}


def report(db: Session, marked: bool = False, levels=None, muted: bool = False) -> str:
    """A leadership-ready stock report (Discord markdown), kept short: what is out, low, at
    the warning number and worth attention, each with its threshold, by category with one item
    per bullet. Levels with nothing in them are left out. `levels` keeps only those level keys,
    `muted` adds the muted items, `marked` what was marked unavailable by hand. The page builds
    the same text from report_parts() as its buttons are clicked."""
    parts_ = report_parts(db)
    on = [lv for lv in parts_["levels"] if levels is None or lv["key"] in levels]
    lines = [parts_["title"], "### " + " · ".join(f"{lv['n'] + (lv['n_muted'] if muted else 0)} {lv['word']}" for lv in on), parts_["rule"]]
    lines += [t for t in ((lv["text_muted"] if muted else lv["text"]) for lv in on) if t]
    if marked and parts_["marked"]["text"]:
        lines.append(parts_["marked"]["text"])
    return "\n".join(lines).rstrip() + "\n"


def critical(db: Session) -> list[dict]:
    """Everything at the red number: shown on the page whatever the alert switches say."""
    if not db.scalar(select(CherryItem.id).limit(1)):
        return []   # nothing pasted yet: zero stock would be a false alarm
    th = thresholds(db)
    mute = muted(db)
    out = [{**p, "min": th["parts"][2], "kind": "part"} for p in parts(db)
           if p["low"] and f"part:{p['category']}" not in mute["cats"] and p["type_id"] not in mute["skip"]]
    for g in hull_groups(db):
        if f"hull:{g['label']}" in mute["cats"]:
            continue
        for h in g["hulls"]:
            if h["state"] in ("low", "out") and h["type_id"] not in mute["skip"]:
                out.append({"type_id": h["type_id"], "name": f"{h['name']} hull copies", "category": g["label"],
                            "have": h["count"], "min": th["hulls"][2], "low": True, "kind": "hull"})
    return out


def low_parts(db: Session) -> list[dict]:
    """What raises an alert (Home list, notifications): reds, for the kinds switched on."""
    on = alert_flags(db)
    return [p for p in critical(db) if on["hulls" if p["kind"] == "hull" else "parts"]]


def save_settings(db: Session, form) -> None:
    """The settings drawer: alert switches, colour numbers, and the part categories (rename, add,
    remove, match words, and the blueprint names pasted into each)."""
    for field, key in (("th_parts", TH_PARTS_KEY), ("th_hulls", TH_HULLS_KEY)):
        nums = []
        for tier, default in zip(("y", "o", "r"), DEFAULT_TH[field[3:]]):
            v = str(form.get(f"{field}_{tier}", "")).strip().replace(",", "")
            nums.append(int(v) if v.isascii() and v.isdigit() and len(v) <= 9 else default)
        nums.sort(reverse=True)                 # yellow >= orange >= red
        _put(db, key, nums)
    if "cat_name" not in form and not form.getlist("cat_name"):
        return
    item_cat = _get(db, ITEM_CAT_KEY, {})
    new_cats: dict[str, list[str]] = {}
    renamed: dict[str, str] = {}
    pasted: dict[str, str] = {}
    for old, name, words, items in zip(form.getlist("cat_old"), form.getlist("cat_name"),
                                       form.getlist("cat_words"), form.getlist("cat_items")):
        name = " ".join(name.split())[:60]
        if not name or name in (OTHER, COMPONENTS, STRUCTURES, T2_PROD) or name in new_cats:
            continue
        new_cats[name] = [w.strip() for w in words.split(",") if w.strip()]
        if old and old != name:
            renamed[old] = name
        pasted[name] = items
    for t, c in list(item_cat.items()):          # carry assignments over a rename, drop removed categories
        if c in renamed:
            item_cat[t] = renamed[c]
        elif c not in new_cats and c not in (OTHER, COMPONENTS, STRUCTURES, T2_PROD):
            del item_cat[t]
    for name, text in pasted.items():
        wanted = {_clean(l.split("\t")[0]).lower() for l in text.splitlines() if l.strip()}
        wanted |= {w.removesuffix(" blueprint") + " blueprint" for w in wanted}    # the copies sit in boxes under the blueprint's name
        for t in [t for t, c in item_cat.items() if c == name]:
            del item_cat[t]                      # the box is the full list of what's put in by name
        if wanted:
            found = list(db.execute(select(SdeType.type_id, SdeType.name).where(func.lower(SdeType.name).in_(wanted))))
            have_bp = {n.lower() for _t, n in found if n.endswith("Blueprint")}
            for tid, tname in found:
                if tname.endswith("Blueprint") or (tname + " Blueprint").lower() not in have_bp:
                    item_cat[str(tid)] = name
    _put(db, CATS_KEY, new_cats or dict(DEFAULT_CATS))
    _put(db, ITEM_CAT_KEY, item_cat)


def category_items(db: Session) -> dict[str, list[str]]:
    """Names put into each category by hand, for the settings box."""
    item_cat = _get(db, ITEM_CAT_KEY, {})
    names = type_names(db, {int(t) for t in item_cat})
    out: dict[str, list[str]] = defaultdict(list)
    for t, c in item_cat.items():
        out[c].append(names.get(int(t), f"Type {t}"))
    return {c: sorted(v) for c, v in out.items()}


# ------------------------------------------------------------------ what pastes changed

PASTE_LOG_KEEP = 2000          # entries kept; the oldest go first


def held(box: CherryBox) -> dict:
    """{(type, kind): units} a container holds now."""
    return {(i.type_id, i.kind): int(i.quantity or 0) for i in box.items}


def paste_change(db: Session, was: dict, now: dict) -> dict:
    """What a paste changed in a container: item types that are new, gone, or hold more or
    fewer units than before, each with its units, for the note on the row and the log.
    {parts: [[words, tone]], lines: [[change, item, note]], units_in, units_out, text}."""
    names = type_names(db, {t for t, _k in set(was) | set(now)})

    def name(k):
        return names.get(k[0], str(k[0])) + (" (original)" if k[1] == "bpo" else "")
    new = [k for k in now if k not in was]
    gone = [k for k in was if k not in now]
    more = [k for k in now if k in was and now[k] > was[k]]
    fewer = [k for k in now if k in was and now[k] < was[k]]
    groups = (("new", "up", new, sum(now[k] for k in new)), ("gone", "down", gone, -sum(was[k] for k in gone)),
              ("more", "up", more, sum(now[k] - was[k] for k in more)), ("fewer", "down", fewer, sum(now[k] - was[k] for k in fewer)))
    parts = [[f"{len(ks)} {word} {units:+,}".replace("-", "−"), tone] for word, tone, ks, units in groups if ks]
    lines = sorted(([f"+{now[k]:,}", name(k), "new"] for k in new), key=lambda r: r[1]) \
        + sorted(([f"−{was[k]:,}", name(k), "gone"] for k in gone), key=lambda r: r[1]) \
        + sorted(([f"{now[k] - was[k]:+,}".replace("-", "−"), name(k), f"{was[k]:,} → {now[k]:,}"] for k in more + fewer),
                 key=lambda r: r[1])
    return {"parts": parts or [["No change", "same"]], "lines": lines, "text": " · ".join(p[0] for p in parts) or "No change",
            "units_in": sum(u for _w, _t, _k, u in groups if u > 0), "units_out": -sum(u for _w, _t, _k, u in groups if u < 0)}


def log_paste(db: Session, box: CherryBox, change: dict, who: str = "") -> None:
    """Keep a paste that changed something (one that changed nothing isn't news)."""
    if not change["lines"]:
        return
    db.add(CherryPaste(box_name=box.name, who=(who or "")[:100], units_in=change["units_in"], units_out=change["units_out"],
                       summary=json.dumps(change["parts"]), lines=json.dumps(change["lines"])))
    db.flush()
    old = db.scalars(select(CherryPaste.id).order_by(CherryPaste.id.desc()).offset(PASTE_LOG_KEEP).limit(1)).first()
    if old is not None:
        db.execute(delete(CherryPaste).where(CherryPaste.id <= old))


def paste_log(db: Session, limit: int = 300) -> dict:
    """The log, newest first, and the bigger picture: units in, out and net over the last
    day, week, thirty days and everything kept."""
    now = utcnow()
    rows = list(db.scalars(select(CherryPaste).order_by(CherryPaste.at.desc(), CherryPaste.id.desc())))
    spans = []
    for label, days in (("24 hours", 1), ("7 days", 7), ("30 days", 30), ("All kept", None)):
        got = [r for r in rows if days is None or r.at >= now - timedelta(days=days)]
        spans.append({"label": label, "n": len(got), "in": sum(r.units_in for r in got), "out": sum(r.units_out for r in got),
                      "net": sum(r.units_in - r.units_out for r in got)})
    out = []
    for r in rows[:limit]:
        lines = json.loads(r.lines or "[]")
        out.append({"at": r.at, "box": r.box_name, "who": r.who, "in": r.units_in, "out": r.units_out, "net": r.units_in - r.units_out,
                    "parts": json.loads(r.summary or "[]"), "tip": [[ln[1], ln[0], ln[2]] for ln in lines[:14]], "rest": max(0, len(lines) - 14),
                    "find": " ".join([r.box_name, r.who] + [ln[1] for ln in lines]).lower()})
    return {"rows": out, "spans": spans, "total": len(rows)}
