"""Your planet scan sheets: Google sheets with one line a planet and a column for each raw, or
with a tab a constellation and a block a planet. You paste a link once; the app reads it itself
and keeps its own copy (PiScan). On top of that: what every planet you don't use yet could make, and which ones fit a pilot's free slots."""
from __future__ import annotations

import csv
import html
import io
import json
import re
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlsplit

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models import MapSystem, PiScan, Setting
from app.services import jump, pi, pi_page
from app.services.pi_compare import FOUND

KEY = "pi:scan"                         # {"sheets": [{"id", "gid", "title", "at", "planets", "unknown"}]}
MAX_BYTES = 8_000_000
MAX_TABS = 60
RAWS = tuple(dict.fromkeys(pi.RAW_OF.values()))
HEADS = 14                              # extractor heads on a planet, when none of yours says
PER_HEAD = 24.0                         # raw an hour a head brings per point of density on a 4 day program, when none of yours says
P1_AN_HOUR = 240                        # six basic factories
P2_AN_HOUR = 10                         # two advanced factories
JUMPS = (2, 3, 5, 8, 12)


# ------------------------------------------------------------------ reading the sheet

def link_ids(link: str) -> tuple[str, str]:
    """(sheet id, tab id) of a Google Sheets link. Raises ValueError for anything else."""
    u = urlsplit((link or "").strip())
    m = re.match(r"/spreadsheets/(?:u/\d+/)?d/([A-Za-z0-9_-]{20,100})(?:/|$)", u.path)
    if u.scheme != "https" or u.hostname != "docs.google.com" or not m:
        raise ValueError("That is not a Google Sheets link")
    g = re.search(r"(?:^|[&#?])gid=(\d{1,20})", f"{u.fragment}&{u.query}")
    return m.group(1), g.group(1) if g else "0"


def _ours(url: httpx.URL) -> bool:
    host = url.host or ""
    return url.scheme == "https" and (host == "docs.google.com" or host.endswith(".googleusercontent.com"))


def _get(web: httpx.Client, path: str, params: dict, kind: str) -> str:
    """One page of a sheet. Raises ValueError with what to do when it can't be read."""
    url = httpx.URL("https://docs.google.com/spreadsheets/d/" + path, params=params)
    for _ in range(4):
        with web.stream("GET", url) as r:
            if r.is_redirect:
                url = r.url.join(r.headers.get("location", ""))
                if not _ours(url):                        # sent to the log-in page
                    raise ValueError("Google asks for a log-in: share the sheet with anyone who has the link")
                continue
            if r.status_code != 200 or kind not in r.headers.get("content-type", ""):
                break
            got = bytearray()
            for part in r.iter_bytes():
                got += part
                if len(got) > MAX_BYTES:
                    raise ValueError("That sheet is too big")
            return got.decode("utf-8", "replace")
    raise ValueError("Google did not give the sheet: check the link and that it is shared")


def read(sheet: str, gid: str) -> tuple[str, list[dict]]:
    """(title, planets) of a sheet. A list of planets is the linked tab alone; planets in
    blocks are spread over the tabs, so then every tab is read."""
    def tab(g: str) -> str:
        return _get(web, f"{sheet}/gviz/tq", {"tqx": "out:csv", "gid": g}, "csv")
    try:
        with httpx.Client(timeout=40, headers={"User-Agent": "conserve-mass-ops"}) as web:
            page = _get(web, f"{sheet}/htmlview", {}, "html")
            m = re.search(r"<title>([^<]{1,200})</title>", page)
            title = html.unescape(m.group(1)).removesuffix(" - Google Drive").removesuffix(" - Google Sheets").strip()[:60] if m else "Sheet"
            first = tab(gid)
            if _heading(_rows(first)) is not None:
                return title, parse(first)
            tabs = list(dict.fromkeys(re.findall(r'items\.push\(\{name: "[^"]*".{0,400}?gid: "(\d{1,20})"', page)))[:MAX_TABS]
            out: dict[tuple[str, int], dict] = {}
            for g in tabs or [gid]:
                for p in blocks(first if g == gid else tab(g)):
                    out.setdefault((p["system"].lower(), p["number"]), p)
    except httpx.HTTPError as e:
        raise ValueError("Google did not answer, try again") from e
    if not out:
        raise ValueError("No planets on that sheet")
    return title, list(out.values())


def _rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text)))


