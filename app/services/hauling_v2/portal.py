"""The customer hauling site: what a signed-in customer may see, and nothing else.

A customer signs in with EVE (no scopes), is priced by who they are (their corporation and
alliance decide the tier; they never pick it), builds a courier or bulk job on the map and
gets the quote the Discord bot would give. Everything here is a whitelist: the card and the
map are built field by field from the engine's answer, so the competitor's price, fuel, the
floor, profit, the rule and the flight steps never reach a template of the site.
"""
from __future__ import annotations

import asyncio
import base64
import logging
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import utcnow
from app.esi import sso
from app.models import HaulDiscordUser, HaulGroupMember, HaulPriceSnapshot, HaulWebCustomer
from app.services.hauling_v2 import alt_links, board, customers, discord_quotes, pricing, records, snapshots

log = logging.getLogger(__name__)

RECHECK = timedelta(hours=1)           # the corporation is confirmed with EVE again this often
MAP_KEY = "hv2:web_map"                # how much of the flight the site's map shows
MAP_FULL, MAP_LOADED, MAP_LINE = "full", "loaded", "line"
MAP_CHOICES = ((MAP_FULL, "Full path"), (MAP_LOADED, "Loaded legs"), (MAP_LINE, "Straight line"))
KINDS = (("courier", "Courier"), ("bulk", "Bulk"))
SAME_QUOTE = timedelta(minutes=10)     # a page reloaded inside this is the same quote, recorded once
NPC_CORPS = range(1_000_000, 2_000_000)      # EVE's own corporations: nobody's alt corp
TEXT = {"outside": "Quotes aren't open to your corporation yet.",
        "npc": "That character is in an NPC corporation: there is nothing to link.",
        "self": "That is the character you are signed in as. Sign in with a character in the alt corporation.",
        "down": "EVE couldn't be asked right now. Try again in a minute.",
        alt_links.SENT: "Sent for approval: {corp}. Once it's approved, contracts from it are accepted at your rates.",
        alt_links.WAITING: "{corp} is already waiting for approval.",
        alt_links.LINKED: "{corp} is already linked to you.",
        alt_links.OWN: "{corp} is already served. Only an alt corporation needs linking.",
        "full": "You have several requests waiting already. Give those a moment first."}


class PortalError(Exception):
    pass


# ------------------------------------------------------------------ EVE sign-in (no scopes)

def callback_url() -> str:
    return f"{get_settings().haul_root}/auth/callback"


def authorize_url(state: str) -> str:
    s = get_settings()
    return f"{sso.AUTHORIZE_URL}?" + urlencode({"response_type": "code", "redirect_uri": callback_url(),
                                                "client_id": s.haul_client_id, "scope": "", "state": state})


def _claims(access_token: str) -> dict:
    try:
        return sso.claims_of(access_token, get_settings().haul_client_id)
    except sso.SSOError as e:
        raise PortalError(str(e)) from e


async def who_signed_in(code: str) -> tuple[int, str]:
    """(character id, name) for a sign-in code. The token is read once and thrown away."""
    s = get_settings()
    basic = "Basic " + base64.b64encode(f"{s.haul_client_id}:{s.haul_client_secret}".encode()).decode()
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(sso.TOKEN_URL, data={"grant_type": "authorization_code", "code": code},
                                 headers={"Authorization": basic, "User-Agent": s.user_agent,
                                          "Content-Type": "application/x-www-form-urlencoded"})
    if resp.status_code != 200:
        raise PortalError(f"EVE sign-in failed ({resp.status_code})")
    try:
        claims = await asyncio.to_thread(_claims, resp.json()["access_token"])
        return int(str(claims["sub"]).split(":")[-1]), str(claims.get("name") or "")
    except (jwt.PyJWTError, KeyError, ValueError) as e:
        raise PortalError("EVE sign-in could not be verified") from e


async def corp_name(corp_id: int) -> str | None:
    from app.esi import client as esi
    try:
        rows = await esi.post("/universe/names", [corp_id])
    except Exception:  # noqa: BLE001 - ESI down: the caller says so
        return None
    return next((str(r["name"]) for r in rows or [] if r.get("id") == corp_id), None)


# ------------------------------------------------------------------ who they are

