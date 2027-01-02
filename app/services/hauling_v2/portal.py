"""The customer hauling site: what a signed-in customer may see, and nothing else.

A customer signs in with EVE (no scopes), is priced by who they are (their corporation and
alliance decide the tier; they never pick it), builds a courier or bulk job on the map and
gets the quote the Discord bot would give. Everything here is a whitelist: the card and the
map are built field by field from the engine's answer, so the competitor's price, fuel, the
floor, profit, the rule and the flight steps never reach a template of the site.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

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
# The same EVE application, address and callback as the Discord /link page. What tells the two
# apart at the callback is the state: the site's is a random value kept in its session, the
# bot's is a signed token.

def authorize_url(state: str) -> str:
    s = get_settings()
    return f"{sso.AUTHORIZE_URL}?" + urlencode({"response_type": "code", "redirect_uri": s.link_callback_url,
                                                "client_id": s.link_client_id, "scope": "", "state": state})


async def who_signed_in(code: str) -> tuple[int, str]:
    """(character id, name) for a sign-in code. The token is read once and thrown away."""
    from app.services.hauling_v2 import linking
    try:
        return await linking.who_signed_in(code)
    except linking.LinkError as e:
        raise PortalError(str(e)) from e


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
        _tell_owner_new(db, character_id, name, corp_id)
    c.character_name = name or c.character_name or str(character_id)
    if corp_id is not None:
        c.corporation_id, c.alliance_id = corp_id, alliance_id
    c.last_seen = c.checked_at = utcnow()
    db.flush()
    customers.cherry_record(db, character_id, c.character_name, c.corporation_id)   # a Cherry member: a customer at once
    return c


KIND_NEW = "site_signin"


def _tell_owner_new(db: Session, character_id: int, name: str, corp_id: int | None) -> None:
    """A DM to the owner the first time a character signs in on the hauling site, so an alt
    of a customer with a raise (or a block) can be linked to them before it quotes."""
    from app.config import get_settings
    from app.services.notifier import enqueue
    enqueue(db, ref=f"site_signin:{character_id}", kind=KIND_NEW, title="👤 New sign-in on the hauling site",
            body=f"**Character:** {name or character_id}\nLink it to a customer in Discord → Customers → Unassigned if it belongs to one.",
            url=f"{get_settings().base_url.rstrip('/')}/discord/customers#inbox", line=f"{name or character_id} signed in on the hauling site", subject_id=character_id)


def _discord(db: Session, who: HaulWebCustomer) -> HaulDiscordUser | None:
    """The Discord account this character logged in with, if any: its block and its raise apply here too."""
    return db.scalar(select(HaulDiscordUser).where(HaulDiscordUser.character_id == who.character_id))


def tier_of(db: Session, who: HaulWebCustomer) -> tuple[str, float]:
    """(price tier, discount): the same rule as the Discord bot, from the corporation and the customer group."""
    return discord_quotes.standing(db, who)


def tier_label(tier: str) -> str:
    return {pricing.TIER_CHERRY: "CDSY", pricing.TIER_INITIATIVE: "Alliance rate"}.get(tier, "Outside rate")


def closed_to(db: Session, who: HaulWebCustomer) -> str | None:
    """Why this customer gets no quote right now, in words for them; None when they may be quoted.
    The same switches as the bot: a block, orders paused, and who is served (Setup)."""
    linked = discord_behind(db, who)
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


def discord_behind(db: Session, who: HaulWebCustomer) -> HaulDiscordUser | None:
    """The Discord account this character belongs to: the one it logged in with, else one whose
    logged-in character is in the same customer group (an alt the owner linked to them)."""
    linked = _discord(db, who)
    if linked is not None:
        return linked
    group = customers.group_of(db, "character", who.character_id, who.corporation_id)
    if group is None:
        return None
    chars = [m.entity_id for m in group.members if m.kind == "character"]
    if not chars:
        return None
    return db.scalar(select(HaulDiscordUser).where(HaulDiscordUser.character_id.in_(chars))
                     .order_by(HaulDiscordUser.discord_user_id))


def _markup(db: Session, who: HaulWebCustomer, frm: str, to: str) -> float:
    """The hidden raise for this customer on this route. A character tied to a Discord account
    (directly, or by being in its customer group) gets exactly the raise that account gets on
    Discord: same range, same number per route. Otherwise its customer group's, the same for
    every character in the group."""
    user = discord_behind(db, who)
    if user is not None:
        got = customers.quote_markup(db, user.discord_user_id)
        if got:
            return customers.markup_for(*got, user.discord_user_id, frm, to)
    group = customers.group_of(db, "character", who.character_id, who.corporation_id)
    if group is not None and (group.markup_max or 0) > 0:
        return customers.markup_for(group.markup_min or 0.0, group.markup_max, f"group{group.id}", frm, to)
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
    detail chosen on Setup. No pilots, no tether and no kick-out stations, ever: they say where a
    freighter is easy prey. Below Full path also no home marker or the jammers marked by hand."""
    detail = detail or map_detail(db)
    pilots, _stand_in = board.crew(db, s)
    m = board.map_payload(db, _legs(steps, detail), pilots, True, s)
    if m is None:
        return None
    m["pilots"], m["local"] = [], []
    for j in m["jumps"]:
        j["pilots"] = []
    keep = None if detail == MAP_FULL else "hi"
    for n in m["nodes"]:
        f = "".join(ch for ch in n.get("f", "") if ch not in "tk" and (keep is None or ch in keep))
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
    collateral = pricing.parse_cargo(form.get("collateral", "")) or 0.0
    if kind == "bulk":
        pickups, bad, out["pickup_facts"] = board.resolve_pickups(db, form.get("pickups", ""), may_janice)
        out["notes"] = [f"UNREAD · {b}" for b in bad]
        if not pickups or not form.get("to"):
            return out
        stuck = discord_quotes.jammed_end(db, form["to"], *(n for n, _v in pickups))
        args = {"kind": "bulk", "to": form["to"], "pickups": pickups}
    else:
        m3 = (pricing.parse_cargo(form.get("m3", "")) or 0.0) if form.get("janice") != form.get("m3") else 0.0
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
            linked = discord_behind(db, who)                 # Win / Loss files it under the person, not the alt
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