def _heading(rows: list[list[str]]) -> int | None:
    """The line that names the columns of a list of planets."""
    return next((i for i, r in enumerate(rows[:40]) if {"system", "planet"} <= {c.strip().lower() for c in r}), None)


PLANET = re.compile(r"(?:([IVX]+)\s*-\s*)?(?:.*-\s*)?(" + "|".join(pi.PLANET_TYPES) + ")", re.I)
NUMERAL = {pi.roman(n): n for n in range(1, 40)}


def blocks(text: str) -> list[dict]:
    """The planets of a tab laid out in blocks: a line with the system and "I - Barren", "II - Gas"
    over every second column, then a line a raw with its density beside it. Headings are typed
    by hand: one without a number, or with one already taken, counts by its place in the line,
    and the raws say what kind of planet it is."""
    out, cols = [], {}
    lower = {raw.lower(): raw for raw in RAWS}
    kinds = {frozenset(v): k for k, v in FOUND.items()}
    for r in _rows(text):
        heads = [(i, m) for i, c in enumerate(r) if i > 1 and (m := PLANET.fullmatch(c.strip()))]
        if heads:
            system, cols, taken = r[1].strip()[:64], {}, set()
            for i, m in heads if system else ():
                n = NUMERAL.get((m.group(1) or "").upper())
                if not n or n in taken:
                    n = (i - 2) // 2 + 1
                if n not in taken:
                    taken.add(n)
                    cols[i] = {"system": system, "number": n, "kind": m.group(2).lower(), "tax": None, "owner": "", "density": {}}
                    out.append(cols[i])
            continue
        for i, p in cols.items():
            raw = lower.get(r[i].strip().lower()) if i + 1 < len(r) else None
            if raw and (n := _num(r[i + 1])):
                p["density"][raw] = n
    for p in out:
        p["kind"] = kinds.get(frozenset(p["density"]), p["kind"])
    return [p for p in out if p["density"]]


def _num(v: str) -> float | None:
    try:
        n = float(v.replace(",", "").replace("%", "").strip())
    except ValueError:
        return None
    return n if 0 <= n < 1e7 else None


def parse(text: str) -> list[dict]:
    """The planets on the sheet: {system, number, kind, tax, owner, density: {raw: n}}. Columns
    are found by their names, so their order does not matter; a raw named twice counts once."""
    rows = _rows(text)
    at = _heading(rows)
    if at is None:
        raise ValueError("No System and Planet columns on that tab")
    head = [c.strip().lower() for c in rows[at]]

    def col(*names: str) -> int | None:
        return next((i for n in names for i, c in enumerate(head) if c.startswith(n)), None)
    raws = {raw: i for raw in RAWS if (i := next((i for i, c in enumerate(head) if c.endswith(raw.lower())), None)) is not None}
    if len(raws) < 5:
        raise ValueError("No raw material columns on that tab")
    c_sys, c_num, c_kind, c_tax, c_owner = head.index("system"), head.index("planet"), col("type"), col("poco tax", "tax"), col("poco owner", "owner")

    def cell(r: list[str], i: int | None) -> str:
        return r[i].strip() if i is not None and i < len(r) else ""
    out, seen = [], set()
    for r in rows[at + 1:]:
        system, number, kind = cell(r, c_sys), _num(cell(r, c_num)), cell(r, c_kind).lower()
        if not system or not number or number > 60 or kind not in pi.PLANET_TYPES or (system, number) in seen:
            continue
        density = {raw: n for raw, i in raws.items() if (n := _num(cell(r, i)))}
        if not density:
            continue
        seen.add((system, number))
        tax = _num(cell(r, c_tax))
        out.append({"system": system, "number": int(number), "kind": kind, "tax": tax if tax is not None and tax <= 100 else None,
                    "owner": cell(r, c_owner)[:64], "density": density})
    if not out:
        raise ValueError("No planets on that tab")
    return out


def status(db: Session) -> list[dict]:
    """The sheets read so far, oldest first."""
    return [{**x, "at": datetime.fromisoformat(x["at"])} for x in pi._json_setting(db, KEY).get("sheets") or []]


def _keep(db: Session, sheets: list[dict]) -> None:
    row = db.get(Setting, KEY) or Setting(key=KEY, value="")
    row.value = json.dumps({"sheets": [{**x, "at": x["at"].isoformat()} for x in sheets]})
    db.add(row)


