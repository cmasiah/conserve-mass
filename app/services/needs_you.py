"""Home's "Needs you" list: one row for each thing waiting on you, with one place to go.

The rows come from the same figures the Build page draws (routes.planner.build_ctx), plus the
few counts the side menu already keeps. They are plain text and numbers, so the list can be
kept for a short while: Home reloads itself every two minutes and must stay fast.
"""
from __future__ import annotations

import time

from app.utils import fmt_isk

KEEP_SECONDS = 45                       # a list built this recently is shown again as it is
_kept: dict[tuple, tuple] = {}             # key -> (when, the list, the tables it rests on, their write count)


def _s(n: int) -> str:
    return "" if n == 1 else "s"


def _row(kind: str, text: str, href: str, chip: str, tone: str = "front", tip: list | None = None) -> dict:
    return {"kind": kind, "text": text, "href": href, "chip": chip, "tone": tone, "tip": tip}


def jobs(db) -> dict:
    """{ready, running}: a job whose end has passed counts as ready, whatever ESI still says."""
    from sqlalchemy import select
    from app.db import utcnow
    from app.models import IndustryJob
    now = utcnow()
    ready = running = 0
    for status, end in db.execute(select(IndustryJob.status, IndustryJob.end_date)):
        end = end if end.tzinfo else end.replace(tzinfo=now.tzinfo)
        if status == "ready" or end <= now:
            ready += 1
        else:
            running += 1
    return {"ready": ready, "running": running}


def industry_rows(ctx: dict, jobs: dict) -> list[dict]:
    """What the build on your list, your started builds and your jobs are waiting for."""
    rows: list[dict] = []
    if jobs.get("ready"):
        rows.append(_row("Deliver", f"{jobs['ready']} job{_s(jobs['ready'])} finished", "/industry/jobs", "Jobs"))
    res, gate, ladder = ctx.get("res"), ctx.get("gate") or {}, ctx.get("ladder") or {}
    if res:
        if ladder.get("unpriced"):
            n = len(ladder["unpriced"])
            rows.append(_row("Price", f"{n} product{_s(n)} with no sale price", "/industry/build/sell", "Sell"))
        if ladder.get("unpriced_mats"):
            n = len(ladder["unpriced_mats"])
            rows.append(_row("Price", f"{n} material{_s(n)} with no price · profit held",
                             "/industry/build/settings#st-buying", "Settings"))
        bps = gate.get("bps") or []
        if bps:
            rows.append(_row("Blueprints", f"{len(bps)} short · {sum(b['short_runs'] for b in bps)} runs",
                             "/industry/build/blueprints", "Blueprints", "cap"))
        if gate.get("buy_n"):
            rows.append(_row("Buy", f"{gate['buy_n']} items · {fmt_isk(res.material_cost)}", "/industry/build/buy", "Buy"))
        moves = len(gate.get("hauls") or []) + len(gate.get("moves") or [])
        if moves:
            fuel = f" · {fmt_isk(res.haul_cost)} fuel" if res.haul_cost else ""
            rows.append(_row("Haul", f"{moves} to move{fuel}", "/industry/build/haul", "Haul"))
        if gate.get("ready"):
            waves = len(ctx.get("waves") or [])
            rows.append(_row("Start", f"Everything is on hand · {waves} wave{_s(waves)}", "/industry/build/build",
                             "Build", "ok"))
    for b in ctx.get("started") or []:
        if b.get("done"):
            continue
        p, a = b["p"], b["a"]
        rows.append(_row("Install", f"{p['pct']}% · {b['name']}", "/industry/build/build", "Build", "",
                         [b["name"], [["Started", b["at"][:10], ""], ["Jobs installed", f"{p['installed']} / {p['runs']}", "runs"],
                                      ["Still to install", p["jobs_left"], "kinds of job"],
                                      ["Job fees paid", fmt_isk(a["fees"]), ""]]]))
    short = [t for t in ctx.get("targets") or [] if t.get("short")]
    if short:
        rows.append(_row("Restock", f"{len(short)} item{_s(len(short))} under what you keep", "/industry/build/buy", "Buy"))
    fee = ctx.get("fee") or {}
    if fee.get("jobs") and abs(fee.get("off_pct") or 0) > 2:
        side = "over" if fee["off_pct"] > 0 else "under"
        rows.append(_row("Fees", f"Predicted fees are {abs(fee['off_pct']):.1f}% {side} what the game charged",
                         "/industry/build/settings", "Settings", "cap",
                         ["Fee check", [["Jobs", fee["jobs"], ""], ["Paid", fmt_isk(fee["paid"]), ""],
                                        ["Predicted", fmt_isk(fee["predicted"]), ""]]]))
    return rows