def _ref(href: str) -> str:
    """A job's public reference: c<contract id> for a courier, b<job id> for a bulk job."""
    if "#sim" in href:                                    # a haul done by hand: no order page
        return "m" + href.split("#sim")[-1]
    tail = href.rstrip("/").split("/")[-1]
    return ("b" if "/bulk/" in href else "c") + tail


def _all_rows(db: Session, who: HaulWebCustomer) -> list[dict]:
    """Every courier and bulk job this customer may see, newest first, each once: their own;
    those of any character the owner put in their customer group (an alt); and everything sent
    from an alt corporation in that group, on its behalf or personally by a character in it."""
    group = alt_links.own_group(db, who.character_id)
    members = group.members if group is not None else []
    chars = {who.character_id} | {m.entity_id for m in members if m.kind == "character"}
    rows = records._jobs(db, sorted(chars))
    for m in members:
        if m.kind == "corporation":
            rows += records._jobs(db, [], corp_id=m.entity_id)
    if group is not None:
        rows += records.counted(db, {group.id})           # hauls done by hand for them
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: r["at"], reverse=True):
        if r["href"] not in seen:
            seen.add(r["href"])
            out.append(r)
    return out


def history(db: Session, who: HaulWebCustomer, limit: int = 60) -> dict:
    """Their hauls, newest first, and the totals of the finished ones. Only what they already
    know about their own contracts: no fuel, no profit."""
    jobs = []
    for r in _all_rows(db, who):
        st = order_stage(db, r["kind"], r["status"], r.get("obj"))
        jobs.append({"at": r["at"], "kind": r["kind"], "what": r["what"], "status": r["status"], "done": st["hauled"],
                     "stage": ACCEPT_LABEL if st.get("accept") else st["label"], "cancelled": st["cancelled"], "ref": _ref(r["href"]),
                     "complete": st["done"], "accept": st.get("accept", False),     # how its status is coloured
                     "m3": r["m3"], "paid": r["paid"], "collateral": r["collateral"]})
    finished = [j for j in jobs if j["done"]]
    return {"jobs": jobs[:limit], "more": max(0, len(jobs) - limit),
            "stats": {"hauls": len(finished), "open": sum(1 for j in jobs if not j["done"] and not j["cancelled"]),
                      "m3": sum(j["m3"] or 0.0 for j in finished), "paid": sum(j["paid"] or 0.0 for j in finished),
                      "collateral": sum(j["collateral"] or 0.0 for j in finished)}}