def store(db: Session, sheet: str, gid: str, title: str, planets: list[dict], now: datetime) -> None:
    """Keep these planets instead of the ones this sheet gave before; other sheets stay."""
    ids = {n.lower(): i for i, n in db.execute(select(MapSystem.system_id, MapSystem.name).where(
        func.lower(MapSystem.name).in_({p["system"].lower() for p in planets})))}
    known = [p for p in planets if p["system"].lower() in ids]
    if not known:
        raise ValueError("None of its systems are on the star map")
    db.execute(delete(PiScan).where(PiScan.sheet == sheet))
    db.add_all(PiScan(system_id=ids[p["system"].lower()], number=p["number"], sheet=sheet, kind=p["kind"], tax=p["tax"], owner=p["owner"],
                      density=json.dumps(p["density"])) for p in known)
    new = {"id": sheet, "gid": gid, "title": title, "at": now, "planets": len(known), "unknown": len(planets) - len(known)}
    was = status(db)
    _keep(db, [new if x["id"] == sheet else x for x in was] if any(x["id"] == sheet for x in was) else [*was, new])


def drop(db: Session, sheet: str) -> None:
    db.execute(delete(PiScan).where(PiScan.sheet == sheet))
    _keep(db, [x for x in status(db) if x["id"] != sheet])


def agreement(db: Session) -> dict | None:
    """How far your sheets say the same: planets on more than one, and how many of those differ
    by more than three points on a raw (or on the kind of planet)."""
    by: dict[tuple[int, int], list] = defaultdict(list)
    for sid, n, kind, d in db.execute(select(PiScan.system_id, PiScan.number, PiScan.kind, PiScan.density)):
        by[(sid, n)].append((kind, json.loads(d)))
    both = [v for v in by.values() if len(v) > 1]
    if not both:
        return None
    return {"planets": len(by), "both": len(both), "off": sum(1 for v in both for a, b in [v[:2]] if a[0] != b[0] or any(abs(a[1][x] - b[1][x]) > 3 for x in a[1].keys() & b[1].keys()))}


# ------------------------------------------------------------------ what a planet could make