def other_rows(db, hauling) -> list[dict]:
    """Contracts and blueprint requests: the counts the side menu shows, said in full."""
    from app.services import hauls, orchard
    rows: list[dict] = []
    waiting = hauls.waiting_count(db)
    if waiting:
        rows.append(_row("Accept", f"{waiting} contract{_s(waiting)} waiting on you", "/contracts", "Contracts"))
    if hauling is not None and hauling.expiring_24h:
        n = hauling.expiring_24h
        rows.append(_row("Expiring", f"{n} courier{_s(n)} expire{'s' if n == 1 else ''} within a day",
                         "/contracts?status=outstanding", "Contracts", "cap"))
    asked = orchard.pending_count(db)
    if asked:
        rows.append(_row("Orchard", f"{asked} blueprint request{_s(asked)} waiting", "/cherry", "Orchard"))
    from app.services import game_feeds
    return game_feeds.open_rows(db) + rows          # the game's own notifications lead: fuel, attacks, moons


def step_track(ctx: dict) -> dict | None:
    """The six steps of the build on your list, with what each is waiting on; None with no
    build. {status, todo, next}: what partials/build/track.html draws."""
    res, gate = ctx.get("res"), ctx.get("gate") or {}
    if not res:
        return None
    moves = len(gate.get("hauls") or []) + len(gate.get("moves") or [])
    todo = {"blueprints": len(gate.get("bps") or []), "buy": gate.get("buy_n") or 0, "haul": moves}
    nxt = "build"
    for k in ("haul", "buy", "blueprints"):
        if todo[k]:
            nxt = k
    units, waves = ctx.get("units") or [], ctx.get("waves") or []
    profit = (ctx.get("ladder") or {}).get("profit")
    status = {"plan": f"{len(units)} product{_s(len(units))}",
              "blueprints": f"{todo['blueprints']} short" if todo["blueprints"] else "Covered",
              "buy": f"{todo['buy']} to buy" if todo["buy"] else "Stocked",
              "haul": f"{todo['haul']} to move" if todo["haul"] else "Nothing",
              "build": f"{len(waves)} wave{_s(len(waves))}",
              "sell": fmt_isk(profit) if profit is not None else "Set a price"}
    return {"status": status, "todo": todo, "next": nxt}


def build(db, ctx: dict, jobs: dict, hauling=None) -> dict:
    """{rows, track, started, least}: the list, the step track and how the started builds stand."""
    started = [b for b in ctx.get("started") or []]
    return {"rows": other_rows(db, hauling) + industry_rows(ctx, jobs), "track": step_track(ctx),
            "started": len(started), "least": min((b["p"]["pct"] for b in started), default=None)}


# What the list rests on besides what building it reads: the hauling figures are worked out
# before the list is (so their tables are not seen being read), and a build's own inputs.
RESTS_ON = frozenset({"contracts", "contract_items", "contract_events", "bulk_jobs", "bulk_pickups", "bulk_returns",
                      "bulk_return_items", "bulk_costs", "orchard_orders", "orchard_order_lines", "orchard_marks",
                      "orchard_members", "game_notifications", "industry_job_history", "cherry_contracts",
                      "cherry_contract_items", "cherry_items", "cherry_boxes", "jump_pilots", "customers",
                      "hv2_customer_groups", "hv2_group_members", "locations", "build_sales"})


# Read while the list is built, but only for "synced 3 minutes ago" marks: every sync writes
# it, and the list is rebuilt within KEEP_SECONDS anyway, so it does not count as a change.
QUIET = frozenset({"sync_state"})


def kept(key: tuple, make) -> dict:
    """make() at most once every KEEP_SECONDS for this key (the account). The list remembers
    the tables it was built from: a saved change to any of those builds it again at once,
    while a write somewhere else (a sync mark, a token, a wallet line) leaves it standing."""
    from app.db import reads, write_generation
    from app.services import mfg
    now = time.monotonic()
    hit = _kept.get(key)
    if hit is not None and now - hit[0] < KEEP_SECONDS and write_generation(hit[2]) == hit[3]:
        return hit[1]
    before = write_generation()
    with reads() as seen:
        value = make()
    tables = (frozenset(seen) - QUIET) | RESTS_ON | mfg.RESTS_ON
    if write_generation() == before:                 # nothing was written while it was built
        if len(_kept) > 64:
            _kept.clear()
        _kept[key] = (now, value, tables, write_generation(tables))
    return value


def forget() -> None:
    _kept.clear()