# ------------------------------------------------------------------ order tracking

ACCEPT_LABEL = "Accept return"         # the customer's own word for "Contracted back": theirs to accept in game
COURIER_STAGES = ("Pending", "Accepted", "Completed")
BULK_STAGES = ("Pending", "Accepted", "In transit", "Delivered", "Completed")
COURIER_GONE = ("failed", "rejected", "deleted", "expired", "cancelled", "reversed")


def stage_of(kind: str, status: str, job=None) -> dict:
    """Where an order stands: {"stages", "at" (index of the current one), "label", "done",
    "cancelled", "hauled", "accept" (it waits for the customer to accept it in game)}. Couriers: EVE's outstanding / in progress / finished. Bulk: the
    job's own status, and (with `job`) its return contracts: one waiting for the customer reads
    "Contracted back" on the last step, and it's Completed once they accept it (or the job is
    closed). Use order_stage() for a bulk job, which also counts goods already at the drop-off."""
    from app.services.customers import FINISHED
    status = status or ""
    label = None
    if kind == "courier":
        stages = COURIER_STAGES
        if status in COURIER_GONE:
            return {"stages": stages, "at": 0, "label": "Cancelled", "done": False, "cancelled": True, "hauled": False, "accept": False}
        at = 2 if status in FINISHED else 1 if status == "in_progress" else 0
    else:
        stages = BULK_STAGES
        back = None
        if job is not None:
            from app.services.hauls import RETURN_FAILED
            back = [r for r in job.returns if (r.status or "") not in RETURN_FAILED]
        if status == "closed" and job is not None and not back and not any(c.status in FINISHED for c in job.contracts):
            return {"stages": stages, "at": 0, "label": "Cancelled", "done": False, "cancelled": True, "hauled": False, "accept": False}
        at = {"new": 0, "accepted": 1, "hauling": 2, "delivered": 3, "closed": 4}.get(status, 0)
        if back:
            at = 4
            if status != "closed" and not any((r.status or "") in FINISHED for r in back):
                label = "Contracted back"                 # waiting for the customer to accept it
    return {"stages": stages, "at": at, "label": label or stages[at], "done": at == len(stages) - 1 and not label,
            "cancelled": False, "hauled": at >= HAULED_AT[kind == "courier"], "accept": bool(label)}


def order_stage(db: Session, kind: str, status: str, job=None) -> dict:
    """The stage shown for an order, the same in the list and on the order: a bulk job also
    counts as Delivered once all its goods are at the drop-off."""
    st = stage_of(kind, status, job)
    if kind == "bulk" and job is not None:
        st = _progress(db, job, st)[0]
        st["hauled"] = st["at"] >= HAULED_AT[False]
    return st


# The stage from which a job's volume, pay and collateral count as moved: a courier once it's
# completed, a bulk job once its cargo is delivered (contracting it back is the last step).
HAULED_AT = {True: len(COURIER_STAGES) - 1, False: BULK_STAGES.index("Delivered")}


def _system_of(loc) -> tuple[int | None, str]:
    return (getattr(loc, "system_id", None), getattr(loc, "system_name", None) or "?")


def order(db: Session, who: HaulWebCustomer, ref: str) -> dict | None:
    """One order for its own page, or None when it isn't theirs (or doesn't exist). Only
    what the customer put in the contract and where it stands; nothing of ours."""
    from app.models import BulkJob, Contract
    if ref.startswith("p"):
        return pair_order(db, who, ref)
    row = next((r for r in _all_rows(db, who) if _ref(r["href"]) == ref), None)
    if row is None:
        return None
    if ref.startswith("c"):
        c = db.get(Contract, int(ref[1:]))
        if c is None:
            return None
        st = stage_of("courier", c.status, None)
        (a_id, a), (b_id, b) = _system_of(c.start_location), _system_of(c.end_location)
        times = [c.date_issued, c.date_accepted, c.date_completed]
        return {"ref": ref, "kind": "courier", "title": f"{a} → {b}", **st,
                "times": [x.isoformat() if x else None for x in times[:len(st["stages"])]],
                "facts": [("Volume", f"{c.volume_m3 or 0:,.0f} m³"), ("Collateral", f"{c.collateral_isk or 0:,.0f} ISK"),
                          ("Reward", f"{c.reward_isk or 0:,.0f} ISK")],
                "legs": [(a_id, b_id)] if a_id and b_id else [], "price": None}
    j = db.get(BulkJob, int(ref[1:]))
    if j is None:
        return None
    return _bulk_order(db, j, ref)