def per_head(cols: list[dict], scans: dict[tuple[int, int], dict], days: int) -> tuple[float, int, int]:
    """(raw an hour one head brings per point of density on programs this long, heads on a
    planet, how many of your own extractors say so). Your own yields, or a common value."""
    ks, heads = [], []
    for c in cols:
        if c["heads"]:
            heads.append(c["heads"])
        scan = scans.get((c["colony"].solar_system_id, c["number"]))
        if not scan:
            continue
        on = defaultdict(int)
        for e in c["extractors"]:
            on[e["product"]] += e["heads"]
        for a in pi_page.advice(c, days):
            d = scan["density"].get(a["name"])
            if a["gives"] and d and on.get(a["name"]):
                ks.append(a["gives"] / on[a["name"]] / d)
    n = sorted(heads)[len(heads) // 2] if heads else HEADS
    if len(ks) >= 3:
        return sorted(ks)[len(ks) // 2], n, len(ks)

    def average(d: int) -> float:
        cyc = pi_page.cycle_for(d * 24)
        return sum(pi.program(6000, cyc, d * 86400 // cyc)) / d
    return PER_HEAD * average(days) / average(4), n, 0


def offers(density: dict[str, float], recipes: list[dict], k: float, heads: int, tax: float) -> list[dict]:
    """Every P1 and P2 a planet digs up and makes by itself, the best ISK a day first. Heads are
    split so both raws of a P2 come in evenly. recipes: see `digs`."""
    out = []
    for r in recipes:
        d = [density.get(raw) for raw in r["raws"]]
        if not all(d):
            continue
        even = d[0] if len(d) == 1 else d[0] * d[1] / (d[0] + d[1])
        made = k * heads * even / pi.RAW_PER_P1                       # P1 an hour, of each raw
        units = 24 * (min(P1_AN_HOUR, made) if len(d) == 1 else min(P2_AN_HOUR, made / pi.P1_PER_P2))
        net = units * (r["price"] - pi.BASE_COST[r["tier"]] * tax / 100) if r["price"] else None
        out.append({"id": r["id"], "name": r["name"], "tier": r["tier"], "units": units, "net": net, "room": made, "found": list(zip(r["raws"], d))})
    return sorted(out, key=lambda o: (o["net"] is None, -(o["net"] or 0), -o["units"]))


def digs(sch: dict[int, dict], names: dict[int, str], tiers: dict[int, int], price: dict[int, float]) -> list[dict]:
    """The P1 goods, and the P2 goods made of two raws: {id, name, tier, raws, price}."""
    recipe, out = {s["out"]: s for s in sch.values()}, []
    for t, s in recipe.items():
        tier = tiers.get(t, 0)
        if tier == 1:
            raws = [names.get(x) for x in s["in"]]
        elif tier == 2 and all(x in recipe for x in s["in"]):
            raws = [names.get(next(iter(recipe[x]["in"]))) for x in s["in"]]
        else:
            continue
        if len(raws) in (1, 2) and all(raws):
            out.append({"id": t, "name": names.get(t, str(t)), "tier": tier, "raws": raws, "price": price.get(t) or 0})
    return sorted(out, key=lambda r: (-r["tier"], r["name"]))


def scans(db: Session, systems: set[int] | None = None) -> dict[tuple[int, int], dict]:
    """Every scanned planet once. On more than one sheet, the one that also gives its tax counts;
    a raw only the other one has is added."""
    q = select(PiScan)
    if systems is not None:
        q = q.where(PiScan.system_id.in_(systems))
    out: dict[tuple[int, int], dict] = {}
    for s in sorted(db.scalars(q), key=lambda s: (s.tax is None, s.sheet)):
        d = json.loads(s.density or "{}")
        p = out.setdefault((s.system_id, s.number), {"system_id": s.system_id, "number": s.number, "kind": s.kind, "tax": s.tax, "owner": s.owner, "density": d})
        if p["kind"] == s.kind:
            p["density"] = {**d, **p["density"]}
    return out


def free(db: Session, found: dict[tuple[int, int], dict], cols: list[dict], dist: dict[int, int], recipes: list[dict], k: float, heads: int) -> list[dict]:
    """The scanned planets none of your pilots is on, each with what it could make."""
    used = {(c["colony"].solar_system_id, c["number"]) for c in cols}
    names = {i: n for i, n in db.execute(select(MapSystem.system_id, MapSystem.name).where(MapSystem.system_id.in_({s for s, _n in found})))}
    typed = pi._json_setting(db, pi.TAX_KEY)
    out = []
    for key, p in found.items():
        if key in used:
            continue
        tax = pi.tax_rate(typed, 0, p["system_id"], p["tax"])[0]
        made = offers(p["density"], recipes, k, heads, tax)
        if made:
            out.append({**p, "tax": tax, "system": names.get(p["system_id"], str(p["system_id"])), "called": f"{names.get(p['system_id'], p['system_id'])} {pi.roman(p['number'])}",
                        "jumps": dist.get(p["system_id"]), "type_id": pi.PLANET_TYPE_ID[p["kind"]], "offers": made})
    return out


def rank(spot: dict, o: dict) -> tuple:
    """The best ISK first; of planets that earn the same the nearest, then the richest."""
    return o["net"] is None, -round(o["net"] or 0, -3), spot["jumps"] if spot["jumps"] is not None else 99, -o["room"]


def plan(pilots: list[dict], spots: list[dict], short: list[int], deep: int) -> list[dict]:
    """Planets for the pilots with free slots, all of a pilot's in ONE system, so a run is one
    jump in and a tour of its planets. Who has planets stays in the system most of them are in,
    even when nothing is left there (then `picks` is empty). Who has none gets a system with
    room for all their slots, the one worth most. What your builds still lack comes first (one
    planet each), the rest by ISK. Nobody is given a planet twice."""
    left = {(s["system_id"], s["number"]): s for s in spots if s["jumps"] is not None}
    need, out = list(short), []
    for r in sorted(pilots, key=lambda r: (-len(r["colonies"]), r["character"].name)):
        n = r["ready"]["planets"] - len(r["colonies"])
        if n <= 0:
            continue
        by: dict[int, list] = defaultdict(list)
        for key, s in left.items():
            by[key[0]].append(s)
        names: dict[int, list] = defaultdict(list)
        for c in r["colonies"]:
            names[c["colony"].solar_system_id].append(c["system_name"])
        if names:
            home = max(names, key=lambda a: (len(names[a]), len(by[a]), -a))
            system = names[home][0]
        else:
            room = {a: of for a, of in by.items() if of[0]["jumps"] <= deep}
            if not room:
                continue
            home = max(room, key=lambda a: (min(n, len(room[a])), sum(sorted((s["offers"][0]["net"] or 0 for s in room[a]), reverse=True)[:n]), -room[a][0]["jumps"]))
            system = room[home][0]["system"]
        picks = []
        for t in list(need):
            if len(picks) == n:
                break
            fit = [(o["units"], key, o) for key, s in left.items() if key[0] == home for o in s["offers"] if o["id"] == t]
            if fit:
                _u, key, o = max(fit, key=lambda f: f[:2])
                picks.append({"spot": left.pop(key), "make": o, "why": "Builds"})
                need.remove(t)
        rest = sorted((key for key, s in left.items() if key[0] == home and s["offers"][0]["net"]), key=lambda key: rank(left[key], left[key]["offers"][0]))
        for key in rest[:n - len(picks)]:
            s = left.pop(key)
            picks.append({"spot": s, "make": s["offers"][0], "why": ""})
        picks.sort(key=lambda p: p["spot"]["number"])
        out.append({"pilot": r["character"], "free": n, "has": len(r["colonies"]), "flies": r["deluge"]["can_fly"], "picks": picks, "system": system,
                    "jumps": by[home][0]["jumps"] if by[home] else None, "net": sum(p["make"]["net"] or 0 for p in picks)})
    return out


# ------------------------------------------------------------------ the map

def _state(c: dict) -> str:
    """One letter for the map: stopped, full, extracting, or from stock."""
    if c["state"] == "stopped" or c["silent"]:
        return "x"
    return "f" if c["full"] else "e" if any(e["state"] in ("ok", "soon") for e in c["extractors"]) else "s"


def chart(db: Session, cols: list[dict], spots: list[dict], hub: MapSystem | None, dist: dict[int, int], deep: int) -> dict | None:
    """Plain data for the map: the systems within `deep` jumps of the hub and your own, their
    gates, your planets in each and what the unused ones could make."""
    from app.models import MapGate
    mine: dict[int, list[dict]] = defaultdict(list)
    for c in cols:
        made = [c["names"].get(t, "") for t in c["fc"]["made"]] if c["fc"] else []
        mine[c["colony"].solar_system_id].append({
            "n": c["system"], "o": c["number"] or 0, "t": c["planet"], "i": c["planet_id"], "w": c["pilot"].name, "s": _state(c), "m": ", ".join(made) or "—",
            "f": max((s["pct"] for s in c["storage"] if s["kind"] != "command"), default=0), "h": c["runs"] if c["due"] >= 9999 or c["ahead"] else round(c["due"]),
            "d": round(c["day"]["net"]) if c["day"] else None, "u": f"/industry/pi/planet/{c['colony'].character_id}/{c['colony'].planet_id}/window"})
    shown = {s for s, d in dist.items() if d <= deep} | set(mine) | ({hub.system_id} if hub else set())
    rows = {m.system_id: m for m in db.scalars(select(MapSystem).where(MapSystem.system_id.in_(shown)))}
    if not rows:
        return None
    could: dict[int, list[dict]] = defaultdict(list)
    for s in spots:
        o = s["offers"][0]
        could[s["system_id"]].append({"n": pi.roman(s["number"]), "t": s["kind"], "i": s["type_id"], "m": o["name"], "d": round(o["net"]) if o["net"] is not None else None,
                                      "x": " · ".join(f"{raw} {v:g}" for raw, v in o["found"]), "p": s["tax"]})
    flat, ids = all(m.sx is not None and m.sy is not None for m in rows.values()), list(rows)
    idx, nodes = {s: i for i, s in enumerate(ids)}, []
    for sid in ids:
        m = rows[sid]
        node = {"id": sid, "n": m.name, "x": round(m.x / jump.LY_M, 3), "y": round(-m.z / jump.LY_M, 3), "j": dist.get(sid),
                "own": sorted(mine.get(sid, []), key=lambda p: p["o"]), "free": sorted(could.get(sid, []), key=lambda p: -(p["d"] or 0))}
        if flat:
            node["sx"], node["sy"] = round(m.sx / jump.LY_M, 3), round(-m.sy / jump.LY_M, 3)
        nodes.append(node)
    gates = [[idx[a], idx[b]] for a, b in db.execute(select(MapGate.from_id, MapGate.to_id).where(MapGate.from_id.in_(ids), MapGate.to_id.in_(ids))) if a < b]
    return {"nodes": nodes, "gates": gates, "flat": flat, "hub": idx.get(hub.system_id) if hub else None}
