"""The Orchard: Cherry Orchard for corp mates. A shop-like page (catalog, cart, orders) on
its own port, signed in to with EVE SSO (no scopes), open only to the home corporation.

Roles: member (catalog, cart, own orders), officer (set by the admin; sees stock numbers).
Runs always round UP to whole blueprint copies (rules are in Cherry settings)."""
from __future__ import annotations

import asyncio
import base64
import math
import re
from datetime import timedelta
from urllib.parse import urlencode

import httpx
import jwt
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.esi import sso
from app.models import Character, OrchardMark, OrchardMember, OrchardOrder, OrchardOrderLine
from app.services import cherry

RULES_KEY = "orchard:rules"            # exceptions to the game's copy sizes: "keyword = step[, exact under N]" per line, first match wins
SHOW_STOCK_KEY = "orchard:show_stock"  # members see stock numbers (officers always do)
RECHECK = timedelta(hours=1)           # corp membership is confirmed again this often
MAX_RUNS = 100_000
MAX_LINES = 200
ORDER_LIMIT, ORDER_WINDOW = 10, timedelta(minutes=10)   # requests one member may place in that time

HULL, CAPS, MISC, ADV, STRUCT = "Hull", "Cap Components", "Miscellaneous", "Advanced Components", "Structures"
PRESETS = [HULL, CAPS, MISC, ADV, STRUCT]
PRESET_STEP = {HULL: 1, STRUCT: 1, CAPS: 40, ADV: 40, MISC: 1}
# Copy sizes come from the game: each blueprint's own runs per copy, read from the static data.
# The rules box is only for exceptions (copies you deliberately make smaller), so it starts empty.
DEFAULT_RULES = ""
# "words = runs per copy[, exact under N][, max N]". max N: the item is sold by single runs up to
# N, Max Run or not, and N is one whole copy (4 asked = four 1-run copies; 40 = one 40-run copy).
_RULE = re.compile(r"^\s*(.+?)\s*=\s*(\d+)\s*(?:,\s*exact\s+under\s+(\d+))?\s*(?:,\s*max\s+(\d+))?\s*$", re.I)


class OrchardError(Exception):
    pass


# ------------------------------------------------------------------ rounding

def rules_text(db: Session) -> str:
    return cherry._get(db, RULES_KEY, None) or DEFAULT_RULES


def save_rules(db: Session, text: str) -> None:
    lines = [ln.strip() for ln in (text or "").splitlines() if _RULE.match(ln)]
    cherry._put(db, RULES_KEY, "\n".join(lines) if lines else None)


def rules(db: Session) -> list[tuple[str, int, int, int]]:
    """[(keyword, step, exact_under, full)] in order; the first keyword found in a name decides."""
    out = []
    for ln in rules_text(db).splitlines():
        m = _RULE.match(ln)
        if m and int(m.group(2)) > 0:
            out.append((m.group(1).lower(), int(m.group(2)), int(m.group(3) or 0), int(m.group(4) or 0)))
    return out


def step_of(name: str, preset: str, rls: list[tuple[str, int, int, int]], game: int = 0) -> tuple[int, int, int]:
    """(copy size in runs, exact-under, full) for an item; full is a Max Run copy's size when an
    exception says "max N", else 0. Hulls and structures are single runs. An
    exception written on Orchard Users wins (never for advanced components: one word there
    would set ten products); otherwise it is `game`, the blueprint's own runs per copy; the
    group's usual size only when the game data has nothing."""
    if preset in (HULL, STRUCT):
        return 1, 0, 0
    if preset != ADV:
        low = name.lower()
        for word, step, exact, full in rls:
            if word in low:
                return step, exact, (full if full > step else 0)
    return (int(game), 0, 0) if game and game > 0 else (PRESET_STEP.get(preset, 1), 0, 0)


