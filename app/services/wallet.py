"""The Wallet page: total ISK, balance history, and where the money came from and went.

Personal and corp wallets are read separately and shown together. Balance history comes from
the running balance on each journal line (ESI gives 30 days) plus a snapshot taken at every
sync, so it keeps growing from the first sync on. Journal lines are sorted into areas
(hauling, market, industry...) and into roles: money in/out of a job (flow), a fee or tax,
or a transfer between wallets, which is neither a gain nor a loss.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models import (Character, Corporation, Location, OrderRecord, WalletBalance, WalletJournal,
                        WalletTransaction)

HAUL, TRADE, MARKET, INDUSTRY, PVE, PLANETS, SERVICES, INSURANCE, TRANSFER, OTHER = (
    "Hauling", "Contract trade", "Market trading", "Industry", "Bounties & missions", "Planetary",
    "Structures & services", "Insurance", "Transfers", "Other")

# ref_type -> (area, role). role: flow (the sign says gain or spend), fee, transfer.
REF: dict[str, tuple[str, str]] = {}


def _put(area: str, role: str, *refs: str) -> None:
    for r in refs:
        REF[r] = (area, role)


_put(HAUL, "flow", "contract_reward", "contract_reward_deposited", "contract_reward_refund",
     "contract_collateral", "contract_collateral_refund", "contract_collateral_payout",
     "contract_collateral_deposited_corp", "contract_deposit", "contract_deposit_refund",
     "contract_price", "contract_price_payment_corp", "contract_auction_bid",
     "contract_auction_bid_corp", "contract_auction_bid_refund", "contract_auction_sold")
_put(HAUL, "fee", "contract_brokers_fee", "contract_brokers_fee_corp", "contract_sales_tax",
     "contract_deposit_sales_tax")
_put(MARKET, "flow", "market_transaction")
_put(MARKET, "fee", "brokers_fee", "transaction_tax", "market_provider_tax")
_put(MARKET, "transfer", "market_escrow")
_put(INDUSTRY, "fee", "industry_job_tax", "manufacturing", "researching_material_productivity",
     "researching_time_productivity", "copying", "reprocessing_tax", "reaction", "invention",
     "researching_technology")
_put(PVE, "flow", "bounty_prize", "bounty_prizes", "ess_escrow_transfer", "agent_mission_reward",
     "agent_mission_time_bonus_reward", "corporate_reward_payout", "project_discovery_reward",
     "daily_goal_payouts", "daily_goal_payouts_tax", "lp_store", "agent_donation")
_put(PVE, "fee", "corporate_reward_tax", "bounty_surcharge", "bounty_prize_corporation_tax")
_put(PLANETS, "fee", "planetary_import_tax", "planetary_export_tax", "planetary_construction")
_put(INSURANCE, "flow", "insurance")
_put(SERVICES, "fee", "office_rental_fee", "structure_gate_jump", "jump_clone_activation_fee",
     "jump_clone_installation_fee", "asset_safety_recovery_tax", "docking_fee", "upkeep_fee",
     "skill_purchase", "ship_fitting", "war_fee", "alliance_maintainance_fee", "contract_gsc_fee")
_put(TRANSFER, "transfer", "player_donation", "corporation_account_withdrawal",
     "corporation_dividend_payment", "player_trading", "corporation_payment",
     "corporation_logo_change_cost", "transaction", "internal_security_tax")

AREA_ORDER = (HAUL, TRADE, MARKET, INDUSTRY, PVE, PLANETS, INSURANCE, SERVICES, OTHER, TRANSFER)
RANGES = (("7d", 7), ("30d", 30), ("90d", 90), ("1y", 365), ("All", 0))
SCOPES = (("all", "Everything"), ("character", "Personal"), ("corporation", "Corp"))


def contract_kinds(db: Session, ids) -> dict[int, str]:
    """{contract id: "haul" or "trade"}: a courier contract, or one that belongs to a bulk job,
    is hauling; anything else (selling or buying by contract) is contract trade."""
    from app.models import Contract
    ids = [i for i in set(ids) if i]
    out: dict[int, str] = {}
    for k in range(0, len(ids), 900):
        for cid, typ, job in db.execute(select(Contract.contract_id, Contract.type, Contract.job_id)
                                        .where(Contract.contract_id.in_(ids[k:k + 900]))):
            out[cid] = "haul" if typ == "courier" or job else "trade"
    return out


def area_of(ref_type: str, context_id: int | None, kinds: dict[int, str]) -> tuple[str, str]:
    """classify(), with contract money split: hauls (couriers, bulk jobs) apart from trade."""
    area, role = classify(ref_type)
    if area == HAUL and kinds.get(context_id or 0) != "haul":
        area = TRADE
    return area, role


def classify(ref_type: str) -> tuple[str, str]:
    return REF.get(ref_type, (OTHER, "flow"))


def nice(ref_type: str) -> str:
    return ref_type.replace("_", " ").capitalize()


# ------------------------------------------------------------------ wallets now

def names(db: Session) -> tuple[dict[int, str], dict[int, str]]:
    chars = {c.character_id: c.name for c in db.scalars(select(Character))}
    corps = {c.corporation_id: (c.ticker or c.name or str(c.corporation_id)) for c in db.scalars(select(Corporation))}
    return chars, corps


def wallets(db: Session) -> list[dict]:
    """The latest known balance of every wallet, with a name for its owner."""
    chars, corps = names(db)
    latest: dict[tuple, WalletBalance] = {}
    for b in db.scalars(select(WalletBalance).order_by(WalletBalance.at, WalletBalance.id)):
        latest[(b.owner_type, b.owner_id, b.division)] = b
    out = []
    for (otype, oid, div), b in latest.items():
        who = chars.get(oid) if otype == "character" else corps.get(oid)
        label = who or str(oid)
        if otype == "corporation":
            label = f"{label} · division {div}"
        out.append({"type": otype, "id": oid, "division": div, "label": label, "balance": b.balance, "at": b.at})
    out.sort(key=lambda w: (w["type"] != "character", -w["balance"]))
    return out


def totals(ws: list[dict]) -> dict:
    p = sum(w["balance"] for w in ws if w["type"] == "character")
    c = sum(w["balance"] for w in ws if w["type"] == "corporation")
    return {"personal": p, "corp": c, "total": p + c}


# ------------------------------------------------------------------ history

def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _events(db: Session) -> dict[tuple, list[tuple[datetime, float]]]:
    """Every known (time, balance) per wallet, oldest first: snapshots and journal lines."""
    ev: dict[tuple, list[tuple[datetime, float]]] = defaultdict(list)
    for b in db.scalars(select(WalletBalance)):
        ev[(b.owner_type, b.owner_id, b.division)].append((_aware(b.at), b.balance))
    for otype, oid, div, at, bal in db.execute(
            select(WalletJournal.owner_type, WalletJournal.owner_id, WalletJournal.division,
                   WalletJournal.date, WalletJournal.balance).where(WalletJournal.balance.is_not(None))):
        ev[(otype, oid, div)].append((_aware(at), bal))
    for v in ev.values():
        v.sort(key=lambda x: x[0])
    return ev


def series(db: Session, days: int = 30, scope: str = "all") -> list[dict]:
    """One point per day: personal, corp and total balance at the end of that day.
    A wallet with nothing known before its first reading counts that reading backwards."""
    ev = _events(db)
    if scope != "all":
        ev = {k: v for k, v in ev.items() if k[0] == scope}
    if not ev:
        return []
    first = min(v[0][0] for v in ev.values()).date()
    today = utcnow().date()
    start = max(first, today - timedelta(days=days)) if days else first
    out = []
    day = start
    while day <= today:
        end = datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=timezone.utc)
        p = c = 0.0
        for (otype, _oid, _div), pts in ev.items():
            val = pts[0][1]
            for t, b in pts:
                if t <= end:
                    val = b
                else:
                    break
            if otype == "character":
                p += val
            else:
                c += val
        out.append({"date": day, "personal": p, "corp": c, "total": p + c})
        day += timedelta(days=1)
    return out


def chart(points: list[dict], width: int = 960, height: int = 260, pad: int = 8) -> dict:
    """SVG polylines for the balance lines, with min / max for the axis."""
    if len(points) < 2:
        return {"ok": False}
    keys = ("total", "personal", "corp")
    lo = min(min(p[k] for p in points) for k in keys)
    hi = max(max(p[k] for p in points) for k in keys)
    span = (hi - lo) or 1.0
    n = len(points) - 1

    def xy(i, v):
        return f"{pad + (width - 2 * pad) * i / n:.1f},{pad + (height - 2 * pad) * (1 - (v - lo) / span):.1f}"
    lines = {k: " ".join(xy(i, p[k]) for i, p in enumerate(points)) for k in keys}
    area = lines["total"] + f" {width - pad:.1f},{height - pad:.1f} {pad:.1f},{height - pad:.1f}"
    return {"ok": True, "w": width, "h": height, "lines": lines, "area": area, "lo": lo, "hi": hi,
            "from": points[0]["date"], "to": points[-1]["date"]}


def day_moves(db: Session, days: int = 30, scope: str = "all") -> dict[str, dict]:
    """{"YYYY-MM-DD": {"in", "out", "areas": [(area, net), ...]}}: what moved the balance each
    day, biggest first, for the chart's hover. Transfers between wallets are left out."""
    day = func.strftime("%Y-%m-%d", WalletJournal.date)
    is_contract = WalletJournal.ref_type.like("contract%")
    ctx = func.coalesce(func.iif(is_contract, WalletJournal.context_id, None), 0)
    q = select(day, WalletJournal.ref_type, ctx, func.sum(WalletJournal.amount)).group_by(day, WalletJournal.ref_type, ctx)
    since = _since(days)
    if since is not None:
        q = q.where(WalletJournal.date >= since)
    if scope != "all":
        q = q.where(WalletJournal.owner_type == scope)
    got = list(db.execute(q))
    kinds = contract_kinds(db, [c for _d, _r, c, _a in got])
    out: dict[str, dict] = {}
    for d, ref, cid, amount in got:
        area, role = area_of(ref, cid, kinds)
        if role == "transfer":
            continue
        amount = float(amount or 0.0)
        row = out.setdefault(d, {"in": 0.0, "out": 0.0, "by": defaultdict(float)})
        row["in" if amount >= 0 else "out"] += abs(amount)
        row["by"][area] += amount
    for row in out.values():
        row["areas"] = sorted(((a, v) for a, v in row.pop("by").items() if abs(v) >= 1), key=lambda kv: -abs(kv[1]))[:4]
    return out