def remember(db: Session, character_id: int, name: str, corp_id: int | None, alliance_id: int | None) -> HaulWebCustomer:
    """Register (or refresh) the customer. An affiliation EVE couldn't give keeps the last known one."""
    c = db.get(HaulWebCustomer, character_id)
    if c is None:
        c = HaulWebCustomer(character_id=character_id, first_seen=utcnow())
        db.add(c)
    c.character_name = name or c.character_name or str(character_id)
    if corp_id is not None:
        c.corporation_id, c.alliance_id = corp_id, alliance_id
    c.last_seen = c.checked_at = utcnow()
    db.flush()
    return c


def _discord(db: Session, who: HaulWebCustomer) -> HaulDiscordUser | None:
    """The Discord account this character logged in with, if any: its block and its raise apply here too."""
    return db.scalar(select(HaulDiscordUser).where(HaulDiscordUser.character_id == who.character_id))


def tier_of(db: Session, who: HaulWebCustomer) -> tuple[str, float]:
    """(price tier, discount): the same rule as the Discord bot, from the corporation and the customer group."""
    return discord_quotes.standing(db, who)


def tier_label(tier: str) -> str:
    return {pricing.TIER_CHERRY: "CDSY rate", pricing.TIER_INITIATIVE: "Alliance rate"}.get(tier, "Outside rate")


def closed_to(db: Session, who: HaulWebCustomer) -> str | None:
    """Why this customer gets no quote right now, in words for them; None when they may be quoted.
    The same switches as the bot: a block, orders paused, and who is served (Setup)."""
    linked = _discord(db, who)
    block = customers.quote_block(db, discord_user_id=linked.discord_user_id if linked else None,
                                  character_id=who.character_id, corporation_id=who.corporation_id)
    if block:
        return block
    from app.services.hauling_v2 import status_board
    away = status_board.paused_reply(db)
    if away:
        return away
    if discord_quotes.outside(db, who):
        return TEXT["outside"]
    return None


def _markup(db: Session, who: HaulWebCustomer, frm: str, to: str) -> float:
    linked = _discord(db, who)
    if linked is not None:
        got = customers.quote_markup(db, linked.discord_user_id)
        return customers.markup_for(*got, linked.discord_user_id, frm, to) if got else 0.0
    group = customers.group_of(db, "character", who.character_id, who.corporation_id)
    if group is not None and (group.markup_max or 0) > 0:
        return customers.markup_for(group.markup_min or 0.0, group.markup_max, who.character_id, frm, to)
    return 0.0


# ------------------------------------------------------------------ the map

def map_detail(db: Session) -> str:
    got = customers._json(db, MAP_KEY, MAP_FULL)
    return got if got in dict(MAP_CHOICES) else MAP_FULL


def set_map_detail(db: Session, detail: str) -> None:
    from app.services.jump import _set_json
    _set_json(db, MAP_KEY, detail if detail in dict(MAP_CHOICES) else MAP_FULL)


def _legs(steps: list[dict], detail: str) -> list[dict]:
    """The jumps the customer's map draws: all of them, only the loaded ones, or one straight
    line per pickup (no midpoints). Renumbered; never a pilot's name."""
    jumps = [st for st in steps if st["kind"] == "jump"]
    if detail == MAP_LOADED:
        jumps = [st for st in jumps if st["loaded"]]
    elif detail == MAP_LINE:
        lines, start, end = [], None, None
        for st in steps + [{"kind": "end"}]:
            if st["kind"] == "jump" and st["loaded"]:
                start = st["from_id"] if start is None else start
                end = st["to_id"]
            elif start is not None:
                lines.append({"from_id": start, "to_id": end, "ly": 0.0, "loaded": True})
                start = None
        jumps = lines
    return [{"kind": "jump", "n": i, "from_id": st["from_id"], "to_id": st["to_id"], "ly": st["ly"],
             "loaded": bool(st["loaded"]), "pilots": []} for i, st in enumerate(jumps, 1)]