def _isk(v: float) -> str:
    return f"{v:,.0f} ISK"


def job_price(db: Session, j) -> dict | None:
    """What the customer pays for a bulk job, as they'd read it: the agreed price once set,
    else today's quote (their discount already in it, and shown)."""
    from app.services.hauling_v2 import quoting
    agreed = float(j.upfront_isk if j.price_mode == "upfront" else (j.agreed_reward_isk or 0.0))
    disc = 0.0
    if j.live:
        g = customers.group_of(db, *customers.sender_of(j.live[0])[:2], j.live[0].issuer_corp_id)
        disc = float(g.discount or 0.0) if g is not None else 0.0
    if agreed > 0:
        return {"lines": [], "total": agreed, "label": "Price", "discount": disc}
    r = quoting.reprice_job(db, j)
    if r["quote"] is None:
        return None
    q, lines = r["quote"], []
    if off := q.terms.get("job_discount"):                # yours on this job, spelled out
        base = q.terms["job_base"]
        lines = [["Haul", _isk(base), ""], [f"Discount −{off * 100:g}%", "−" + _isk(base - q.price), "discount"]]
    return {"lines": lines, "total": q.price, "label": "Quote", "discount": disc}


def pair_order(db: Session, who: HaulWebCustomer, ref: str) -> dict | None:
    """A combined link: both jobs, each tracked, and the price as offered. Only when the
    customer can see both jobs."""
    from app.models import BulkJob, HaulPairLink
    pair = db.get(HaulPairLink, int(ref[1:]))
    if pair is None:
        return None
    parts = [order(db, who, f"b{pair.out_job_id}"), order(db, who, f"b{pair.back_job_id}")]
    if any(p is None for p in parts):
        return None
    jobs = [db.get(BulkJob, pair.out_job_id), db.get(BulkJob, pair.back_job_id)]
    lines = [[parts[0]["title"], _isk(pair.out_price), f"{jobs[0].code or ''}"],
             [parts[1]["title"], _isk(pair.back_price), f"{jobs[1].code or ''}"]]
    if pair.discount:
        lines.append([f"Return load discount −{pair.discount * 100:g}%", "−" + _isk(pair.back_price - pair.back_after), "discount"])
    for p in parts:
        p["price"] = None                          # the pair's card carries the price
    return {"ref": ref, "kind": "pair", "title": parts[0]["title"].split(" → ")[0] + " ⇄ " + parts[0]["title"].split(" → ")[-1],
            "parts": parts, "price": {"lines": lines, "total": pair.total, "label": "Total"},
            "legs": parts[0]["legs"] + parts[1]["legs"], "jobs": [pair.out_job_id, pair.back_job_id]}


def _progress(db: Session, j, st: dict) -> tuple[dict, list]:
    """How far the goods have got: once the job is being hauled, the share already at the
    drop-off (returns there, and goods in a Hauling division or at the ticked pickups'
    drop-off), in hull loads. All of it there: Delivered."""
    from app.services import hauls
    if st["cancelled"] or st["at"] != 2:
        return st, []
    # at the drop-off, not just picked up; going out from a hub by hand: contracted back at its stops
    by_hand = hauls.job_route(j)
    out = by_hand is not None and by_hand[2]
    pct = hauls._returned_share(hauls.ledger(db, j), "returned" if out else "at_dest")
    if out and (total := sum(r["m3"] for r in by_hand[1])) > 0:      # and the stops ticked as delivered
        pct = max(pct, sum(r["m3"] for r in by_hand[1] if r["done"]) / total)
    try:
        loads = len(board.hull_loads(db, j).get("holds") or []) or 1
    except Exception:  # noqa: BLE001 - no volumes known: no load count
        loads = 0
    if pct >= 0.999:
        st = {**st, "at": 3, "label": st["stages"][3]}
    fact = (f"{round(pct * loads)} of {loads} loads" if loads > 1 else f"{pct * 100:.0f}%")
    return st, [("Delivered", fact)]


