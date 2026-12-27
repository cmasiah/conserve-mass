"""Tasks for the build on screen: things still to get before it can start.

All of them are kept by the app:
  shop  buy what the shopping list says
  bp    get the blueprint copies the plan needs
  haul  one per haul in the plan (from structure, to structure, before / after reacting)
  hand  one per hand-over between hangars in a structure (see mfg_handover)
Shopping and blueprints are one open task per build while something is missing. Hauls and
hand-overs are one per move, kept by a key. Each is updated as the plan changes and finished
by itself once the plan no longer needs it (or, for hauls, once the items have arrived).
Clearing one by hand keeps it away until what it asks for changes."""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import MfgTask

UNSAVED = "Unsaved build"
KEEP_DONE_DAYS = 30


def scope(project_id: int | None):
    """Tasks of one person's build: the saved project, or the unsaved one (id None)."""
    from app.services import owner
    return (MfgTask.owner_id == owner.current(),
            MfgTask.project_id == project_id if project_id else MfgTask.project_id.is_(None),
            MfgTask.project != "")


def prune(db: Session) -> None:
    """Finished tasks go after a month."""
    from datetime import timedelta
    from sqlalchemy import delete
    db.execute(delete(MfgTask).where(MfgTask.status == "done",
                                     MfgTask.done_at < utcnow() - timedelta(days=KEEP_DONE_DAYS)))


def _sig(items: list[dict]) -> str:
    return ",".join(str(i) for i in sorted(r["type_id"] for r in items))


def _sync_one(db: Session, kind: str, project: tuple, items: list[dict], title: str,
              value: float, to_label: str) -> None:
    pid, pname = project
    rows = list(db.scalars(select(MfgTask).where(MfgTask.kind == kind, *scope(pid))
                           .order_by(MfgTask.created_at.desc())))
    open_t = next((t for t in rows if t.status == "open"), None)
    if not items:
        if open_t:
            open_t.status, open_t.done_at, open_t.done_how = "done", utcnow(), "covered"
        return
    sig = _sig(items)
    qty = {str(r["type_id"]): r.get("qty", 0) for r in items}
    if open_t:
        open_t.title, open_t.items, open_t.value = title[:200], json.dumps(items), value
        open_t.baseline = json.dumps({"sig": sig, "qty": qty})
        return
    last = rows[0] if rows else None
    if last and last.done_how not in ("covered", "build cleared") and _nothing_more(json.loads(last.baseline or "{}"), sig, qty):
        return                                    # cleared by hand and nothing new is missing
    db.add(MfgTask(kind=kind, title=title[:200], from_label="", to_label=to_label, items=json.dumps(items),
                   value=value, project=pname[:120], project_id=pid, owner_id=_me(),
                   created_at=utcnow(), baseline=json.dumps({"sig": sig, "qty": qty})))


def _nothing_more(base: dict, sig: str, qty: dict) -> bool:
    """A task cleared by hand stays away while it asks for nothing more: no new item, and no
    item in a bigger amount. (Tasks cleared before amounts were kept compare item types only.)"""
    old = base.get("qty")
    if old is None:
        return base.get("sig") == sig
    return all(k in old and n <= old[k] for k, n in qty.items())


def _me() -> int:
    from app.services import owner
    return owner.current()


def sync_plan_tasks(db: Session, project: tuple, buy: list[dict], buy_isk: float,
                    blueprints: list[dict]) -> None:
    """buy: [{type_id, name, qty}] the shopping list; blueprints: [{type_id, name, qty}] copies still needed (runs)."""
    n = len(buy)
    _sync_one(db, "shop", project, buy, f"Buy {n} item{'s' if n != 1 else ''}",
              buy_isk, "Materials")
    b = len(blueprints)
    _sync_one(db, "bp", project, blueprints, f"Get {b} blueprint cop{'ies' if b != 1 else 'y'}",
              0.0, "Blueprints")