def chart_data(points: list[dict], moves: dict[str, dict]) -> list[dict]:
    """The balance points with each day's moves, for the interactive chart."""
    out = []
    for p in points:
        m = moves.get(p["date"].isoformat(), {})
        out.append({"d": p["date"].isoformat(), "t": round(p["total"], 2), "p": round(p["personal"], 2),
                    "c": round(p["corp"], 2), "in": round(m.get("in", 0.0), 2), "out": round(m.get("out", 0.0), 2),
                    "a": [[a, round(v, 2)] for a, v in m.get("areas", [])]})
    return out


# ------------------------------------------------------------------ gains, fees, areas

def _since(days: int):
    return utcnow() - timedelta(days=days) if days else None


def flows(db: Session, days: int = 30, scope: str = "all") -> dict:
    """Journal money by area and role over the period: gains, spend, fees, transfers."""
    is_contract = WalletJournal.ref_type.like("contract%")
    ctx = func.coalesce(func.iif(is_contract, WalletJournal.context_id, None), 0)
    q = select(WalletJournal.ref_type, WalletJournal.owner_type, func.sum(WalletJournal.amount),
               func.count(), ctx).group_by(WalletJournal.ref_type, WalletJournal.owner_type, ctx)
    since = _since(days)
    if since is not None:
        q = q.where(WalletJournal.date >= since)
    if scope != "all":
        q = q.where(WalletJournal.owner_type == scope)
    areas: dict[str, dict] = {a: {"area": a, "gain": 0.0, "spend": 0.0, "fees": 0.0, "net": 0.0, "n": 0}
                              for a in AREA_ORDER}
    fees: dict[str, float] = defaultdict(float)
    owner: dict[str, dict[str, float]] = {"character": defaultdict(float), "corporation": defaultdict(float)}
    got = list(db.execute(q))
    kinds = contract_kinds(db, [c for *_r, c in got])
    for ref, otype, amount, n, cid in got:
        area, role = area_of(ref, cid, kinds)
        amount = float(amount or 0.0)
        row = areas[area]
        row["n"] += n
        if role == "transfer":
            row["net"] += amount
            continue
        if role == "fee":
            row["fees"] += -amount
            fees[ref] += -amount
            owner[otype]["fees"] += -amount
        elif amount >= 0:
            row["gain"] += amount
            owner[otype]["gain"] += amount
        else:
            row["spend"] += -amount
        row["net"] += amount
    rows = [r for r in areas.values() if r["n"]]
    gain = sum(r["gain"] for r in rows if r["area"] != TRANSFER)
    spend = sum(r["spend"] for r in rows if r["area"] != TRANSFER)
    feesum = sum(r["fees"] for r in rows if r["area"] != TRANSFER)
    for r in rows:
        r["share"] = (r["gain"] / gain) if gain and r["area"] != TRANSFER else 0.0
    net = sum(r["net"] for r in rows if r["area"] != TRANSFER)
    return {"areas": rows, "gain": gain, "spend": spend, "fees": feesum, "net": net,
            "transfers": sum(r["net"] for r in rows if r["area"] == TRANSFER),
            "fee_types": sorted(({"ref": k, "name": nice(k), "area": classify(k)[0], "amount": v}
                                 for k, v in fees.items()), key=lambda r: -r["amount"]),
            "owner": {k: dict(v) for k, v in owner.items()},
            "fee_pct": (feesum / gain * 100) if gain else 0.0}