def _bulk_order(db: Session, j, ref: str) -> dict:
    st = stage_of("bulk", j.status, j)
    st, progress = _progress(db, j, st)
    st["hauled"] = st["at"] >= HAULED_AT[False]
    if st.get("accept"):
        st = {**st, "label": ACCEPT_LABEL}       # told what to do, not what we did
    from app.services.customers import FINISHED
    from app.services.hauls import RETURN_FAILED
    picks = {}
    for c in j.live:
        sid, name = _system_of(c.start_location)
        if sid:
            picks[sid] = name
    from app.models import MapSystem
    dest = db.get(MapSystem, j.dest_system_id) if j.dest_system_id else None
    accepted = min((c.date_completed for c in j.contracts if c.status in FINISHED and c.date_completed), default=None)
    back = min((r.date_issued for r in j.returns if (r.status or "") not in RETURN_FAILED and r.date_issued), default=None)
    times = [j.first_issued_at, accepted, None, j.delivered_at, back]
    title = " + ".join(picks.values()) + (f" → {dest.name}" if dest else "")
    legs = [(sid, j.dest_system_id) for sid in picks if j.dest_system_id]
    from app.services import hauls
    by_hand = hauls.job_route(j)
    out = by_hand is not None and by_hand[2]
    route = None
    if by_hand is not None:                      # a route set by hand: out from its hub to each stop, or in to it
        hub = db.get(MapSystem, by_hand[0])
        at, n = (hub.name if hub else "?"), len(by_hand[1])
        stops = dict(db.execute(select(MapSystem.system_id, MapSystem.name)
                                .where(MapSystem.system_id.in_({r["s"] for r in by_hand[1]}))).all())
        title = f"{at} → {n} stop{'s' if n != 1 else ''}" if out else " + ".join(stops.get(r["s"], "?") for r in by_hand[1]) + f" → {at}"
        legs = [(by_hand[0], r["s"]) if out else (r["s"], by_hand[0]) for r in by_hand[1] if r["s"] != by_hand[0]]
        # each stop and what goes there (or comes from it), as the customer's page lists them
        route = {"label": "Stops" if out else "Pickups", "hub": at,
                 "rows": [{"name": stops.get(r["s"], "?"), "m3": r["m3"], "done": bool(r["done"])} for r in by_hand[1]]}
    facts = [("Job", j.code or ""), ("Volume", f"{j.m3 or 0:,.0f} m³"), ("Contracts", str(len(j.live)))]
    if route:
        facts.append((route["label"], str(len(route["rows"]))))
    return {"ref": ref, "kind": "bulk", "title": title, **st,
            "times": [x.isoformat() if x else None for x in times],
            "facts": facts + progress, "route": route,
            "legs": legs, "price": job_price(db, j),
            "jobs": [j.id], "out": out}          # going out: the same plan, flown the other way


def order_map(db: Session, o: dict) -> dict | None:
    """The order's route on the map. A bulk job (or a combined pair) shows how it is flown:
    every loaded jump, the jumps back between loads and the flight home after the last
    drop-off, numbered, which the map's ship flies in turn, over and over, at the detail set on
    Setup. Nothing before the first pickup, and never a pilot. A job with a
    route going out from its hub is flown the other way: loaded to each stop. A courier, or a
    job that can't be planned, is a straight line per leg."""
    s = pricing.load_settings(db)
    if o.get("jobs"):
        try:
            run = board.plan_selection(db, list(o["jobs"]), [], s=s, whole=True)
        except Exception as e:  # noqa: BLE001 - a plan that fails: the straight line
            log.info("Order map plan failed: %s", e)
            run = None
        jumps = [st for st in (run or {}).get("steps", []) if st["kind"] == "jump"]
        if o.get("out"):                                     # planned as its stops coming in: flown backwards, it is
            jumps = [{**st, "from_id": st["to_id"], "to_id": st["from_id"]} for st in reversed(jumps)]   # the hub out to each
        loaded = [i for i, st in enumerate(jumps) if st["loaded"]]
        if loaded:
            jumps = jumps[loaded[0]:]                        # from the first pickup to home
            detail = map_detail(db)
            return map_for(db, jumps, s, MAP_LOADED if detail == MAP_LINE else detail)
    if not o.get("legs"):
        return None
    steps = []
    for a, b in o["legs"]:                                   # a line each: a gap between them, or they'd join into one
        steps += [{"kind": "jump", "from_id": a, "to_id": b, "ly": 0.0, "loaded": True}, {"kind": "gap"}]
    return map_for(db, steps, s, MAP_LINE)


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