def copies_of(runs: int, step: int, exact_under: int = 0, full: int = 0) -> int:
    """How many blueprint copies that many runs is (stock is counted in copies, each good for
    `step` runs). An exact small ask is one short copy. With `full`, whole full-size copies
    first and the rest as `step`-run copies: 4 = 4, 40 = 1, 44 = 5."""
    if exact_under and runs < exact_under:
        return 1
    if full:
        return max(1, runs // full + int(math.ceil((runs % full) / step)))
    return max(1, int(math.ceil(runs / step)))


def round_up(n: int, step: int, exact_under: int = 0, full: int = 0) -> int:  # noqa: ARG001 (full: same shape as step_of)
    """Whole copies, never fewer runs than asked."""
    n = max(1, min(int(n), MAX_RUNS))
    if exact_under and n < exact_under:
        return n
    return int(math.ceil(n / step) * step)


# ------------------------------------------------------------------ the catalog

def show_stock(db: Session) -> bool:
    return bool(cherry._get(db, SHOW_STOCK_KEY, False))


def _preset(label: str) -> str:
    if label == cherry.COMPONENTS:
        return CAPS
    if label == cherry.T2_PROD:
        return ADV
    if label == cherry.STRUCTURES:
        return STRUCT
    return MISC


# ------------------------------------------------------------------ the order a list is filled in

HULLS = "Hulls"
FILL_ORDER = (HULLS, cherry.COMPONENTS, "FTLs", cherry.NEURO, "Triggers", cherry.STRUCTURES)


class ItemOrder:
    """Blueprints in the order you fill them in game: hulls, capital components, FTLs, neuros
    and genetics, triggers, structures, then any other category (by name), Other parts last;
    by name inside each. Built from the catalog once, then used for a whole page or message."""

    def __init__(self, db: Session):
        self.cat: dict[int, str] = {}
        for it in catalog(db):
            label = HULLS if it["preset"] == HULL else it["category"]
            self.cat[it["id"]] = label
            self.cat.setdefault(it["tile"], label)       # the hull itself, as well as its blueprint

    def label(self, type_id: int) -> str:
        return self.cat.get(type_id, cherry.OTHER)

    def key(self, type_id: int, name: str) -> tuple:
        lab = self.label(type_id)
        if lab in FILL_ORDER:
            return (FILL_ORDER.index(lab), "", name.lower())
        return (len(FILL_ORDER) + (lab == cherry.OTHER), lab.lower(), name.lower())

    def lines(self, lines) -> list:
        """An order's lines in fill order."""
        return sorted(lines, key=lambda ln: self.key(ln.type_id, ln.name))


def group_lines(order: ItemOrder, lines, label: str = "Items") -> list[str]:
    """Order lines as DM text: one "**Items:**" list in fill order (the categories sort it,
    unseen), "• **3×** Name · 30 runs", the copy count first and in bold."""
    out, used = [f"**{label}:**"], 0
    for ln in order.lines(lines):
        row = (f"• **{ln.copies:,}×** {ln.name} · {ln.runs:,} run{'s' if ln.runs != 1 else ''}"
               + (f" · **wants {ln.asked:,}**" if ln.asked != ln.runs else ""))
        if used + len(row) > 950:                        # a card field holds 1024 characters
            out.append("… and more (open the request)")
            break
        out.append(row)
        used += len(row) + 1
    return out


# ------------------------------------------------------------------ marked unavailable by hand

def marked(db: Session) -> dict[int, OrchardMark]:
    """{type: the mark} for everything marked unavailable right now (the latest mark wins)."""
    latest: dict[int, OrchardMark] = {}
    for m in db.scalars(select(OrchardMark).order_by(OrchardMark.at, OrchardMark.id)):
        latest[m.type_id] = m
    return {t: m for t, m in latest.items() if m.unavailable}


def mark(db: Session, type_id: int, unavailable: bool, by: str) -> OrchardMark:
    m = OrchardMark(type_id=int(type_id), unavailable=bool(unavailable), by_name=(by or "")[:100], at=utcnow())
    db.add(m)
    db.flush()
    return m


def mark_category(db: Session, cat: str, unavailable: bool, by: str) -> list[int]:
    """⊘ on a category title ("hull:Dreadnoughts", "part:Structures"): every blueprint in it
    unavailable, or available again. Only those that change get a mark; History keeps one line
    for the category. Returns the tile ids now in that state."""
    kind, _, label = cat.strip().partition(":")
    if kind == "hull":
        ids = [h["type_id"] for g in cherry.hull_groups(db) if g["label"] == label for h in g["hulls"]]
    elif kind == "part":
        ids = [p["type_id"] for g in cherry.part_groups(db) if g["label"] == label for p in g["rows"]]
    else:
        ids = []
    if not ids:
        raise ValueError("no such category")
    now_off, at, who = marked(db), utcnow(), (by or "")[:100]
    for t in ids:
        if (t in now_off) != bool(unavailable):
            db.add(OrchardMark(type_id=int(t), unavailable=bool(unavailable), by_name=who, at=at))
    db.flush()
    log = list(cherry._get(db, HIDDEN_LOG_KEY, []) or [])
    log.append({"at": at.isoformat(), "key": "markcat:" + cat.strip()[:100], "hidden": bool(unavailable), "by": who})
    cherry._put(db, HIDDEN_LOG_KEY, log[-HIDDEN_LOG_MAX:])
    return ids


def mark_log(db: Session, days: int = 92) -> list[dict]:
    """Every mark of the last three months, newest first, with the item's name."""
    from app.services.cherry import type_names
    rows = list(db.scalars(select(OrchardMark).where(OrchardMark.at >= utcnow() - timedelta(days=days))
                           .order_by(OrchardMark.at.desc(), OrchardMark.id.desc())))
    names = type_names(db, {r.type_id for r in rows})
    return [{"at": r.at, "type_id": r.type_id, "name": str(names.get(r.type_id, r.type_id)).replace(" Blueprint", ""),
             "unavailable": r.unavailable, "by": r.by_name} for r in rows]


# ------------------------------------------------------------------ what members see

HIDDEN_LOG_KEY, HIDDEN_LOG_MAX = "orchard:hidden_log", 400
HIDDEN_KEY = "orchard:hidden"    # {"cat:<hull|part>:<label>": bool, "t:<tile id>": bool} set with the eye


def hidden_choices(db: Session) -> dict:
    return dict(cherry._get(db, HIDDEN_KEY, {}) or {})


def cat_hidden(ov: dict, cat: str, advanced: bool = False) -> bool:
    """Is a whole category kept off the members' page? Your choice, else: Other parts (whatever
    happens to be in the containers) and the advanced hull classes start hidden."""
    v = ov.get("cat:" + cat)
    return bool(v) if v is not None else (advanced or cat == "part:" + cherry.OTHER)


def item_hidden(ov: dict, tile: int, advanced: bool = False) -> bool:
    """Is one blueprint kept off the members' page? Your choice, else the advanced hulls are."""
    v = ov.get(f"t:{tile}")
    return bool(v) if v is not None else bool(advanced)


def set_hidden(db: Session, key: str, hidden: bool, by: str = "") -> bool:
    """The eye on a category ("cat:hull:Dreadnoughts", "cat:part:Structures") or on one blueprint
    ("t:<id>"). Every click is kept for the History's Admin list, with who."""
    key = key.strip()[:120]
    if not re.match(r"^(cat:(hull|part):.{1,80}|t:\d{1,12})$", key):
        raise ValueError("bad key")
    ov = hidden_choices(db)
    ov[key] = bool(hidden)
    cherry._put(db, HIDDEN_KEY, ov)
    log = list(cherry._get(db, HIDDEN_LOG_KEY, []) or [])
    log.append({"at": utcnow().isoformat(), "key": key, "hidden": bool(hidden), "by": (by or "")[:100]})
    cherry._put(db, HIDDEN_LOG_KEY, log[-HIDDEN_LOG_MAX:])
    return bool(hidden)


def log_thresholds(db: Session, before: dict, after: dict, by: str) -> None:
    """A change to the color numbers, kept for History > Admin with who made it."""
    log = list(cherry._get(db, HIDDEN_LOG_KEY, []) or [])
    for k in ("parts", "hulls"):
        if before.get(k) != after.get(k):
            log.append({"at": utcnow().isoformat(), "key": "th:" + k, "hidden": False, "by": (by or "")[:100],
                        "was": before.get(k), "now": after.get(k)})
    cherry._put(db, HIDDEN_LOG_KEY, log[-HIDDEN_LOG_MAX:])


def admin_log(db: Session, days: int = 92) -> list[dict]:
    """What you and the officers did by hand, newest first: blueprints marked unavailable or
    available again, and categories or blueprints hidden from (or shown on) the members' page.
    [{at, name, action, off, by}]: off = it took something away from members."""
    from datetime import datetime
    from app.services.cherry import type_names
    cutoff = utcnow() - timedelta(days=days)
    eyes, ths = [], []
    for e in cherry._get(db, HIDDEN_LOG_KEY, []) or []:
        try:
            at = datetime.fromisoformat(e["at"])
        except (KeyError, TypeError, ValueError):
            continue
        if at >= cutoff:
            if str(e.get("key", "")).startswith("th:"):
                nums = lambda v: " / ".join(str(x) for x in v) if isinstance(v, list) else "?"    # noqa: E731
                ths.append({"at": at, "name": str(e["key"])[3:].capitalize() + " colors", "off": False, "neutral": True,
                            "by": str(e.get("by", "")), "action": f"{nums(e.get('was'))} → {nums(e.get('now'))}"})
                continue
            eyes.append((at, str(e.get("key", "")), bool(e.get("hidden")), str(e.get("by", ""))))
    # a whole category marked at once is one line, not one per blueprint
    bulk = [(at, hid, by) for at, key, hid, by in eyes if key.startswith("markcat:")]
    out = [{"at": m["at"], "name": m["name"], "action": "unavailable" if m["unavailable"] else "available again",
            "off": m["unavailable"], "by": m["by"]} for m in mark_log(db, days)
           if not any(abs((m["at"] - at).total_seconds()) < 1 and m["unavailable"] == hid and m["by"] == by for at, hid, by in bulk)]
    names = type_names(db, {int(k[2:]) for _a, k, _h, _b in eyes if k.startswith("t:")})
    for at, key, hid, by in eyes:
        if key.startswith("markcat:"):
            out.append({"at": at, "name": key.split(":", 2)[2] + " (category)", "action": "unavailable" if hid else "available again", "off": hid, "by": by})
            continue
        if key.startswith("t:"):
            name = str(names.get(int(key[2:]), key[2:])).replace(" Blueprint", "")
        else:
            name = key.split(":", 2)[2] + " (category)"
        out.append({"at": at, "name": name, "action": "hidden from members" if hid else "shown to members", "off": hid, "by": by})
    out += ths
    short = {"hidden from members": "hidden", "shown to members": "shown", "available again": "available"}
    for r in out:
        r["short"] = short.get(r["action"], r["action"])
    out.sort(key=lambda r: r["at"], reverse=True)
    return out


def visibility(db: Session, hulls: list[dict], groups: list[dict]) -> dict:
    """For the stock page's eyes: {cats: {"hull:Label" | "part:Label": hidden}, tiles: {tile id: hidden}}."""
    ov = hidden_choices(db)
    cats, items = {}, {}
    for g in hulls:
        cats["hull:" + g["label"]] = cat_hidden(ov, "hull:" + g["label"], g.get("advanced"))
        for h in g["hulls"]:
            items[h["type_id"]] = item_hidden(ov, h["type_id"], h.get("advanced"))
    for g in groups:
        cats["part:" + g["label"]] = cat_hidden(ov, "part:" + g["label"])
        for p in g["rows"]:
            items[p["type_id"]] = item_hidden(ov, p["type_id"])
    return {"cats": cats, "tiles": items}


def catalog(db: Session, shop: bool = False) -> list[dict]:
    """Every blueprint the Orchard lists: {id, name, icon, variant, preset, category, stock,
    available, step, exact}. id is the blueprint's type id.

    `shop`: as corp mates see and order it. Whatever is hidden with the eye is left out (by
    default the advanced hulls: faction, Lancer, Super, Titan, Jump Freighter; and Other parts),
    and what is unavailable goes to the end."""
    ov = hidden_choices(db) if shop else {}
    rls = rules(db)
    off = marked(db)
    out = []
    for g in cherry.hull_groups(db):
        if shop and cat_hidden(ov, "hull:" + g["label"], g.get("advanced")):
            continue
        for h in g["hulls"]:
            if shop and item_hidden(ov, h["type_id"], h.get("advanced")):
                continue
            out.append({"id": h["bp_id"], "name": h["name"], "icon": h["bp_id"], "variant": "bpc",
                        "preset": HULL, "category": g["label"], "stock": h["count"], "tile": h["type_id"],
                        "band": 0 if h.get("muted") or h.get("state") == "never" else h.get("band", 0)})
    for g in cherry.part_groups(db):
        if shop and cat_hidden(ov, "part:" + g["label"]):
            continue
        for p in g["rows"]:
            if shop and item_hidden(ov, p["type_id"]):
                continue
            out.append({"id": p["type_id"], "name": p["name"].replace(" Blueprint", ""), "icon": p["type_id"],
                        "variant": "bpc" if p["bp"] else "icon", "preset": _preset(g["label"]),
                        "category": g["label"], "stock": p["have"], "tile": p["type_id"],
                        "band": 0 if p.get("muted") else p.get("band", 0)})
    for it in out:
        m = off.get(it["tile"])
        it["marked"] = {"by": m.by_name, "at": m.at} if m else None
        it["available"] = it["stock"] > 0 and m is None
    # A copy holds what the game says it holds (40, 200, 400, ...), read from the static data
    # per blueprint, so nothing has to be kept up by hand.
    from app.models.manufacturing import SdeBlueprint
    sized = {it["id"] for it in out if it["preset"] not in (HULL, STRUCT)}
    cap = dict(db.execute(select(SdeBlueprint.blueprint_type_id, SdeBlueprint.max_runs)
                          .where(SdeBlueprint.blueprint_type_id.in_(sized))).all()) if sized else {}
    for it in out:
        it["step"], it["exact"], it["full"] = step_of(it["name"], it["preset"], rls, cap.get(it["id"]) or 0)
    if shop:
        out.sort(key=lambda it: not it["available"])           # stable: the list's own order within each half
    return out


def _norm(name: str) -> str:
    return " ".join(name.lower().replace(" blueprint", "").split())


def parse_bulk(db: Session, text: str) -> tuple[list[dict], list[str]]:
    """'Name<tab or spaces>Quantity' lines -> ([{id, name, asked, runs, available}], [lines not
    understood]). The same item on several lines adds up before rounding."""
    by_name = {_norm(it["name"]): it for it in catalog(db, shop=True)}
    asked: dict[int, int] = {}
    unknown = []
    for raw in (text or "").splitlines()[:MAX_LINES * 2]:
        ln = raw.strip()
        if not ln:
            continue
        m = re.match(r"^(.*?)[\s\t]+x?([\d,\.]+)\s*$", ln)
        it = by_name.get(_norm(m.group(1))) if m else None
        qty = int(re.sub(r"[^\d]", "", m.group(2)) or 0) if m else 0
        if it is None or qty <= 0:
            unknown.append(ln[:120])
            continue
        asked[it["id"]] = asked.get(it["id"], 0) + qty
    items = {it["id"]: it for it in by_name.values()}
    lines = []
    for i, n in asked.items():
        it = items[i]
        runs = round_up(n, it["step"], it["exact"])
        lines.append({"id": i, "name": it["name"], "asked": n, "available": it["available"], "runs": runs,
                      "copies": copies_of(runs, it["step"], it["exact"], it["full"])})
    return lines, unknown


# ------------------------------------------------------------------ orders

STATUSES = ("pending", "contracted", "delivered", "declined")


def place_order(db: Session, member: OrchardMember, wanted: list[dict], note: str = "",
                contract_to: str = "", contract_to_id: int | None = None) -> OrchardOrder:
    """wanted: [{id, runs}]. Rounded again here (never trust the page); unavailable or unknown
    items are refused."""
    since = utcnow() - ORDER_WINDOW
    recent = db.scalar(select(func.count()).select_from(OrchardOrder).where(
        OrchardOrder.character_id == member.character_id, OrchardOrder.created_at >= since)) or 0
    if recent >= ORDER_LIMIT:
        raise OrchardError("That's a lot of requests in a short time. Try again in a few minutes.")
    items = {it["id"]: it for it in catalog(db, shop=True)}
    total: dict[int, int] = {}
    for w in wanted[:MAX_LINES]:
        try:
            tid, n = int(w.get("id")), int(w.get("runs"))
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise OrchardError("That order couldn't be read.") from None
        if tid not in items or n <= 0:
            raise OrchardError("Something in the cart isn't in the catalog any more.")
        total[tid] = min(total.get(tid, 0) + n, MAX_RUNS)
    if not total:
        raise OrchardError("The cart is empty.")
    gone = [items[t]["name"] for t in total if not items[t]["available"]]
    if gone:
        raise OrchardError("Not available right now: " + ", ".join(gone[:5]))
    order = OrchardOrder(character_id=member.character_id, name=member.name, note=" ".join((note or "").split())[:300],
                         contract_to=" ".join((contract_to or "").split())[:100], contract_to_id=contract_to_id,
                         created_at=utcnow())
    for t, n in total.items():
        it = items[t]
        runs = round_up(n, it["step"], it["exact"])
        order.lines.append(OrchardOrderLine(type_id=t, name=it["name"], asked=n, runs=runs,
                                            copies=copies_of(runs, it["step"], it["exact"], it["full"])))
    db.add(order)
    db.flush()
    _notify(db, order)
    return order


def _notify(db: Session, order: OrchardOrder) -> None:
    from app.services.notifier import enqueue
    # What a copy holds against what they asked for: "wants 3" when they want fewer runs, so a
    # small copy (or three 1-run copies) can go instead of a full one.
    # The "Contract to" name (the character, or the alt corp they asked for) in its own code
    # block: Discord gives it a copy button, straight into the contract's "Contract to" box.
    to = order.contract_to or order.name
    body = [f"**From:** {order.name}", f"**Contract to:**\n```\n{to}\n```"]
    # One field per category, in the order you fill them in game; the copy count leads.
    body += group_lines(ItemOrder(db), order.lines)
    if order.note:
        body.append(f"**Note:** {order.note}")
    lines = order.lines
    enqueue(db, ref=f"orchard:{order.id}", kind="orchard_order", title="🍒 Blueprint request",
            body="\n".join(body), url=f"{get_settings().base_url}/cherry#requests",
            line=f"{order.name}: {len(lines)} blueprint{'s' if len(lines) != 1 else ''}",
            author_id=order.character_id, type_id=order.lines[0].type_id if order.lines else None)


def orders_of(db: Session, character_id: int, limit: int = 50) -> list[OrchardOrder]:
    return list(db.scalars(select(OrchardOrder).where(OrchardOrder.character_id == character_id)
                           .order_by(OrchardOrder.created_at.desc()).limit(limit)))


def requests(db: Session, limit: int = 1000) -> list[OrchardOrder]:
    """For the admin: pending first, then contracted, then the newest of the rest."""
    rows = list(db.scalars(select(OrchardOrder).order_by(OrchardOrder.created_at.desc()).limit(limit)))
    order = {"pending": 0, "contracted": 1}
    return sorted(rows, key=lambda o: order.get(o.status, 2))


def history(db: Session, character_id: int, status: str = "") -> list[OrchardOrder]:
    q = select(OrchardOrder).where(OrchardOrder.character_id == character_id, OrchardOrder.member_hidden.is_(False))
    if status in STATUSES:
        q = q.where(OrchardOrder.status == status)
    return list(db.scalars(q.order_by(OrchardOrder.created_at.desc()).limit(200)))


def hide_orders(db: Session, character_id: int, ids: list[int]) -> int:
    """Take orders off a member's own history. Only theirs, and only ones already settled
    (delivered or declined): a pending order stays where they can follow it. You keep them all."""
    rows = list(db.scalars(select(OrchardOrder).where(OrchardOrder.character_id == character_id,
                                                      OrchardOrder.id.in_([int(i) for i in ids][:500]))))
    n = 0
    for o in rows:
        if o.status in ("delivered", "declined") and not o.member_hidden:
            o.member_hidden = True
            n += 1
    db.flush()
    return n


def counts_of(db: Session, character_id: int) -> dict[str, int]:
    from sqlalchemy import func
    rows = db.execute(select(OrchardOrder.status, func.count(OrchardOrder.id))
                      .where(OrchardOrder.character_id == character_id, OrchardOrder.member_hidden.is_(False))
                      .group_by(OrchardOrder.status))
    return {s: int(n) for s, n in rows}


def pending_count(db: Session) -> int:
    from sqlalchemy import func
    return int(db.scalar(select(func.count(OrchardOrder.id)).where(OrchardOrder.status == "pending")) or 0)


def auto_fill(db: Session) -> int:
    """Follow orders by the tracked Cherry character's contracts. A pending order becomes
    contracted when he puts up a contract, made after the order, to the person who ordered
    (or the corporation they asked for), holding exactly the copies asked for (the same
    blueprints, the same number of each; ESI doesn't say a copy's runs). It becomes delivered
    when that contract is accepted, and goes back to pending if it's cancelled or expires.
    One contract answers one order. Returns how many orders changed."""
    from app.models import CherryContract
    from app.services.cherry_contracts import COUNTED, _n
    n = 0
    for o in db.scalars(select(OrchardOrder).where(OrchardOrder.status == "contracted",
                                                   OrchardOrder.contract_id.is_not(None))):
        c = db.get(CherryContract, o.contract_id)
        if c is None:
            continue
        if c.status in ("finished", "finished_issuer", "finished_contractor"):
            o.status, o.decided_at = "delivered", utcnow()
            n += 1
        elif c.status not in COUNTED:                     # cancelled, expired, rejected: not sent after all
            o.status, o.contract_id, o.decided_at = "pending", None, None
            n += 1
    pending = list(db.scalars(select(OrchardOrder).where(OrchardOrder.status == "pending")
                              .order_by(OrchardOrder.created_at)))
    if not pending:
        return n
    used = set(db.scalars(select(OrchardOrder.contract_id).where(OrchardOrder.contract_id.is_not(None))))
    contracts = [c for c in db.scalars(select(CherryContract).where(CherryContract.status.in_(COUNTED)))
                 if c.contract_id not in used and c.assignee_id]
    for o in pending:
        want: dict[int, int] = {}
        asked: dict[int, int] = {}
        for ln in o.lines:
            want[ln.type_id] = want.get(ln.type_id, 0) + ln.copies
            asked[ln.type_id] = asked.get(ln.type_id, 0) + ln.asked
        to = {o.character_id, o.contract_to_id} - {None, 0}
        for c in contracts:
            if c.contract_id in used or c.assignee_id not in to or _n(c.date_issued) < _n(o.created_at):
                continue
            got: dict[int, int] = {}
            for i in c.items:
                got[i.type_id] = got.get(i.type_id, 0) + i.quantity
            # Whole copies as rounded, or one 1-run copy per run asked ("wants 3": three 1-run copies)
            if set(got) == set(want) and all(got[t] in (want[t], asked[t]) for t in want):
                done = c.status in ("finished", "finished_issuer", "finished_contractor")
                o.status, o.decided_at, o.contract_id = ("delivered" if done else "contracted"), utcnow(), c.contract_id
                used.add(c.contract_id)
                n += 1
                break
    return n


def decide(db: Session, order_id: int, status: str, reply: str = "") -> OrchardOrder | None:
    order = db.get(OrchardOrder, order_id)
    if order is None or status not in STATUSES:
        return None
    if status == "pending":
        order.contract_id = None
    order.status = status
    order.reply = " ".join((reply or "").split())[:300]
    order.decided_at = None if status == "pending" else utcnow()
    return order


# ------------------------------------------------------------------ members and roles

def members(db: Session) -> list[OrchardMember]:
    return list(db.scalars(select(OrchardMember).order_by(OrchardMember.role.desc(), OrchardMember.name)))


def set_role(db: Session, character_id: int, role: str) -> None:
    m = db.get(OrchardMember, character_id)
    if m is not None and role in ("member", "officer"):
        m.role = role


def remove_member(db: Session, character_id: int) -> None:
    m = db.get(OrchardMember, character_id)
    if m is not None:
        db.delete(m)


def role_of(db: Session, m: OrchardMember) -> str:
    """admin (an admin character of the app itself), officer or member."""
    ch = db.get(Character, m.character_id)
    return "admin" if ch is not None and ch.is_admin else m.role


def can(db: Session, m: OrchardMember, what: str) -> bool:
    """One place for who may do what, so a permission can move between roles later."""
    role = role_of(db, m)
    if what == "officer":
        return role in ("officer", "admin")
    if what == "stock":
        return role in ("officer", "admin") or show_stock(db)
    return role in ("officer", "admin")


CORP_KEY = "orchard:corp"              # {"id", "name"}: the corporation whose members may sign in
TOURED_KEY = "orchard:toured"          # {tour: [character ids]} who finished or skipped that Getting started tour
TOURS = ("shop", "stock")
CLOSED_KEY = "orchard:closed"          # true: the corp mates' page shows "Closed" to everyone
REMINDED_KEY = "orchard:reminded"      # {character id: "YYYY-MM"}: the month each member last acknowledged the copying reminder


def _tours(db: Session) -> dict:
    got = cherry._get(db, TOURED_KEY, {}) or {}
    return dict(got) if isinstance(got, dict) else {}


def toured(db: Session, character_id: int, tour: str = "shop") -> bool:
    return character_id in set(_tours(db).get(tour) or [])


def set_toured(db: Session, character_id: int, tour: str = "shop") -> None:
    if tour not in TOURS:
        return
    seen = _tours(db)
    if character_id not in (seen.get(tour) or []):
        seen[tour] = list(seen.get(tour) or []) + [character_id]
        cherry._put(db, TOURED_KEY, seen)


def closed(db: Session) -> bool:
    return bool(cherry._get(db, CLOSED_KEY, False))


CLOSED_CACHE_S = 5
_closed_seen: list = [0.0, False]       # [when read, value]: every request (each picture too) asks


def closed_cached() -> bool:
    """closed(), read from the database at most every few seconds."""
    import time
    if time.monotonic() - _closed_seen[0] > CLOSED_CACHE_S:
        from app.db import session_scope
        with session_scope() as db:
            _closed_seen[:] = [time.monotonic(), closed(db)]
    return _closed_seen[1]


def forget_closed() -> None:
    _closed_seen[0] = 0.0


def set_closed(db: Session, on: bool) -> None:
    cherry._put(db, CLOSED_KEY, bool(on))
    db.flush()
    _closed_seen[:] = [__import__("time").monotonic(), bool(on)]


def corp(db: Session) -> tuple[int | None, str]:
    """(id, name) of the corporation whose members may sign in: the one chosen in Cherry
    settings, else the corporation of the character whose contracts Cherry tracks (the one
    holding the blueprints). Never the app's own home corporation by default."""
    saved = cherry._get(db, CORP_KEY, None)
    if saved and saved.get("id"):
        return int(saved["id"]), str(saved.get("name") or "")
    from app.models import EntityName
    from app.services.cherry_contracts import tracked
    ch = tracked(db)
    if ch is None or not ch.corporation_id:
        return None, ""
    ent = db.get(EntityName, ch.corporation_id)
    return ch.corporation_id, (ent.name if ent and ent.name else "")


def home_corp_id(db: Session) -> int | None:
    return corp(db)[0]


async def set_corp(db: Session, name: str) -> str | None:
    """Choose the corporation by its exact name (looked up with EVE). '' = back to the default.
    Returns an error to show, or None."""
    from app.esi import client as esi
    name = " ".join((name or "").split())
    cur = corp(db)
    if not name:
        cherry._put(db, CORP_KEY, None)
        return None
    if name.lower() == cur[1].lower():
        return None
    try:
        found = await esi.post("/universe/ids", [name])
    except Exception as e:  # noqa: BLE001
        return f"Couldn't look up that corporation: {e}"
    hit = next(iter((found or {}).get("corporations") or []), None)
    if not hit:
        return f"No corporation is called exactly “{name}”."
    cherry._put(db, CORP_KEY, {"id": int(hit["id"]), "name": hit["name"]})
    return None


async def contract_to_id(name: str) -> int | None:
    """Who a "Contract to" name is (EVE's exact-name lookup): a corporation or a character.
    0 when EVE answered that nobody is called that; None when it could not be asked."""
    from app.esi import client as esi
    name = " ".join((name or "").split())
    if not name:
        return None
    try:
        found = await esi.post("/universe/ids", [name])
    except Exception:  # noqa: BLE001 — not checked: settle_names asks again
        return None
    for kind in ("corporations", "characters"):
        hit = next(iter((found or {}).get(kind) or []), None)
        if hit:
            return int(hit["id"])
    return 0


async def settle_names() -> int:
    """Look up the "Contract to" names of waiting orders that were never checked. Run with the
    contract sync; a name is asked about until EVE has answered once. Returns how many it settled."""
    from app.db import session_scope
    with session_scope() as db:
        names = sorted(set(db.scalars(select(OrchardOrder.contract_to).where(
            OrchardOrder.status == "pending", OrchardOrder.contract_to != "", OrchardOrder.contract_to_id.is_(None)))))
    found = {n: await contract_to_id(n) for n in names[:20]}
    n = 0
    with session_scope() as db:
        for o in db.scalars(select(OrchardOrder).where(OrchardOrder.contract_to.in_([k for k, v in found.items() if v is not None]),
                                                       OrchardOrder.contract_to_id.is_(None))):
            o.contract_to_id = found[o.contract_to]
            n += 1
    return n


async def corp_now(character_id: int) -> int | None:
    """The corporation the character is in right now (public ESI)."""
    from app.esi import client as esi
    try:
        aff = await esi.post("/characters/affiliation", [character_id])
        return int(aff[0]["corporation_id"]) if aff else None
    except Exception:  # noqa: BLE001 — ESI down: the caller decides
        return None


def remember(db: Session, character_id: int, name: str, corp_id: int) -> OrchardMember:
    m = db.get(OrchardMember, character_id)
    if m is None:
        m = OrchardMember(character_id=character_id, name=name, role="member", first_seen=utcnow())
        db.add(m)
    m.name, m.corporation_id = name or m.name, corp_id
    m.last_seen = m.checked_at = utcnow()
    db.flush()
    return m


# ------------------------------------------------------------------ EVE sign-in (no scopes)

def callback_url() -> str:
    return f"{get_settings().orchard_root}/auth/callback"


def authorize_url(state: str) -> str:
    s = get_settings()
    return f"{sso.AUTHORIZE_URL}?" + urlencode({"response_type": "code", "redirect_uri": callback_url(),
                                                "client_id": s.orchard_client_id, "scope": "", "state": state})


def _claims(access_token: str) -> dict:
    try:
        return sso.claims_of(access_token, get_settings().orchard_client_id)
    except sso.SSOError as e:
        raise OrchardError(str(e)) from e


async def who_signed_in(code: str) -> tuple[int, str]:
    """(character id, name) for a sign-in code. The token is read once and thrown away."""
    s = get_settings()
    basic = "Basic " + base64.b64encode(f"{s.orchard_client_id}:{s.orchard_client_secret}".encode()).decode()
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(sso.TOKEN_URL, data={"grant_type": "authorization_code", "code": code},
                                 headers={"Authorization": basic, "User-Agent": s.user_agent,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    if resp.status_code != 200:
        raise OrchardError(f"EVE sign-in failed ({resp.status_code})")
    try:
        claims = await asyncio.to_thread(_claims, resp.json()["access_token"])
        return int(str(claims["sub"]).split(":")[-1]), str(claims.get("name") or "")
    except (jwt.PyJWTError, KeyError, ValueError) as e:
        raise OrchardError("EVE sign-in could not be verified") from e


# ---------------------------------------------------------------- copying: the monthly reminder, and who copies

def reminder_due(db: Session, character_id: int, now=None) -> bool:
    """Whether this member has yet to acknowledge the copying reminder this calendar month."""
    seen = cherry._get(db, REMINDED_KEY, {}) or {}
    return seen.get(str(character_id)) != (now or utcnow()).strftime("%Y-%m")


def set_reminded(db: Session, character_id: int, now=None) -> None:
    seen = dict(cherry._get(db, REMINDED_KEY, {}) or {})
    seen[str(character_id)] = (now or utcnow()).strftime("%Y-%m")
    cherry._put(db, REMINDED_KEY, seen)


# The hulls the reminder's picture is drawn from: the common T1 capitals, supercarriers and titans.
REMINDER_HULLS = ("Archon", "Thanatos", "Chimera", "Nidhoggur", "Revelation", "Moros", "Phoenix", "Naglfar",
                  "Apostle", "Ninazu", "Minokawa", "Lif", "Aeon", "Nyx", "Wyvern", "Hel",
                  "Avatar", "Erebus", "Leviathan", "Ragnarok")


def reminder_hulls(db: Session) -> list[dict]:
    """[{id, name}]: the blueprint type of each reminder hull the game data knows, for its
    original and copy pictures (the page picks among them at random)."""
    from app.models.manufacturing import SdeType
    want = {f"{h} Blueprint": h for h in REMINDER_HULLS}
    got = {t.name: t.type_id for t in db.scalars(select(SdeType).where(SdeType.name.in_(list(want))))}
    return [{"id": got[n], "name": h} for n, h in want.items() if n in got]


COPIER_DAYS = (30, 90, 0)              # the periods the Copiers view offers; 0 = everything kept


def copiers(db: Session, days: int = 30, now=None) -> list[dict]:
    """Who copies for the blueprint holders' corporation and who asks, per character:
    [{id, name, jobs, made, orders, asked, balance, last}] with made = copies their copying
    jobs made (started in the period), asked = copies they requested on the Orchard page
    (declined orders left out) and balance = made - asked; the biggest takers first. Jobs come
    from the corporation's copy jobs (Corporations: "copy jobs") and from jobs of linked
    characters in that corporation. A character is one pilot here: alts are not joined."""
    from app.models import CherryCopyLog, EntityName, JobHistory
    since = (now or utcnow()) - timedelta(days=days) if days else None
    corp_id = corp(db)[0]
    rows: dict[int, dict] = {}

    def row(cid: int) -> dict:
        return rows.setdefault(cid, {"id": cid, "name": "", "jobs": 0, "made": 0, "orders": 0, "asked": 0, "last": None})
    q = select(CherryCopyLog)
    if corp_id:
        q = q.where(CherryCopyLog.corporation_id == corp_id)
    if since:
        q = q.where(CherryCopyLog.start_date >= since)
    seen: set[int] = set()
    for j in db.scalars(q):
        seen.add(j.job_id)
        r = row(j.installer_id)
        r["jobs"] += 1
        r["made"] += j.runs or 0
        r["last"] = max(r["last"], j.start_date) if r["last"] else j.start_date
    # jobs the app read some other way (a linked character's own, a tracked corporation's)
    h = select(JobHistory).where(JobHistory.activity_id == 5, JobHistory.status.notin_(("cancelled", "reverted")))
    if since:
        h = h.where(JobHistory.start_date >= since)
    mates = {c.character_id for c in db.scalars(select(Character).where(Character.corporation_id == corp_id))} if corp_id else None
    for j in db.scalars(h):
        if j.job_id in seen:
            continue
        if corp_id and not ((j.owner_type == "corporation" and j.owner_id == corp_id) or j.installer_id in mates):
            continue
        r = row(j.installer_id)
        r["jobs"] += 1
        r["made"] += j.runs or 0
        r["last"] = max(r["last"], j.start_date) if r["last"] else j.start_date
    o = (select(OrchardOrder.character_id, func.max(OrchardOrder.name), func.count(func.distinct(OrchardOrder.id)),
                func.coalesce(func.sum(OrchardOrderLine.copies), 0))
         .join(OrchardOrderLine, OrchardOrderLine.order_id == OrchardOrder.id)
         .where(OrchardOrder.status != "declined").group_by(OrchardOrder.character_id))
    if since:
        o = o.where(OrchardOrder.created_at >= since)
    for cid, name, n, copies in db.execute(o):
        r = row(cid)
        r["name"], r["orders"], r["asked"] = name or "", int(n), int(copies or 0)
    if rows:
        known = {e.entity_id: e.name for e in db.scalars(select(EntityName).where(EntityName.entity_id.in_(list(rows))))}
        known.update({m.character_id: m.name for m in db.scalars(select(OrchardMember).where(OrchardMember.character_id.in_(list(rows))))})
        for cid, r in rows.items():
            r["name"] = known.get(cid) or r["name"] or f"#{cid}"
            r["balance"] = r["made"] - r["asked"]
    return sorted(rows.values(), key=lambda r: (r["balance"], -r["asked"], r["name"].lower()))
