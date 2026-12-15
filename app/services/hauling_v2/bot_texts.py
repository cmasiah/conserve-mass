"""Everything the bot says that isn't a channel message: its replies when it won't quote, and the
private messages it sends customers. Each has built-in wording, a few {variables} of its own and
an edit you make on the Discord page (Messages). A blank edit goes back to the built-in.

Replies saved before this module (customers.REPLIES_KEY, customers.BLOCK_MESSAGE_KEY) are read
as edits until the text is saved here, so nothing you wrote is lost.

Filling in: {name} takes the variable's value; {{ and }} are literal braces. In a message of
several lines, a line whose variables are all empty is dropped (a courier sent with no
collateral has no Collateral line); spaces left by an empty variable inside a line are tidied.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

KEY = "hv2:bot_texts"               # {key: {"title": str, "body": str}}: your edits only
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

    @property
    def kind(self) -> str:
        return DM if self.title else REPLY

    @property
    def limit(self) -> int:
        return DM_LIMIT if self.title else REPLY_LIMIT


TEXTS: dict[str, Text] = {
    # ------------------------------------------------------------ private messages to customers
    "dm_courier": Text("Direct messages", "Courier delivered", "A courier contracted to the corp is completed",
                       "**Route:** {route}\n**Volume:** {volume}\n**Collateral:** {collateral}\nYour items are waiting at the destination.",
                       title="📦 Your courier was delivered",
                       vars={"customer": ("Who sent it", "Gotime Industries"),
                             "route": ("Pickup → drop", "4-EP12 – Station → C-N4OD – Station"),
                             "volume": ("Its volume", "250,000 m³"), "collateral": ("Its collateral, if any", "1.5B ISK")}),
    "dm_bulk": Text("Direct messages", "Bulk job delivered", "Every item of a bulk job is contracted back and accepted",
                    "**Job:** {job}\n**Volume:** {volume}\nEverything has been contracted back to you and accepted.",
                    title="📦 Your bulk job was delivered",
                    vars={"customer": ("Who asked for it", "Gotime Industries"), "job": ("The job's code", "V7QF-X8AU"),
                          "volume": ("Its volume", "1,575,000 m³")}),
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
VAR = re.compile(r"\{\{|\}\}|\{([a-z_]+)\}")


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
    """Your edit ({"title", "body"}, blank = built-in)."""
    got = _store(db).get(key) or {}
    body = str(got.get("body") or "") or _legacy(db, key)
    return {"title": str(got.get("title") or ""), "body": body}


def current(db: Session, key: str) -> dict:
    """What the bot uses: your edit, else the built-in."""
    t, e = TEXTS[key], edit_of(db, key)
    return {"title": e["title"] or t.title, "body": e["body"] or t.body}


def is_edited(db: Session, key: str) -> bool:
    e, t = edit_of(db, key), TEXTS[key]
    return bool((e["body"] and e["body"] != t.body) or (e["title"] and e["title"] != t.title))


def save(db: Session, key: str, body: str, title: str = "") -> None:
    """Save an edit; the built-in wording (or a blank) clears it."""
    from app.services.hauling_v2 import customers
    from app.services.jump import _set_json
    t = TEXTS[key]
    body = (body or "").replace("\r\n", "\n").strip()[:t.limit]
    title = (title or "").strip()[:TITLE_LIMIT]
    store = _store(db)
    row = {k: v for k, v in (("body", body if body != t.body else ""), ("title", title if title != t.title else "")) if v}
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


def check(key: str, body: str, title: str = "") -> dict:
    """The editor's preview: the text filled with sample values, and anything wrong."""
    t = TEXTS[key]
    sample = {name: s for name, (_h, s) in t.vars.items()}
    text, unknown = fill(body, sample)
    head, unknown_t = fill(title, sample) if t.title else ("", [])
    problems = [f"Not a variable here: {{{n}}}" for n in dict.fromkeys(unknown + unknown_t)]
    if not (body or "").strip():
        problems.append("Empty: the built-in wording is used")
    if len(text) > t.limit:
        problems.append(f"{len(text):,} characters; the limit here is {t.limit:,}")
    return {"text": text, "title": head, "problems": problems, "length": len(text)}


def rows(db: Session) -> list[dict]:
    """Every text for the page's list, in its group."""
    return [{"key": k, "group": t.group, "label": t.label, "edited": is_edited(db, k), "kind": t.kind}
            for k, t in TEXTS.items()]
