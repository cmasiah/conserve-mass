"""Discord alerts for things that need attention: skill queues, idle slots, PI extractors,
stockpiles under their minimum, undercut sell orders.

Each condition has a key. The first time it's true an alert is queued (the notifier sends
it, once); while it stays true nothing more is sent; once it clears, the key is forgotten
so the next time it happens alerts again. Kinds can be switched off on the Notifications
settings page like the others.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope, utcnow
from app.models import MarketBest, MarketOrder, PiColony, Setting
from app.services import pi
from app.services.notifier import enqueue

log = logging.getLogger(__name__)
STATE_KEY = "alerts:armed"
PI_WARN = pi.SOON                 # the same window the Planets page calls "ending"
PI_GATHER = timedelta(hours=1)   # a character due this soon after the window rides along in the same message


@dataclass
class Alert:
    key: str
    kind: str
    title: str
    body: str = ""
    path: str = "/"
    line: str | None = None
    group: str | None = None      # alerts of one group that fire together go out as ONE message
    early: bool = False           # not due yet: only ever sent riding along with a due alert of its group
    fires: tuple[str, ...] = ()   # several conditions in one alert: it is new while any of these is
    arms: tuple[str, ...] = ()    # ...and once sent, all of these count as told

    @property
    def new_on(self) -> tuple[str, ...]:
        return self.fires or (self.key,)

    @property
    def told(self) -> tuple[str, ...]:
        return self.arms or (self.key,)


def _fmt_left(td: timedelta) -> str:
    s = int(td.total_seconds())
    if s <= 0:
        return "now"
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


def skill_queue_alerts(db: Session, now) -> list[Alert]:
    from app.services.home import skill_queues
    out = []
    for r in skill_queues(db, now):
        ch = r["character"]
        if r["level"] in ("ok", "muted", "info"):
            continue
        path = f"/characters?tab=queues#q{ch.character_id}"
        if r["state"] == "Empty":
            out.append(Alert(f"queue:{ch.character_id}:empty", "skill_queue",
                             f"📚 {ch.name}: skill queue empty", "Nothing is training.", path,
                             f"{ch.name}: empty"))
        elif r["state"] == "Paused":
            out.append(Alert(f"queue:{ch.character_id}:paused", "skill_queue",
                             f"⏸️ {ch.name}: skill queue paused",
                             "Start it, or switch Alert off for this character.", path, f"{ch.name}: paused"))
        elif (r.get("heat") or {}).get("level") == "extreme":
            out.append(Alert(f"queue:{ch.character_id}:ending", "skill_queue",
                             f"📚 {ch.name}: skill queue {r['state'].lower()}", "", path,
                             f"{ch.name}: {r['state'].lower()}"))
    return out


def slot_alerts(db: Session) -> list[Alert]:
    from app.services import industry
    out = []
    for r in industry.character_overview(db):
        if not r.has_skills or not getattr(r.character, "track_slots", True):
            continue
        free = {c: r.free(c) for c in ("manufacturing", "reactions") if r.capacity.get(c)}
        idle = {c: n for c, n in free.items() if n > 0}
        if idle:
            text = ", ".join(f"{n} {c}" for c, n in idle.items())
            out.append(Alert(f"slots:{r.character.character_id}", "slots_idle",
                             f"🏭 {r.character.name}: {text} slot{'s' if sum(idle.values()) != 1 else ''} free",
                             "", "/industry", f"{r.character.name}: {text}"))
    return out


def pi_alerts(db: Session, now) -> list[Alert]:
    """One alert per character: how many of its planets have an extractor ending within 4 hours
    (or already stopped). Every program is its own condition, so a planet that stays stopped
    never keeps a later one quiet. A program that had already ended when the colony was last
    opened in game was left off on purpose, and is not counted. Programs that end up to an hour
    after the window are told along with it, and characters who only have such ones come back
    marked `early`, so the whole fleet's restart is one message, not one every check."""
    from app.models import Character
    names = {c.character_id: c.name for c in db.scalars(select(Character))}
    by_char: dict[int, list[tuple]] = {}
    for col in db.scalars(select(PiColony)):
        for end in {e for e in pi.programs_ending(col) if e - now <= PI_WARN + PI_GATHER}:
            by_char.setdefault(col.character_id, []).append((end, col.planet_id))
    out = []
    for cid, ends in by_char.items():
        ends.sort()
        who = names.get(cid, str(cid))
        due = [e for e in ends if e[0] - now <= PI_WARN]
        early = not due
        count = due or ends
        n = len({p for _e, p in count})
        stopped = len({p for e, p in count if e <= now})
        hours = int((PI_WARN + (PI_GATHER if early else timedelta(0))).total_seconds() // 3600)
        head = (f"{n} planet{'s' if n != 1 else ''} stopped" if stopped == n else
                f"{n} planet{'s' if n != 1 else ''} ending within {hours}h" + (f" ({stopped} already stopped)" if stopped else ""))

        def key(e) -> str:
            return f"pi:{cid}:{e[1]}:{e[0]:%Y%m%d%H%M}"
        # One line per character, never one per planet: the Planets page has the detail.
        out.append(Alert(key(count[0]), "pi_extractor", f"🪐 {who}: {head}", "", "/industry/pi", f"**{who}**: {head}",
                         group="pi", early=early, fires=tuple(key(e) for e in count), arms=tuple(key(e) for e in ends)))
    return out


def stock_alerts(db: Session) -> list[Alert]:
    from app.services import restock
    out = []
    for p in restock.plan(db):
        items = ", ".join(f"{i['name']} {i['have']:,}/{i['min']:,}" for i in p["items"][:6])
        more = len(p["items"]) - 6
        out.append(Alert(f"stock:{p['watch_id']}", "stock_low",
                         f"📦 {p['label']}: {len(p['items'])} item{'s' if len(p['items']) != 1 else ''} under minimum",
                         items + (f" and {more} more" if more > 0 else ""), "/industry/materials#restock",
                         f"{p['label']}: {len(p['items'])} under minimum"))
    return out


def cherry_alerts(db: Session) -> list[Alert]:
    from app.services import cherry
    out = []
    for p in cherry.low_parts(db):
        out.append(Alert(f"cherry:{p['type_id']}", "cherry_low",
                         f"🍒 {p['name']} low: {p['have']:,} of {p['min']:,}",
                         f"{p['category']} · Cherry Orchard", "/cherry",
                         f"{p['name']}: {p['have']:,}/{p['min']:,}"))
    return out


def fuel_alerts(db: Session) -> list[Alert]:
    """A jump freighter with fewer isotopes aboard than the limit set in the Command Center."""
    from app.services.hauling_v2 import fleet, fuel, pricing
    pilots = fleet.detect(db, pricing.load_settings(db))
    out = []
    for r in fuel.status(db, pilots)["pilots"] if pilots else []:
        if not r["low"]:
            continue
        spare = r["refuel"]
        where = (f"Nearest spare: {spare['units']:,} in {spare['system']} ({spare['owner']})." if spare
                 else "No spare isotopes of that kind in anyone's assets.")
        out.append(Alert(f"jffuel:{r['id']}", "jf_fuel_low",
                         f"⛽ {r['name']}: {r['units']:,} isotopes aboard",
                         f"About {r['ly_loaded']:.0f} LY loaded in the {r['hull']}. {where}", "/hauling-v2",
                         f"{r['name']}: {r['units']:,} isotopes"))
    return out


def undercut_alerts(db: Session) -> list[Alert]:
    from app.services.assets import type_names
    out = []
    orders = [o for o in db.scalars(select(MarketOrder).where(MarketOrder.is_buy.is_(False)))]
    names = type_names(db, {o.type_id for o in orders})
    for o in orders:
        b = db.get(MarketBest, (o.location_id, o.type_id))
        if b is None or b.best_sell is None or b.best_sell >= o.price:
            continue
        if str(o.order_id) in (b.sell_ids or "").split(","):
            continue
        name = names.get(o.type_id, f"Type {o.type_id}")
        out.append(Alert(f"undercut:{o.order_id}", "order_undercut",
                         f"💸 {name} undercut: {b.best_sell:,.2f} vs your {o.price:,.2f}",
                         f"{o.volume_remain:,} left on the order.", "/industry/market",
                         f"{name}: {b.best_sell:,.2f} < {o.price:,.2f}"))
    return out


GROUP_TITLES = {"pi": "🪐 PI extractors need a restart"}


def collect(db: Session, now) -> list[Alert]:
    out: list[Alert] = []
    for fn, args in ((skill_queue_alerts, (db, now)), (slot_alerts, (db,)), (pi_alerts, (db, now)),
                     (stock_alerts, (db,)), (cherry_alerts, (db,)), (fuel_alerts, (db,)),
                     (undercut_alerts, (db,))):
        try:
            out += fn(*args)
        except Exception:  # noqa: BLE001 — one broken check mustn't stop the others
            log.exception("Alert check %s failed", fn.__name__)
    return out


def queue_alerts(db: Session) -> int:
    now = utcnow()
    row = db.get(Setting, STATE_KEY)
    armed: dict[str, str] = json.loads(row.value) if row and row.value else {}
    alerts = list({a.key: a for a in collect(db, now)}.values())
    current = {k for a in alerts for k in a.told}
    base = get_settings().base_url
    sent = 0
    fresh = [(a.key, a) for a in alerts if any(k not in armed for k in a.new_on)]
    due_groups = {a.group for _k, a in fresh if a.group and not a.early}
    fresh = [(k, a) for k, a in fresh if not a.early or a.group in due_groups]     # early ones wait for a due one
    grouped: dict[str, list[Alert]] = {}
    for key, a in fresh:
        if a.group:
            grouped.setdefault(a.group, []).append(a)
            continue
        if enqueue(db, ref=f"{key}@{now.isoformat()}", kind=a.kind, title=a.title,
                   body=a.body, url=f"{base}{a.path}", line=a.line):
            sent += 1
    for group, items in grouped.items():
        # Everything new in a group is one message: its title, then a line for each.
        items.sort(key=lambda a: a.early)             # due first, riders after
        one = items[0]
        title, body = (one.title, one.body) if len(items) == 1 else (
            GROUP_TITLES.get(group, one.title), "\n".join(f"• {a.line or a.title}" for a in items))
        if enqueue(db, ref=f"{group}@{now.isoformat()}", kind=one.kind, title=title, body=body,
                   url=f"{base}{one.path}", line=one.line if len(items) == 1 else title):
            sent += 1
    for _key, a in fresh:
        for k in a.told:
            armed.setdefault(k, now.isoformat())
    for key in [k for k in armed if k not in current]:
        del armed[key]
    value = json.dumps(armed)
    if row is None:
        db.add(Setting(key=STATE_KEY, value=value))
    else:
        row.value = value
    return sent


def _run_sync() -> None:
    with session_scope() as db:
        queue_alerts(db)
        from app.services import reminders
        reminders.free_skillpoints(db, utcnow())
        db.commit()


async def run() -> None:
    """Off the event loop: the checks read a lot (Cherry Orchard works out every hull and part),
    and seconds of that on the loop stall the Discord bot's heartbeat and make it reconnect."""
    await asyncio.to_thread(_run_sync)