def _sync_keyed(db: Session, project: tuple, kind: str, moves: list[dict]) -> None:
    """moves: [{key, title, from_label, from_system, to_label, to_system, items, value, volume,
    to_site_id, held}] (held: what the destination holds now, for hauls closing on arrival)."""
    pid, pname = project
    rows = [r for r in db.scalars(select(MfgTask).where(MfgTask.kind == kind, *scope(pid))
                                  .order_by(MfgTask.created_at.desc()))]
    meta = {r.id: json.loads(r.baseline or "{}") for r in rows}
    keyed = [r for r in rows if meta[r.id].get("key")]
    want = {m["key"]: m for m in moves}
    for r in keyed:
        if r.status == "open" and meta[r.id]["key"] not in want:
            r.status, r.done_at, r.done_how = "done", utcnow(), "covered"
    for key, m in want.items():
        sig = _sig(m["items"]) + "|" + ",".join(str(i["qty"]) for i in sorted(m["items"], key=lambda i: i["type_id"]))
        mine = [r for r in keyed if meta[r.id]["key"] == key]
        open_t = next((r for r in mine if r.status == "open"), None)
        items = json.dumps([{"type_id": i["type_id"], "name": i["name"], "qty": i["qty"],
                             **({"from": i["from"]} if i.get("from") else {})} for i in m["items"]])
        if open_t:
            b = meta[open_t.id]
            held = b.get("held") or {}
            for i in m["items"]:                       # new items: measure arrival from now
                held.setdefault(str(i["type_id"]), (m.get("held") or {}).get(i["type_id"], 0))
            open_t.title, open_t.items, open_t.value = m["title"][:200], items, m["value"]
            open_t.volume = m.get("volume", 0.0)
            open_t.from_label, open_t.to_label = m["from_label"][:200], m["to_label"][:200]
            open_t.baseline = json.dumps({"key": key, "sig": sig, "held": held, "how": m.get("how", "")})
            continue
        last = mine[0] if mine else None
        if last and last.done_how in ("cleared", "by hand", "done") and meta[last.id].get("sig") == sig:
            continue                                   # cleared by hand and nothing changed
        if last and last.done_how == "arrived" and meta[last.id].get("sig") == sig:
            continue
        db.add(MfgTask(kind=kind, title=m["title"][:200], from_label=m["from_label"][:200],
                       from_system=(m.get("from_system") or "")[:64], to_label=m["to_label"][:200],
                       to_system=(m.get("to_system") or "")[:64], items=items, value=m["value"],
                       volume=m.get("volume", 0.0), project=pname[:120], project_id=pid, owner_id=_me(),
                       created_at=utcnow(),
                       to_site_id=m.get("to_site_id"),
                       baseline=json.dumps({"key": key, "sig": sig, "how": m.get("how", ""),
                                            "held": {str(i["type_id"]): (m.get("held") or {}).get(i["type_id"], 0)
                                                     for i in m["items"]}})))


def _who(label: str) -> str:
    """'Nyxx Cesaille's hangar' -> 'Nyxx Cesaille'; a corp hangar keeps its name."""
    return label[:-len("'s hangar")] if label.endswith("'s hangar") else label


def _qty(n: float) -> str:
    return f"{n:,.0f}" if n >= 100 else f"{n:,.1f}"


def sync_move_tasks(db: Session, project: tuple, hauls: list[dict], hands: list[dict],
                    held_at: dict[int, dict[int, int]] | None = None) -> None:
    """Hauls (res.hauls) and hand-overs (mfg_handover.plan moves) as tasks, kept in step.
    Hand-overs are one task per person (or corp hangar) per structure and phase, whatever they
    come from: the items say where each comes from, so the same item never shows in two tasks."""
    from app.services.mfg_handover import how
    held_at = held_at or {}
    hm = []
    for h in hauls:
        after = h.get("stage") == "after"
        hm.append({"key": f"haul:{h['site_id']}>{h['to_site']}:{h.get('stage', 'before')}",
                   "title": f"Haul {_qty(h['m3'])} m³ to {h.get('to_system') or h['to_label']}" + (" after reacting" if after else ""),
                   "from_label": h["label"], "from_system": h["system"], "to_label": h["to_label"],
                   "to_system": h.get("to_system") or "", "items": h["items"], "value": h["value"],
                   "volume": h["m3"], "to_site_id": h["to_site"], "held": held_at.get(h["to_site"], {})})
    _sync_keyed(db, project, "haul", hm)
    merged: dict[tuple, dict] = {}
    for m in hands:
        phase = "after" if m["kind"] == "after" else "before"
        k = (m["site"], phase, m["to"])
        g = merged.setdefault(k, {"key": f"give:{m['site']}:{phase}:{m['to'][0]}{m['to'][1]}", "phase": phase,
                                  "to_label": m["to_label"], "site_label": m["site_label"], "system": m["system"],
                                  "items": {}, "from": [], "how": [], "value": 0.0, "m3": 0.0})
        g["from"].append(m["from_label"])
        line = how(m)
        if line not in g["how"]:
            g["how"].append(line)
        g["value"] += m["value"]
        g["m3"] += m.get("m3", 0.0)
        for i in m["items"]:                          # one line per item, its sources noted
            r = g["items"].setdefault(i["type_id"], {"type_id": i["type_id"], "name": i["name"], "qty": 0, "from": []})
            r["qty"] += i["qty"]
            if m["from_label"] not in r["from"]:
                r["from"].append(m["from_label"])
    km = []
    for g in merged.values():
        n = len(g["items"])
        km.append({"key": g["key"], "title": f"Give {_who(g['to_label'])} {n} item{'s' if n != 1 else ''}"
                                              + (" after making" if g["phase"] == "after" else ""),
                   "from_label": " + ".join(dict.fromkeys(g["from"])), "from_system": g["system"],
                   "to_label": f"{g['to_label']} · {g['site_label']}", "to_system": g["system"],
                   "items": list(g["items"].values()), "value": g["value"], "volume": g["m3"],
                   "how": " ".join(g["how"])})
    _sync_keyed(db, project, "hand", km)