def map_for(db: Session, steps: list[dict], s: pricing.Settings, detail: str | None = None) -> dict | None:
    """The star map for the site: systems, gates, incursions, hubs and the job's path at the
    detail chosen on Setup. No pilots, ever; below Full path also no home marker, tether,
    kick-out stations or the cyno jammers marked by hand."""
    detail = detail or map_detail(db)
    pilots, _stand_in = board.crew(db, s)
    m = board.map_payload(db, _legs(steps, detail), pilots, True, s)
    if m is None:
        return None
    m["pilots"], m["local"] = [], []
    for j in m["jumps"]:
        j["pilots"] = []
    if detail != MAP_FULL:
        for n in m["nodes"]:
            f = "".join(ch for ch in n.get("f", "") if ch in "hi")
            if f:
                n["f"] = f
            else:
                n.pop("f", None)
    m["detail"] = detail
    return m


# ------------------------------------------------------------------ the quote

def _per_m3(isk: float, m3: float) -> float | None:
    return isk / m3 if m3 else None


def _card(quote: pricing.Quote, label: str, kind: str, s: pricing.Settings) -> dict:
    """What the customer is shown, picked field by field. Nothing else of the Quote leaves here."""
    if quote.refusal:
        return {"kind": kind, "label": label, "refusal": pricing.refusal_text(quote.refusal, s)}
    fee = quote.collateral_fee if kind == "courier" else 0.0
    total = quote.price + fee
    card = {"kind": kind, "label": label, "refusal": "", "to": discord_quotes.COURIER_TO, "m3": quote.m3,
            "total": total, "per_m3": _per_m3(total, quote.m3), "was": None, "discount": 0.0,
            "expires": pricing.days_text(s.contract_expiration), "days": pricing.days_text(s.contract_days)}
    if quote.list_price and quote.discount and quote.list_price > quote.price:
        card["was"], card["discount"] = quote.list_price + fee, quote.discount
    if kind == "courier":
        card.update(collateral=quote.collateral, fee=fee,
                    fee_steps=[{"text": x["text"], "isk": x["isk"], "struck": bool(x["struck"])} for x in quote.collateral_steps])
    return card


def quote(db: Session, who: HaulWebCustomer, form: dict, *, avoid=(), may_janice=None, record: bool = True) -> dict:
    """The form as sent -> {"card", "steps", "notes", "items", "pickup_facts", "error"}.
    `steps` is for map_for only; the caller must not hand it to a template."""
    out = {"card": None, "steps": [], "notes": [], "items": None, "pickup_facts": [], "error": None}
    s = pricing.load_settings(db)
    tier, discount = tier_of(db, who)
    kind = form["kind"]
    collateral = pricing.parse_amount(form.get("collateral", "")) or 0.0
    if kind == "bulk":
        pickups, bad, out["pickup_facts"] = board.resolve_pickups(db, form.get("pickups", ""), may_janice)
        out["notes"] = [f"UNREAD · {b}" for b in bad]
        if not pickups or not form.get("to"):
            return out
        stuck = discord_quotes.jammed_end(db, form["to"], *(n for n, _v in pickups))
        args = {"kind": "bulk", "to": form["to"], "pickups": pickups}
    else:
        m3 = pricing.parse_amount(form.get("m3", "")) or 0.0
        if form.get("janice"):
            out["items"] = board.janice_facts(db, form["janice"], may_janice)
            if not out["items"].get("error"):
                m3, collateral = m3 or out["items"]["m3"], collateral or out["items"]["value"]
        if not form.get("frm") or not form.get("to") or m3 <= 0:
            return out
        stuck = discord_quotes.jammed_end(db, form["frm"], form["to"])
        args = {"kind": "courier", "frm": form["frm"], "to": form["to"], "m3": m3, "collateral": collateral}
    if stuck is not None:
        out["error"] = f"{stuck[0]} can't be reached right now · {stuck[1]}"
        return out
    sim = board.simulate(db, tier=tier, discount=discount, avoid=avoid, s=s, **args)
    if sim["error"]:
        out["error"] = sim["error"]
        return out
    q = sim["quote"]
    made = sim["sim"]
    frm = made.get("frm") or " + ".join(n for n, _v in made.get("pickups", []))
    note = ""
    if not q.refusal:
        extra = _markup(db, who, frm, made["to"])
        if extra:                                      # quietly higher, as on Discord: nothing on the page says so
            q.price = round(q.price * (1 + extra))
            q.list_price = round(q.list_price * (1 + extra)) if q.list_price else q.list_price
            note = f" · randomized +{extra * 100:.0f}%"
    out["card"] = _card(q, sim["label"], kind, s)
    out["steps"] = sim["run"]["steps"]
    if record and not q.refusal:
        label = f"{sim['label']} · Web {who.character_name}{note}"[:160]
        seen = db.scalar(select(HaulPriceSnapshot.id).where(
            HaulPriceSnapshot.source == "quote", HaulPriceSnapshot.character_id == who.character_id,
            HaulPriceSnapshot.label == label, HaulPriceSnapshot.price == q.price,
            HaulPriceSnapshot.created_at >= utcnow() - SAME_QUOTE))
        if seen is None:
            linked = _discord(db, who)
            snapshots.record(db, q, label=label, source="quote",
                             who={"discord_user_id": linked.discord_user_id if linked else None,
                                  "character_id": who.character_id, "pickup": frm[:64], "dest": made["to"],
                                  "m3": made["m3"], "collateral": collateral if kind == "courier" else 0.0})
    return out


