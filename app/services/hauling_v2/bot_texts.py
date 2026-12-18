"""Everything the bot says that isn't a channel message: its replies when it won't quote, and the
private messages it sends customers. Each has built-in wording, a few {variables} of its own and
an edit you make on the Discord page (Messages). A blank edit goes back to the built-in.

Replies saved before this module (customers.REPLIES_KEY, customers.BLOCK_MESSAGE_KEY) are read
as edits until the text is saved here, so nothing you wrote is lost.

Filling in: {name} takes the variable's value; {{ and }} are literal braces. In a message of
several lines, a line whose variables are all empty is dropped (a courier sent with no
collateral has no Collateral line); spaces left by an empty variable inside a line are tidied.

The delivery DMs are cards: a title, a header (the route, by default), rows of fields
(Volume, Reward, Collateral; Time to complete, Completed by; the customer's stats to date),
each row switchable, and a sign-off at the bottom. {quip} in the sign-off is one of the haul
phrases (written on the page too), the same one for the same delivery.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

KEY = "hv2:bot_texts"               # {key: {"title", "body", "signoff", "off": [row keys]}}: your edits only
QUIPS_KEY = "hv2:bot_quips"         # [str]: the haul phrases; absent = the built-in ones
REPLY, DM = "reply", "dm"
REPLY_LIMIT, DM_LIMIT, TITLE_LIMIT = 1000, 2000, 256
DM_FOOTER = "-# Switch these off with /alerts."   # always added: the way out of these messages


@dataclass(frozen=True)
class Text:
    group: str
    label: str
    used: str                                   # when the bot says it, in a line
    body: str                                   # built-in wording
    title: str = ""                             # DMs: the card's title
    vars: dict = field(default_factory=dict)    # {name: (what it is, sample value)}
    signoff: str = ""                           # DMs: the text under the card's fields
    rows: tuple = ()                            # DMs: the card's field rows you can switch off: ((key, label), ...)

    @property
    def kind(self) -> str:
        return DM if self.title else REPLY

    @property
    def limit(self) -> int:
        return DM_LIMIT if self.title else REPLY_LIMIT


TEXTS: dict[str, Text] = {
    # ------------------------------------------------------------ private messages to customers
    "dm_courier": Text("Direct messages", "Courier delivered", "A courier contracted to the corp is completed",
                       "### {route}", title="📦 Contract complete",
                       signoff="{quip}\n\nThanks for entrusting **Conserve Mass** with your hauling needs. o7",
                       rows=(("time", "Time to complete · Completed by"), ("stats", "Your stats to date")),
                       vars={"route": ("Pickup → drop", "Jita IV - Moon 4 - Caldari Navy Assembly Plant → AC2E-3 - Party Hub"),
                             "customer": ("Who sent it", "Gotime Industries"), "volume": ("Its volume", "69,107 m³"),
                             "reward": ("What it paid", "39.00M ISK"), "collateral": ("Its collateral, if any", "5.90B ISK"),
                             "time": ("Issued to completed", "19h 8m"), "pilot": ("Who flew it", "Boss"),
                             "quip": ("One of the haul phrases", QUIP_SAMPLE := "Mass was neither created nor destroyed. Just moved.")}),
    "dm_bulk": Text("Direct messages", "Bulk job delivered", "Every item of a bulk job is contracted back and accepted",
                    "### {route}", title="📦 Bulk job complete",
                    signoff="{quip}\n\nThanks for entrusting **Conserve Mass** with your hauling needs. o7",
                    rows=(("time", "Time to complete · Completed by"), ("stats", "Your stats to date")),
                    vars={"route": ("Pickups → where it went", "3 pickups → C-N4OD"), "customer": ("Who asked for it", "Gotime Industries"),
                          "job": ("The job's code", "V7QF-X8AU"), "volume": ("Its volume", "1,575,000 m³"),
                          "contracts": ("Contracts in it", "12"), "time": ("First contract to the last return", "3d 4h"),
                          "pilot": ("Who flew it", "Boss"), "quip": ("One of the haul phrases", QUIP_SAMPLE)}),
    "dm_pickup": Text("Direct messages", "Picked up (they opt in)", "We accept their courier, or collect the first of a bulk job's contracts; only customers who switched these on",
                      "### {route}", title="🚚 Picked up",
                      signoff="[Follow it on the site]({track})",
                      vars={"route": ("Pickup → drop, or pickups → where it goes", "4-EP12 → C-N4OD"),
                            "customer": ("Who sent it", "Gotime Industries"), "volume": ("Its volume", "250,000 m³"),
                            "reward": ("What it pays", "40.00M ISK"), "collateral": ("Its collateral, if any", "1.50B ISK"),
                            "job": ("A bulk job's code", ""), "pilot": ("Who picked it up", "Boss"),
                            "track": ("Their order on the hauling site", "https://haul.example/order/c123")}),
    # ------------------------------------------------------------ replies instead of a quote
    "orders_paused": Text("Bot replies", "Not taking orders", "Anyone asks for a quote while orders are Paused",
                          "We're not taking orders right now. {note} {back_on}",
                          vars={"note": ("Your Service status note", "Back after downtime."),
                                "back_on": ("\"Back 3 January.\" when a back-on date is set", "Back 3 January.")}),
    "unlinked": Text("Bot replies", "Not logged in", "Someone asks before /login",
                     "Log in with your EVE character first using /login, then ask again."),
    "paused": Text("Bot replies", "Login turned off", "Someone new asks while new logins are off",
                   "We're not taking on new customers right now."),
    "outside": Text("Bot replies", "Not in an alliance served", "Their character is outside the alliances you serve",
                    "This service is for alliance members."),
    "corps": Text("Bot replies", "Not in a corporation served", "You serve corporations only and theirs isn't one",
                  "This service is for corporation members right now."),
    "closed": Text("Bot replies", "Quotes closed", "Public quotes are off and they aren't you",
                   "Not authorized."),
    "blocked": Text("Bot replies", "Blocked", "You blocked their quotes (unless you wrote them their own message)",
                    "Quotes aren't available for this account."),
    "jammed": Text("Bot replies", "Jammed system", "The pickup or drop is under a cyno jammer or an incursion",
                   "No cyno can be lit in {system} right now ({why}), so we can't pick up or deliver there. "
                   "Pick another system, or ask again once it clears.",
                   vars={"system": ("The system", "Y-2ANO"), "why": ("Jammer or incursion", "incursion")}),
}
GROUPS = ("Direct messages", "Bot replies")

# The haul phrases: one is picked for each delivery's sign-off ({quip}). Written for Conserve
# Mass (conservation of mass, jump freight, Fountain); yours replace them once saved.
QUIPS = (
    "Mass was neither created nor destroyed. Just moved.",
    "Conservation of mass: everything you sent, delivered. Physics approves.",
    "Your cargo arrived with exactly as much mass as it left with. We checked.",
    "Mass in, mass out. The universe balances.",
    "Not a single kilogram lost in transit, as the name promises.",
    "Fuel burned, isotopes mourned, cargo delivered.",
    "Jump fatigue is temporary. Delivered cargo is forever.",
    "Hauled with care and only a mild case of jump fatigue.",
    "Our jump freighter thanks you for the cardio.",
    "Somewhere a cyno alt is staring at a timer. You're welcome.",
    "From hangar to hangar without meeting a single gate camp.",
    "No gate camps were harmed in the making of this delivery.",
    "Cyno lit, hold emptied, pilot asleep.",
    "Your cargo has landed. Please collect it before it unionises.",
    "Another hold emptied, another happy customer. Fountain keeps turning.",
    "Delivered faster than local can type o7.",
    "Your stuff took the scenic route through hyperspace. It's fine. It's all fine.",
    "Freight delivered. Isotopes not refundable. Smiles free.",
    "Light-years crossed, mass conserved, contract closed.",
    "Bridged, jumped, docked, done.",
)
VAR = re.compile(r"\{\{|\}\}|\{([a-z_]+)\}")


def quips(db: Session) -> list[str]:
    from app.services.jump import _get_json
    got = _get_json(db, QUIPS_KEY, None)
    return [str(q) for q in got if str(q).strip()] if isinstance(got, list) and got else list(QUIPS)


def quips_edited(db: Session) -> bool:
    return quips(db) != list(QUIPS)


def save_quips(db: Session, text: str) -> int:
    """One phrase per line; blank (or the built-in list) goes back to the built-in ones."""
    from app.services.jump import _set_json
    lines = [x.strip()[:300] for x in (text or "").replace("\r\n", "\n").split("\n") if x.strip()][:200]
    _set_json(db, QUIPS_KEY, lines if lines and lines != list(QUIPS) else None)
    return len(lines)


def quip(db: Session, seed: str) -> str:
    """The phrase for one delivery: the same one every time for the same delivery."""
    q = quips(db)
    return random.Random(seed).choice(q) if q else ""


def _store(db: Session) -> dict:
    from app.services.jump import _get_json
    return dict(_get_json(db, KEY, {}) or {})


def _legacy(db: Session, key: str) -> str:
    """An edit saved by the old Bot replies form (Customers tab), if any."""
    from app.services.hauling_v2 import customers
    if key == "blocked":
        return str(customers._json(db, customers.BLOCK_MESSAGE_KEY, "") or "")
    return str((customers._json(db, customers.REPLIES_KEY, {}) or {}).get(key) or "")


def edit_of(db: Session, key: str) -> dict:
    """Your edit ({"title", "body", "signoff", "off"}, blank = built-in)."""
    got = _store(db).get(key) or {}
    body = str(got.get("body") or "") or (_legacy(db, key) if not TEXTS[key].title else "")
    return {"title": str(got.get("title") or ""), "body": body, "signoff": str(got.get("signoff") or ""),
            "off": [str(x) for x in (got.get("off") or [])]}


def current(db: Session, key: str) -> dict:
    """What the bot uses: your edit, else the built-in. `rows`: the switchable field rows that are on."""
    t, e = TEXTS[key], edit_of(db, key)
    return {"title": e["title"] or t.title, "body": e["body"] or t.body, "signoff": e["signoff"] or t.signoff,
            "rows": [k for k, _label in t.rows if k not in e["off"]]}


def is_edited(db: Session, key: str) -> bool:
    e, t = edit_of(db, key), TEXTS[key]
    return bool((e["body"] and e["body"] != t.body) or (e["title"] and e["title"] != t.title)
                or (e["signoff"] and e["signoff"] != t.signoff) or e["off"])


def save(db: Session, key: str, body: str, title: str = "", signoff: str = "", rows: list[str] | None = None) -> None:
    """Save an edit; the built-in wording (or a blank) clears it. `rows`: the field rows to show
    (None leaves them as they were)."""
    from app.services.hauling_v2 import customers
    from app.services.jump import _set_json
    t = TEXTS[key]
    body = (body or "").replace("\r\n", "\n").strip()[:t.limit]
    title = (title or "").strip()[:TITLE_LIMIT]
    signoff = (signoff or "").replace("\r\n", "\n").strip()[:1000]
    store = _store(db)
    off = [k for k, _l in t.rows if rows is not None and k not in rows] if rows is not None else list((store.get(key) or {}).get("off") or [])
    row = {k: v for k, v in (("body", body if body != t.body else ""), ("title", title if title != t.title else ""),
                             ("signoff", signoff if signoff != t.signoff else ""), ("off", off)) if v}
    if row:
        store[key] = row
    else:
        store.pop(key, None)
    _set_json(db, KEY, store)
    # the old store no longer speaks for this text
    if key == "blocked":
        _set_json(db, customers.BLOCK_MESSAGE_KEY, "")
    else:
        old = dict(customers._json(db, customers.REPLIES_KEY, {}) or {})
        if old.pop(key, None) is not None:
            _set_json(db, customers.REPLIES_KEY, old)


def fill(text: str, values: dict) -> tuple[str, list[str]]:
    """(text with its variables filled in, names that aren't variables of this text)."""
    unknown: list[str] = []
    lines = (text or "").split("\n")
    out = []
    for line in lines:
        seen, empty = 0, 0

        def sub(m: re.Match) -> str:
            nonlocal seen, empty
            if m.group(0) in ("{{", "}}"):
                return m.group(0)[0]
            name = m.group(1)
            if name not in values:
                unknown.append(name)
                return m.group(0)
            seen += 1
            v = str(values[name] or "")
            empty += not v
            return v
        done = VAR.sub(sub, line)
        if len(lines) > 1 and seen and seen == empty:
            continue                                     # every variable on this line is empty
        if empty:
            done = re.sub(r"[ \t]{2,}", " ", done).strip()
            done = re.sub(r"\(\s*\)", "", done).strip()
        out.append(done)
    return "\n".join(out).strip(), list(dict.fromkeys(unknown))


def render(db: Session, key: str, values: dict) -> tuple[str, str]:
    """(title, body) as the bot sends it."""
    c = current(db, key)
    vals = {name: values.get(name, "") for name in TEXTS[key].vars}
    title, _ = fill(c["title"], vals)
    body, _ = fill(c["body"], vals)
    return title, body


# ------------------------------------------------------------------ the delivery cards

def stats_block(stats: dict) -> str:
    """The customer's totals as Discord shows code: aligned, monospaced."""
    from app.utils import fmt_isk
    rows = (("Hauls sent", f"{stats.get('sent', 0):,}"), ("Hauls completed", f"{stats.get('done', 0):,}"),
            ("Total volume", f"{stats.get('m3', 0):,.0f} m³"), ("Total ISK paid", f"{fmt_isk(stats.get('paid', 0))} ISK"),
            ("Total collateral", f"{fmt_isk(stats.get('collateral', 0))} ISK"))
    return "```\n" + "\n".join(f"{k + ':':<18}{v}" for k, v in rows) + "\n```"


def card_fields(key: str, values: dict, rows: list[str], stats: dict | None, signoff: str) -> list[list]:
    """The card's fields, in order: [name, value, inline]. Empty values drop out."""
    v = values.get
    if key == "dm_courier" or (key == "dm_pickup" and not v("job")):
        top = [["Volume", v("volume"), True], ["Reward", v("reward"), True], ["Collateral", v("collateral") or "None", True]]
    else:
        top = [["Volume", v("volume"), True], ["Contracts", v("contracts"), True], ["Job", v("job"), True]]
    out = [f for f in top if f[1]]
    if "time" in rows:
        out += [f for f in (["Time to complete", v("time"), True], ["Completed by", v("completed_by") or v("pilot"), True]) if f[1]]
        if len(out) % 3:                                       # keep the next row on its own line
            out.append(["\u200b", "\u200b", True])
    if "stats" in rows and stats:
        out.append(["Your stats to date", stats_block(stats), False])
    if signoff.strip():
        out.append(["\u200b", signoff, False])
    return out


def card(db: Session, key: str, values: dict, stats: dict | None) -> tuple[str, str, list[list]]:
    """(title, header, fields) for a delivery DM, as the bot sends it."""
    c = current(db, key)
    vals = {name: values.get(name, "") for name in TEXTS[key].vars}
    title, _ = fill(c["title"], vals)
    head, _ = fill(c["body"], vals)
    sign, _ = fill(c["signoff"], vals)
    return title, head, card_fields(key, {**vals, **values}, c["rows"], stats, sign)


SAMPLE_STATS = {"sent": 20, "done": 17, "m3": 2560846, "paid": 961_000_000, "collateral": 60_770_000_000}


def check(key: str, body: str, title: str = "", signoff: str | None = None, rows: list[str] | None = None) -> dict:
    """The editor's preview: the text filled with sample values, and anything wrong."""
    t = TEXTS[key]
    sample = {name: s for name, (_h, s) in t.vars.items()}
    text, unknown = fill(body, sample)
    head, unknown_t = fill(title, sample) if t.title else ("", [])
    sign, unknown_s = fill(signoff if signoff is not None else t.signoff, sample) if t.title else ("", [])
    unknown_t = unknown_t + unknown_s
    problems = [f"Not a variable here: {{{n}}}" for n in dict.fromkeys(unknown + unknown_t)]
    if not (body or "").strip():
        problems.append("Empty: the built-in wording is used")
    if len(text) > t.limit:
        problems.append(f"{len(text):,} characters; the limit here is {t.limit:,}")
    out = {"text": text, "title": head, "problems": problems, "length": len(text)}
    if t.title:
        on = [k for k, _l in t.rows] if rows is None else rows
        out["fields"] = card_fields(key, {**sample, "completed_by": f"{sample.get('pilot', '')} (@you)"}, on, SAMPLE_STATS, sign)
    return out


def rows(db: Session) -> list[dict]:
    """Every text for the page's list, in its group."""
    return [{"key": k, "group": t.group, "label": t.label, "edited": is_edited(db, k), "kind": t.kind}
            for k, t in TEXTS.items()]