def monthly(db: Session, scope: str = "all") -> list[dict]:
    """Gains, fees and net per calendar month, oldest first."""
    month = func.strftime("%Y-%m", WalletJournal.date)
    q = select(month, WalletJournal.ref_type, func.sum(WalletJournal.amount)).group_by(month, WalletJournal.ref_type)
    if scope != "all":
        q = q.where(WalletJournal.owner_type == scope)
    out: dict[str, dict] = {}
    for m, ref, amount in db.execute(q):
        area, role = classify(ref)
        if role == "transfer":
            continue
        row = out.setdefault(m, {"month": m, "gain": 0.0, "fees": 0.0, "spend": 0.0})
        amount = float(amount or 0.0)
        if role == "fee":
            row["fees"] += -amount
        elif amount >= 0:
            row["gain"] += amount
        else:
            row["spend"] += -amount
    for r in out.values():
        r["net"] = r["gain"] - r["fees"] - r["spend"]
    rows = [out[k] for k in sorted(out)]
    top = max((max(r["gain"], r["fees"] + r["spend"]) for r in rows), default=0) or 1
    for r in rows:
        r["gain_pct"] = r["gain"] / top * 100
        r["cost_pct"] = (r["fees"] + r["spend"]) / top * 100
    return rows


def career(db: Session, pts: list[dict]) -> dict:
    """Headline facts over everything tracked."""
    first = db.scalar(select(func.min(WalletJournal.date)))
    allf = flows(db, 0)
    best = max(pts, key=lambda p: p["total"], default=None)
    daily = {}
    for d, amount in db.execute(select(func.strftime("%Y-%m-%d", WalletJournal.date), func.sum(WalletJournal.amount))
                                .group_by(func.strftime("%Y-%m-%d", WalletJournal.date))):
        daily[d] = amount
    best_day = max(daily.items(), key=lambda kv: kv[1], default=None)
    return {"since": first, "gain": allf["gain"], "fees": allf["fees"], "fee_pct": allf["fee_pct"], "net": allf["net"],
            "peak": best["total"] if best else 0.0, "peak_on": best["date"] if best else None,
            "best_day": best_day, "lines": db.scalar(select(func.count()).select_from(WalletJournal)) or 0}