# ------------------------------------------------------------------ their record

def alt_corps_of(db: Session, who: HaulWebCustomer) -> list[HaulGroupMember]:
    """The alt corporations approved for this customer."""
    group = alt_links.own_group(db, who.character_id)
    return [m for m in group.members if m.kind == "corporation"] if group is not None else []


def waiting_of(db: Session, who: HaulWebCustomer) -> list[dict]:
    return [{"corp_name": r["corp_name"]} for r in alt_links.pending(db) if r["character_id"] == who.character_id]


def history(db: Session, who: HaulWebCustomer, limit: int = 60) -> dict:
    """Their hauls: every contract this character issued, plus those of the alt corporations
    approved for them, newest first, and the totals of the finished ones. Only what they
    already know about their own contracts: no fuel, no profit."""
    from app.services.customers import FINISHED
    rows = records._jobs(db, [who.character_id])
    tally = None
    for m in alt_corps_of(db, who):
        tally = tally if tally is not None else records._tally(db)
        via = (tally.get(("corp", m.entity_id)) or {}).get("via") or set()
        if via:
            rows += records._jobs(db, sorted(via), ("corp", m.entity_id))
    seen, jobs = set(), []
    for r in sorted(rows, key=lambda r: r["at"], reverse=True):
        if r["href"] in seen:
            continue
        seen.add(r["href"])
        done = r["status"] in (FINISHED if r["kind"] == "courier" else ("delivered", "closed"))
        jobs.append({"at": r["at"], "kind": r["kind"], "what": r["what"], "status": r["status"], "done": done,
                     "m3": r["m3"], "paid": r["paid"], "collateral": r["collateral"]})
    finished = [j for j in jobs if j["done"]]
    return {"jobs": jobs[:limit], "more": max(0, len(jobs) - limit),
            "stats": {"hauls": len(finished), "open": sum(1 for j in jobs if not j["done"] and j["status"] not in ("failed", "rejected", "deleted", "cancelled")),
                      "m3": sum(j["m3"] or 0.0 for j in finished), "paid": sum(j["paid"] or 0.0 for j in finished)}}


# ------------------------------------------------------------------ linking an alt corporation

def request_alt(db: Session, who: HaulWebCustomer, alt_id: int, alt_name: str, corp_id: int | None,
                corp_name_: str | None) -> str:
    """The customer signed in with a character of the alt corporation: file the request for the
    owner (Setup). Returns what to tell them. Nothing is linked until it is approved."""
    if alt_id == who.character_id:
        return TEXT["self"]
    if not corp_id or not corp_name_:
        return TEXT["down"]
    if corp_id in NPC_CORPS:
        return TEXT["npc"]
    linked = _discord(db, who)
    user = SimpleNamespace(discord_user_id=linked.discord_user_id if linked else None,
                           discord_name=(linked.discord_name if linked else "") or "",
                           character_id=who.character_id, character_name=who.character_name,
                           corporation_id=who.corporation_id)
    got = alt_links.submit(db, user, corp_id, corp_name_, via=alt_name)
    if got == alt_links.SENT:
        alt_links.notify(db, corp_name_, user)
    return TEXT[got].format(corp=corp_name_)
