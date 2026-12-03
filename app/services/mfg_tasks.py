"""Tasks for the build on screen: things still to get before it can start.

Haul tasks are made by hand (Hauls › Create haul tasks). The other two are kept by the app:
  shop  buy what the shopping list says
  bp    get the blueprint copies the plan needs
Each is one open task per build while something is missing, updated as the plan changes, and
finished by itself once nothing is missing. Clearing one by hand keeps it away until the list
of missing things changes."""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import MfgTask

AUTO = ("shop", "bp")


def _sig(items: list[dict]) -> str:
    return ",".join(str(i) for i in sorted(r["type_id"] for r in items))


def _sync_one(db: Session, kind: str, project: str, items: list[dict], title: str,
              value: float, to_label: str) -> None:
    rows = list(db.scalars(select(MfgTask).where(MfgTask.kind == kind, MfgTask.project == project)
                           .order_by(MfgTask.created_at.desc())))
    open_t = next((t for t in rows if t.status == "open"), None)
    if not items:
        if open_t:
            open_t.status, open_t.done_at, open_t.done_how = "done", utcnow(), "covered"
        return
    sig = _sig(items)
    if open_t:
        open_t.title, open_t.items, open_t.value = title[:200], json.dumps(items), value
        open_t.baseline = json.dumps({"sig": sig})
        return
    last = rows[0] if rows else None
    if last and last.done_how != "covered" and json.loads(last.baseline or "{}").get("sig") == sig:
        return                                    # cleared by hand and nothing new is missing
    db.add(MfgTask(kind=kind, title=title[:200], from_label="", to_label=to_label, items=json.dumps(items),
                   value=value, project=project[:120], created_at=utcnow(), baseline=json.dumps({"sig": sig})))


def sync_plan_tasks(db: Session, project: str, buy: list[dict], buy_isk: float,
                    blueprints: list[dict]) -> None:
    """buy: [{type_id, name, qty}] the shopping list; blueprints: [{type_id, name, qty}] copies still needed (runs)."""
    n = len(buy)
    _sync_one(db, "shop", project, buy, f"Buy {n} item type{'s' if n != 1 else ''} on the shopping list",
              buy_isk, "Materials")
    b = len(blueprints)
    _sync_one(db, "bp", project, blueprints, f"Get {b} blueprint{'s' if b != 1 else ''}: copies the plan needs",
              0.0, "Blueprints")


def clear_all(db: Session) -> int:
    n = 0
    for t in db.scalars(select(MfgTask).where(MfgTask.status == "open")):
        t.status, t.done_at, t.done_how = "done", utcnow(), "cleared"
        n += 1
    return n