ORDERS_MAX, TRADES_MAX = 500, 1000            # with "Load older"
# What the page draws at first: it shows ten rows at a time, so sending a thousand made it a
# megabyte for nothing. Orders still open are always all there, whatever their age.
ORDERS_SHOWN, TRADES_SHOWN, JOURNAL_SHOWN = 100, 200, 100
JOURNAL_MAX = 500


def journal(db: Session, days: int = 30, scope: str = "all", limit: int = JOURNAL_SHOWN) -> list[dict]:
    chars, corps = names(db)
    q = select(WalletJournal).order_by(WalletJournal.date.desc(), WalletJournal.id.desc()).limit(limit)
    since = _since(days)
    if since is not None:
        q = q.where(WalletJournal.date >= since)
    if scope != "all":
        q = q.where(WalletJournal.owner_type == scope)
    lines = list(db.scalars(q))
    kinds = contract_kinds(db, [j.context_id for j in lines if j.ref_type.startswith("contract")])
    out = []
    for j in lines:
        area, role = area_of(j.ref_type, j.context_id, kinds)
        who = chars.get(j.owner_id) if j.owner_type == "character" else corps.get(j.owner_id)
        out.append({"date": j.date, "who": who or str(j.owner_id), "type": j.owner_type, "area": area, "role": role,
                    "ref": nice(j.ref_type), "amount": j.amount, "text": j.description or ""})
    return out