# The order the work is done in: get things, bring them in, hand them over, build, move on.
_RANK = {"shop": 0, "bp": 1, "haul": 2, "hand": 3}


def rank(t: MfgTask) -> tuple:
    """Sort key for the Tasks pane: buy, blueprints, hauls in, hand-overs, then what comes
    after making (hand-overs, then hauls after reacting); bigger first within a step."""
    key = json.loads(t.baseline or "{}").get("key", "")
    after = key.endswith(":after") or ":after:" in key
    step = _RANK.get(t.kind, 9)
    if after:
        step = 4 if t.kind == "hand" else 5
    return (step, -(t.value or 0.0))


def clear_all(db: Session, project_id: int | None, how: str = "cleared") -> int:
    """Close the open tasks of one build (the saved project, or the unsaved one)."""
    n = 0
    q = select(MfgTask).where(MfgTask.status == "open", *scope(project_id))
    for t in db.scalars(q):
        t.status, t.done_at, t.done_how = "done", utcnow(), how
        n += 1
    return n


def adopt_unsaved(db: Session, project_id: int, name: str) -> None:
    """The unsaved build was saved: its tasks go with the new project."""
    for t in db.scalars(select(MfgTask).where(*scope(None))):
        t.project_id, t.project = project_id, name[:120]


def rename(db: Session, project_id: int, name: str) -> None:
    for t in db.scalars(select(MfgTask).where(*scope(project_id))):
        t.project = name[:120]


def sync_build(db: Session, res, data: dict, projects: list, buffered: dict, buffer_isk: float, moves: list[dict]) -> None:
    """Bring the tasks of the build on screen in step with its plan: what to buy (with the
    extra), the blueprint copies it is short of, every haul and every trade. Called by each
    page that shows the build, so the tasks are the same wherever you look."""
    from app.services import mfg, mfg_supply as supply
    proj = next((p for p in projects if p.id == data.get("project_id")), None)
    scope_ = (proj.id if proj else None, proj.name if proj else UNSAVED)
    prune(db)
    buy = [{"type_id": t, "name": res.names.get(t, str(t)), "qty": buffered[t]}
           for t, n in sorted(res.plan.buy.items(), key=lambda kv: res.names.get(kv[0], "")) if n > 0]
    bp_missing = [d for d in res.coverage if d["status"] not in ("original", "covered")]
    bp_names = mfg.names(db, {d["blueprint_type_id"] for d in bp_missing})
    bps = [{"type_id": d["blueprint_type_id"], "name": bp_names.get(d["blueprint_type_id"], str(d["blueprint_type_id"])),
            "qty": d["short_runs"]} for d in bp_missing]
    sync_plan_tasks(db, scope_, buy, res.material_cost + (buffer_isk or 0), bps)
    held_at: dict[int, dict[int, int]] = {}
    for (_w, site_id), d in supply.stock_by_site(db).items():
        acc = held_at.setdefault(site_id, {})
        for k, v in d.items():
            acc[k] = acc.get(k, 0) + v
    sync_move_tasks(db, scope_, [h for h in res.hauls if not h.get("suggest")], moves, held_at)
    db.flush()


def view(db: Session, data: dict, projects: list) -> dict:
    """The tasks a page shows: the build on screen's (another project's, or an emptied list's,
    stay out of sight) plus the corp-wide restock ones. {tasks_open (in the order they are
    done), tasks_done (latest ten), task_items, task_how}."""
    from sqlalchemy import and_, or_
    pid = next((p.id for p in projects if p.id == data.get("project_id")), None)
    tasks = list(db.scalars(select(MfgTask).where(or_(
        and_(*scope(pid)) if data.get("rows") else False, MfgTask.project == ""))
        .order_by(MfgTask.status.desc(), MfgTask.created_at.desc())))
    return {"tasks_open": sorted((t for t in tasks if t.status == "open"), key=rank),
            "tasks_done": [t for t in tasks if t.status == "done"][:10],
            "task_how": {t.id: json.loads(t.baseline or "{}").get("how", "") for t in tasks},
            "task_items": {t.id: json.loads(t.items or "[]") for t in tasks}}