# ------------------------------------------------------------------ orders and trades

SIDES = (("all", "All"), ("buy", "Buy"), ("sell", "Sell"))


def _matching_types(db: Session, item: str) -> tuple[set[int], dict[int, str]]:
    """The items ever ordered or traded whose name has every word asked for, and all their names."""
    from app.services.assets import type_names
    ids = set(db.scalars(select(OrderRecord.type_id).distinct())) | set(db.scalars(select(WalletTransaction.type_id).distinct()))
    named = type_names(db, ids)
    words = item.lower().split()
    return {t for t in ids if all(w in named.get(t, f"type {t}").lower() for w in words)}, named


def _places(db: Session, ids) -> dict[int, str]:
    ids = {i for i in ids if i}
    return {loc.location_id: loc.name for loc in db.scalars(select(Location).where(Location.location_id.in_(ids)))
            if loc.name}


def dealings(db: Session, item: str = "", side: str = "all", scope: str = "all", more: bool = False) -> dict:
    """The orders and trades kept, newest first, for one item name and side. All time: the
    page's period doesn't apply, because this is where an old order is looked for. Every
    order still open, then the newest closed ones and the newest trades: a first screenful
    (ORDERS_SHOWN, TRADES_SHOWN), or with `more` as many as the page ever drew."""
    chars, corps = names(db)
    types, named = _matching_types(db, item)

    def pick(q, model):
        if item.strip():
            q = q.where(model.type_id.in_(types))
        if side in ("buy", "sell"):
            q = q.where(model.is_buy.is_(side == "buy"))
        return q.where(model.owner_type == scope) if scope != "all" else q

    # Bought or sold on the spot: EVE files it as an order that lasts 0 days, filled the moment it
    # is placed. Nobody waited on it, so it is a trade and not an order of yours.
    lasting = OrderRecord.duration > 0

    def who(otype, oid):
        return (chars if otype == "character" else corps).get(oid) or str(oid)

    T = WalletTransaction
    cap_o, cap_t = (ORDERS_MAX, TRADES_MAX) if more else (ORDERS_SHOWN, TRADES_SHOWN)
    newest = (OrderRecord.placed.desc(), OrderRecord.order_id.desc())
    still_open = list(db.scalars(pick(select(OrderRecord), OrderRecord).where(lasting, OrderRecord.state == "open").order_by(*newest)))
    closed = list(db.scalars(pick(select(OrderRecord), OrderRecord).where(lasting, OrderRecord.state != "open")
                             .order_by(*newest).limit(cap_o)))
    orders = sorted(still_open + closed, key=lambda o: (o.placed, o.order_id), reverse=True)
    n_orders = db.scalar(pick(select(func.count()).select_from(OrderRecord), OrderRecord).where(lasting)) or 0
    last = func.max(T.date).label("last")
    trades = list(db.execute(pick(select(T.owner_type, T.owner_id, T.division, T.type_id, T.is_buy, T.unit_price, T.location_id,
                                         last, func.sum(T.quantity).label("qty"), func.count().label("n")), T)
                             .group_by(func.strftime("%Y-%m-%d", T.date), T.owner_type, T.owner_id, T.division, T.type_id,
                                       T.is_buy, T.unit_price, T.location_id)
                             .order_by(last.desc()).limit(cap_t + 1)))
    more_trades = len(trades) > cap_t          # one more than drawn was there: older ones exist
    trades = trades[:cap_t]
    # On-the-spot deals from before the trades were kept (ESI gives 30 days of trades but 90 of
    # orders) are known only from the order: listed with the trades, at the most the order paid.
    spot = [o for o in db.scalars(pick(select(OrderRecord), OrderRecord).where(OrderRecord.duration <= 0))
            if o.volume_total > o.volume_remain]
    seen: dict[tuple, list[datetime]] = defaultdict(list)
    for ot, oid, typ, buy, at in db.execute(select(T.owner_type, T.owner_id, T.type_id, T.is_buy, T.date)
                                            .where(T.type_id.in_({o.type_id for o in spot}))):
        seen[(ot, oid, typ, buy)].append(_aware(at))
    spot = [o for o in spot if not any(abs(d - o.placed) <= timedelta(minutes=2) for d in seen.get((o.owner_type, o.owner_id, o.type_id, o.is_buy), ()))]
    where = _places(db, {o.location_id for o in orders + spot} | {t.location_id for t in trades})

    # When an order was last filled: ESI doesn't say, but the trades at its price do.
    fills: dict[tuple, list[datetime]] = defaultdict(list)
    for ot, oid, typ, buy, price, at in db.execute(select(T.owner_type, T.owner_id, T.type_id, T.is_buy, T.unit_price, T.date)
                                                   .where(T.type_id.in_({o.type_id for o in orders}))):
        fills[(ot, oid, typ, buy, round(price, 2))].append(_aware(at))
    rows = []
    for o in orders:
        until = o.closed_at or utcnow()
        hits = [d for d in fills.get((o.owner_type, o.owner_id, o.type_id, o.is_buy, round(o.price, 2)), ())
                if o.placed <= d <= until]
        done = o.volume_total - o.volume_remain
        traded = max(hits) if hits and done else None
        rows.append({"o": o, "name": named.get(o.type_id, f"Type {o.type_id}"), "who": who(o.owner_type, o.owner_id),
                     "by": chars.get(o.character_id or 0, ""), "where": where.get(o.location_id, str(o.location_id)),
                     "done": done, "pct": done / o.volume_total * 100 if o.volume_total else 0, "value": done * o.price,
                     "traded": traded, "closed": (traded or o.closed_at) if o.state == "filled" else o.closed_at,
                     "repriced": o.issued > o.placed})
    lines = [{"at": _aware(t.last), "type_id": t.type_id, "name": named.get(t.type_id, f"Type {t.type_id}"), "buy": t.is_buy,
              "who": who(t.owner_type, t.owner_id) + (f" · division {t.division}" if t.owner_type == "corporation" else ""),
              "where": where.get(t.location_id, str(t.location_id or "—")), "price": t.unit_price, "qty": int(t.qty),
              "n": t.n, "total": t.unit_price * int(t.qty)} for t in trades]
    lines += [{"at": o.placed, "type_id": o.type_id, "name": named.get(o.type_id, f"Type {o.type_id}"), "buy": o.is_buy,
               "who": who(o.owner_type, o.owner_id), "where": where.get(o.location_id, str(o.location_id)), "price": o.price,
               "qty": o.volume_total - o.volume_remain, "n": 1, "total": o.price * (o.volume_total - o.volume_remain)} for o in spot]
    lines.sort(key=lambda x: x["at"], reverse=True)
    more_trades = more_trades or len(lines) > cap_t
    lines = lines[:cap_t]
    sums = []
    if item.strip():
        for buy, qty, isk, at in db.execute(pick(select(T.is_buy, func.sum(T.quantity), func.sum(T.quantity * T.unit_price),
                                                        func.max(T.date)), T).group_by(T.is_buy)):
            sums.append({"buy": buy, "qty": int(qty), "isk": isk, "avg": isk / qty if qty else 0, "at": _aware(at)})
        sums.sort(key=lambda s: not s["buy"])
        if len({t for t in types}) != 1:
            for s in sums:
                s["avg"] = None                # an average over different items says nothing
    return {"orders": rows, "n_orders": n_orders, "trades": lines, "sums": sums,
            "open_orders": len(still_open), "more_orders": n_orders > len(rows), "more_trades": more_trades,
            "orders_since": db.scalar(select(func.min(OrderRecord.placed)).where(lasting)), "sums_since": db.scalar(select(func.min(T.date))), "trades_since": min((d for d in (db.scalar(select(func.min(T.date))), *(o.placed for o in spot)) if d), key=_aware, default=None)}


def corp_copies(db: Session) -> dict:
    """What linked characters paid to copy the blueprint corporation's blueprints: the
    "copying" lines of their own wallets whose job is one of that corporation's copy jobs.
    Characters are the linked ones in that corporation (orchard.corp), so an alt
    corporation's characters never count. A copying line whose job is the character's own
    (a personal blueprint) is left out; one whose job the app never saw is shown apart as
    unmatched, not counted. Goes back as far as the journal has been kept.
    -> {corp, chars: [{id, name, isk, jobs}], months: [{month, isk, jobs, by: {id: isk}}],
        isk, jobs, since, own: {isk, n}, unmatched: {isk, n}}"""
    from app.models import Character, CherryCopyLog, JobHistory
    from app.services import orchard
    corp_id, corp_name = orchard.corp(db)
    out = {"corp": corp_name, "chars": [], "months": [], "isk": 0.0, "jobs": 0, "since": None,
           "own": {"isk": 0.0, "n": 0}, "unmatched": {"isk": 0.0, "n": 0}}
    mains = {c.character_id: c.name for c in db.scalars(select(Character).where(Character.corporation_id == corp_id))} if corp_id else {}
    if not mains:
        return out
    lines = list(db.scalars(select(WalletJournal).where(
        WalletJournal.owner_type == "character", WalletJournal.owner_id.in_(list(mains)),
        WalletJournal.ref_type == "copying").order_by(WalletJournal.date)))
    ids = {ln.context_id for ln in lines if ln.context_id}
    corp_jobs: set[int] = set()
    own_jobs: set[int] = set()
    if ids:
        corp_jobs |= set(db.scalars(select(CherryCopyLog.job_id).where(CherryCopyLog.corporation_id == corp_id, CherryCopyLog.job_id.in_(ids))))
        for jid, owner_type, owner_id in db.execute(select(JobHistory.job_id, JobHistory.owner_type, JobHistory.owner_id)
                                                    .where(JobHistory.job_id.in_(ids))):
            (corp_jobs if owner_type == "corporation" and owner_id == corp_id else own_jobs).add(jid)
    per = {cid: {"id": cid, "name": name, "isk": 0.0, "jobs": 0} for cid, name in mains.items()}
    months: dict[str, dict] = {}
    for ln in lines:
        paid = -(ln.amount or 0.0)
        if ln.context_id in corp_jobs:
            c = per[ln.owner_id]
            c["isk"] += paid
            c["jobs"] += 1
            m = months.setdefault(ln.date.strftime("%Y-%m"), {"month": ln.date.strftime("%Y-%m"), "isk": 0.0, "jobs": 0, "by": {}})
            m["isk"] += paid
            m["jobs"] += 1
            m["by"][ln.owner_id] = m["by"].get(ln.owner_id, 0.0) + paid
            out["since"] = out["since"] or ln.date
        else:
            b = out["own"] if ln.context_id in own_jobs else out["unmatched"]
            b["isk"] += paid
            b["n"] += 1
    out["chars"] = sorted(per.values(), key=lambda c: (-c["isk"], c["name"].lower()))
    out["months"] = sorted(months.values(), key=lambda m: m["month"], reverse=True)
    out["isk"] = sum(c["isk"] for c in per.values())
    out["jobs"] = sum(c["jobs"] for c in per.values())
    return out
