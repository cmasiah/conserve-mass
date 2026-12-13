"""Per-character details for the Characters page tabs: implants, jump clones, attributes
(neural remaps), SP totals and the full skill queue.

Kept as one small JSON blob per character in the settings table (`charinfo:<id>`), since
it's display-only and replaced wholesale on every sync."""
import json
import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.esi import client as esi
from app.esi import resolver
from app.models import Character, CharacterSkill, EntityName, Location, Setting

log = logging.getLogger(__name__)

SCOPE_SKILLS = "esi-skills.read_skills.v1"
SCOPE_IMPLANTS = "esi-clones.read_implants.v1"
SCOPE_CLONES = "esi-clones.read_clones.v1"
ATTRS = ("intelligence", "memory", "perception", "willpower", "charisma")
INFOMORPH_SYNCHRONIZING = 33399     # -1h clone jump cooldown per level
CLONE_JUMP_COOLDOWN_H = 24
LOCATION_LOOKUPS = 10


def _key(cid: int) -> str:
    return f"charinfo:{cid}"


def get(db: Session, cid: int) -> dict:
    row = db.get(Setting, _key(cid))
    try:
        return json.loads(row.value) if row else {}
    except ValueError:
        return {}


def update(db: Session, cid: int, **parts) -> dict:
    data = get(db, cid)
    data.update(parts)
    row = db.get(Setting, _key(cid)) or Setting(key=_key(cid), value="{}")
    row.value = json.dumps(data, default=str)
    db.merge(row)
    return data


def drop(db: Session, cid: int) -> None:
    row = db.get(Setting, _key(cid))
    if row:
        db.delete(row)


def _dt(v):
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


# ------------------------------------------------------------------ sync

async def _fetch(db: Session, key: str, path: str, token: str):
    res = await esi.get_cached_paged(db, key, path, token=token, paged=False)
    return None if res.not_modified else res.data


async def sync_character_info() -> None:
    """Attributes for every skills-tracked character; implants and clones when the token
    has those scopes. ETag-cached, so an unchanged character costs one cheap 304 each."""
    with session_scope() as db:
        chars = [c for c in db.query(Character).all()
                 if c.track_skills and c.token and c.token.is_valid]
        for ch in chars:
            cid, scopes = ch.character_id, ch.token.scope_set
            try:
                token = await esi.access_token(db, cid)
                if SCOPE_SKILLS in scopes:
                    attrs = await _fetch(db, f"attributes:{cid}",
                                         f"/characters/{cid}/attributes", token)
                    if attrs is not None:
                        update(db, cid, attributes=attrs)
                if SCOPE_IMPLANTS in scopes:
                    imps = await _fetch(db, f"implants:{cid}",
                                        f"/characters/{cid}/implants", token)
                    if imps is not None:
                        await resolver.resolve_names(db, set(imps))
                        update(db, cid, implants=imps)
                if SCOPE_CLONES in scopes:
                    clones = await _fetch(db, f"clones:{cid}",
                                          f"/characters/{cid}/clones", token)
                    if clones is not None:
                        update(db, cid, clones=clones)
                        await _name_clone_locations(db, clones, token)
                        await resolver.resolve_names(
                            db, {i for jc in clones.get("jump_clones", [])
                                 for i in jc.get("implants", [])})
                info = get(db, cid)
                names = _names(db, info.get("implants") or [])
                labels = [implant_label(names.get(i, str(i))) for i in info.get("implants") or []]
                track_accelerator(db, cid, effective_attributes(
                    info.get("attributes") or {}, implant_bonus(labels), _others(labels))[3])
                db.commit()
            except (esi.EsiError, esi.NoValidToken) as e:
                log.warning("Implant/clone sync failed for %s: %s", ch.name, e)
                db.commit()


async def _name_clone_locations(db: Session, clones: dict, token: str) -> None:
    budget = resolver.LookupBudget(LOCATION_LOOKUPS)
    ids = [(clones.get("home_location") or {}).get("location_id")]
    ids += [jc.get("location_id") for jc in clones.get("jump_clones", [])]
    for i in dict.fromkeys(i for i in ids if i):
        await resolver.resolve_location(db, i, token, budget)


# ------------------------------------------------------------------ page rows

def _names(db: Session, ids) -> dict[int, str]:
    ids = set(ids)
    if not ids:
        return {}
    return {e.entity_id: e.name for e in db.query(EntityName)
            .filter(EntityName.entity_id.in_(ids))}


def _place(db: Session, location_id) -> str:
    if not location_id:
        return ""
    loc = db.get(Location, location_id)
    return loc.display if loc else f"Location {location_id}"


def implant_rows(db: Session, chars: list[Character], now: datetime | None = None) -> dict:
    now = now or utcnow()
    out = {}
    for ch in chars:
        info = get(db, ch.character_id)
        scopes = ch.token.scope_set if ch.token else set()
        imps = info.get("implants") or []
        names = _names(db, imps)
        clones = info.get("clones") or {}
        jcs = clones.get("jump_clones") or []
        jc_names = _names(db, {i for jc in jcs for i in jc.get("implants", [])})
        attrs = info.get("attributes") or {}
        # Clone jump cooldown: 24h, minus 1h per Infomorph Synchronizing level.
        sync_lvl = 0
        sk = db.get(CharacterSkill, (ch.character_id, INFOMORPH_SYNCHRONIZING))
        if sk:
            sync_lvl = sk.active_level or 0
        last_jump = _dt(clones.get("last_clone_jump_date"))
        jump_ready = (last_jump + timedelta(hours=CLONE_JUMP_COOLDOWN_H - sync_lvl)
                      if last_jump else None)
        next_remap = _dt(attrs.get("accrued_remap_cooldown_date"))
        out[ch.character_id] = {
            "has_implants_scope": SCOPE_IMPLANTS in scopes,
            "has_clones_scope": SCOPE_CLONES in scopes,
            "synced": bool(info),
            "implants": (labels := sorted((implant_label(names.get(i, str(i))) for i in imps),
                                          key=lambda x: (x["order"], x["full"]))),
            "attr_implants": [i for i in labels if i["kind"] == "attribute"],
            "other_implants": [i for i in labels if i["kind"] != "attribute"],
            # All five attribute slots at +5 (Improved): a full +5 set.
            "full_set": {i["attr"] for i in labels if i.get("bonus") == 5} == set(ATTRIBUTE_IMPLANTS.values()),
            **implant_grade([i for i in labels if i["kind"] == "attribute"], len(imps)),
            "attributes": {a: attrs.get(a) for a in ATTRS} if attrs else {},
            "base_attributes": (ea := effective_attributes(attrs, bonus := implant_bonus(labels), _others(labels)))[0],
            "effective": ea[1],
            "implant_bonus": bonus,
            "accelerator": accelerator(info, ea[3], now),
            "bonus_remaps": attrs.get("bonus_remaps", 0) if attrs else None,
            "last_remap": _dt(attrs.get("last_remap_date")),
            "next_remap": next_remap,
            "remap_ready": bool(attrs) and (next_remap is None or next_remap <= now),
            "home": _place(db, (clones.get("home_location") or {}).get("location_id")),
            "jump_clones": [{"name": jc.get("name") or "",
                             "where": _place(db, jc.get("location_id")),
                             "implants": sorted(jc_names.get(i, str(i))
                                                for i in jc.get("implants", [])),
                             "labels": sorted((implant_label(jc_names.get(i, str(i)))
                                               for i in jc.get("implants", [])),
                                              key=lambda x: (x["order"], x["full"]))}
                            for jc in jcs],
            "jump_ready": jump_ready,
            "last_jump": last_jump,
            "sync_level": sync_lvl,
            "can_jump": bool(clones) and (jump_ready is None or jump_ready <= now),
        }
    return out


def skills_checked(db: Session, ids) -> dict[int, datetime]:
    """When ESI last confirmed each character's skills. The skill rows only change when a
    skill does, so their own timestamp says when you last trained something, not when the
    app last looked."""
    from app.models import SyncState
    ids = list(ids)
    rows = db.execute(select(SyncState.key, SyncState.last_success_at)
                      .where(SyncState.key.in_([f"skills:{i}" for i in ids]))).all()
    return {int(k.split(":")[1]): t for k, t in rows if t}


def skill_rows(db: Session, chars: list[Character]) -> dict:
    out = {}
    checked = skills_checked(db, [c.character_id for c in chars])
    for ch in chars:
        info = get(db, ch.character_id)
        skills = db.query(CharacterSkill).filter(
            CharacterSkill.character_id == ch.character_id).all()
        out[ch.character_id] = {
            "total_sp": info.get("total_sp"),
            "unallocated_sp": info.get("unallocated_sp") or 0,
            "count": len(skills),
            "at_v": sum(1 for s in skills if s.trained_level == 5),
            "alpha_limited": sum(1 for s in skills if s.active_level < s.trained_level),
            "updated": checked.get(ch.character_id) or max((s.updated_at for s in skills), default=None),
        }
    return out


def queue_rows(db: Session, chars: list[Character], now: datetime | None = None) -> dict:
    now = now or utcnow()
    skill_attrs = skill_attributes(db)
    out = {}
    for ch in chars:
        entries = [e for e in (get(db, ch.character_id).get("queue") or [])
                   if not e.get("finish") or _dt(e["finish"]) > now]
        names = _names(db, {e["skill_id"] for e in entries})
        rows = [{"name": names.get(e["skill_id"], f"Skill {e['skill_id']}"),
                 "level": e.get("level"), "start": _dt(e.get("start")),
                 "finish": _dt(e.get("finish")), "start_sp": e.get("start_sp"),
                 "end_sp": e.get("end_sp")} for e in entries]
        rate = training_rate(rows)
        cur = rows[0] if rows else None
        pct = None
        if cur and cur["start"] and cur["finish"] and cur["finish"] > cur["start"]:
            pct = max(0.0, min(1.0, (now - cur["start"]) / (cur["finish"] - cur["start"])))
        paused = bool(rows) and not cur["finish"]
        ends = rows[-1]["finish"] if rows and all(r["finish"] for r in rows) else None
        # The skill in training: how much of its own training time is left. Under 5% (or
        # an hour) it's about to finish and gets animated.
        left = (cur["finish"] - now) if cur and cur["finish"] else None
        soon = bool(left is not None and (left < timedelta(hours=1) or (pct is not None and pct >= 0.95)))
        info = get(db, ch.character_id)
        speed = None
        if cur and not paused:
            speed = training_speed(info, (skill_attrs or {}).get(entries[0]["skill_id"]), rate, db)
        out[ch.character_id] = {
            "entries": rows, "current": cur, "pct": pct, "paused": paused, "ends": ends,
            "sp_per_hour": rate, "clone_state": clone_state(rate), "speed": speed,
            "soon": soon, "heat": None if paused else queue_heat(ends - now if ends else None),
            "state": ("empty" if not rows else "paused" if paused
                      else "short" if ends and ends - now < timedelta(hours=24) else "training"),
        }
    return out


# ------------------------------------------------------------------ training speed

SKILL_ATTRS_KEY = "charinfo:skill_attrs"     # {skill id: [primary, secondary]}
DOGMA_PRIMARY, DOGMA_SECONDARY = 180, 181
ATTR_BY_DOGMA = {164: "charisma", 165: "intelligence", 166: "memory", 167: "perception", 168: "willpower"}
NEUTRAL_POINTS = 20                          # an even map: every attribute about 20
BEST_PRIMARY, BEST_SECONDARY = 27, 21        # all-in remap: 27 primary, the rest to secondary
SKILL_LOOKUPS = 40                           # ESI type lookups per sync


def skill_attributes(db: Session) -> dict[int, tuple[str, str]]:
    row = db.get(Setting, SKILL_ATTRS_KEY)
    try:
        raw = json.loads(row.value) if row else {}
    except ValueError:
        raw = {}
    return {int(k): tuple(v) for k, v in raw.items() if isinstance(v, list) and len(v) == 2}


def store_skill_attributes(db: Session, found: dict[int, tuple[str, str]]) -> None:
    have = {str(k): list(v) for k, v in skill_attributes(db).items()}
    have.update({str(k): list(v) for k, v in found.items()})
    row = db.get(Setting, SKILL_ATTRS_KEY) or Setting(key=SKILL_ATTRS_KEY, value="{}")
    row.value = json.dumps(have)
    db.merge(row)


async def ensure_skill_attributes() -> int:
    """Look up the primary and secondary attribute of skills in training queues that
    aren't known yet (public ESI type data; cached for good)."""
    with session_scope() as db:
        known = skill_attributes(db)
        want = set()
        for row in db.query(Setting).filter(Setting.key.like("charinfo:%")):
            if row.key == SKILL_ATTRS_KEY:
                continue
            try:
                q = json.loads(row.value).get("queue") or []
            except ValueError:
                continue
            want |= {e["skill_id"] for e in q[:1] if e.get("skill_id")}
    missing = sorted(want - set(known))[:SKILL_LOOKUPS]
    found = {}
    for sid in missing:
        try:
            t = await esi.get(f"/universe/types/{sid}")
        except Exception as e:  # noqa: BLE001 — a lookup can wait for the next sync
            log.info("Skill attribute lookup failed for %s: %s", sid, e)
            continue
        d = {a.get("attribute_id"): a.get("value") for a in t.get("dogma_attributes") or []}
        p, sec = ATTR_BY_DOGMA.get(int(d.get(DOGMA_PRIMARY) or 0)), ATTR_BY_DOGMA.get(int(d.get(DOGMA_SECONDARY) or 0))
        if p and sec:
            found[sid] = (p, sec)
    if found:
        with session_scope() as db:
            store_skill_attributes(db, found)
            db.commit()
    return len(found)


def training_speed(info: dict, attrs: tuple[str, str] | None, rate: float | None,
                   db: Session | None = None) -> dict | None:
    """How fast the skill in training goes, against two baselines with the same implants
    and accelerator: an even map (20 in every attribute) and the best remap for it (27
    primary / 21 secondary). Omega trains at (primary + secondary / 2) SP a minute."""
    out = {"rate": rate, "known": False}
    a = info.get("attributes") or {}
    if not attrs or not a:
        return out if rate else None
    p, sec = attrs
    names = _names(db, info.get("implants") or []) if db is not None else {}
    labels = [implant_label(names.get(i, str(i))) for i in info.get("implants") or []]
    bonus = implant_bonus(labels)
    base, eff, _inc, accel = effective_attributes(a, bonus, _others(labels))
    if not eff:
        return out if rate else None
    expected = (eff[p] + eff[sec] / 2) * 60
    factor = 0.5 if rate and rate < expected * 0.75 else 1.0          # Alpha trains at half
    now = rate or expected * factor
    extra_p, extra_s = bonus.get(p, 0) + accel, bonus.get(sec, 0) + accel
    neutral = (NEUTRAL_POINTS + extra_p + (NEUTRAL_POINTS + extra_s) / 2) * 60 * factor
    best = (BEST_PRIMARY + extra_p + (BEST_SECONDARY + extra_s) / 2) * 60 * factor
    return {"rate": now, "known": True, "primary": p, "secondary": sec,
            "p_val": eff[p], "s_val": eff[sec], "p_base": base[p], "s_base": base[sec],
            "p_bonus": bonus.get(p, 0), "s_bonus": bonus.get(sec, 0), "accel": accel,
            "boosted": bool(extra_p or extra_s), "alpha": factor < 1,
            "neutral": neutral, "best": best, "vs_neutral": now / neutral - 1, "of_best": now / best}


# Queue running out: amber at 30 days, orange at 15, red at 5 (and it pulses below that).
QUEUE_WARN_DAYS, QUEUE_DANGER_DAYS, QUEUE_EXTREME_DAYS = 30, 15, 5
_HUES = ((QUEUE_WARN_DAYS, 45.0), (QUEUE_DANGER_DAYS, 25.0), (QUEUE_EXTREME_DAYS, 0.0))


def queue_heat(left: timedelta | None) -> dict | None:
    """How urgent a queue that runs out in `left` is: level (warn / danger / extreme) and a
    hue that slides smoothly from amber (30 days) to red (5 days)."""
    if left is None:
        return None
    days = max(left.total_seconds() / 86400, 0.0)
    if days >= QUEUE_WARN_DAYS:
        return None
    level = ("extreme" if days < QUEUE_EXTREME_DAYS else
             "danger" if days < QUEUE_DANGER_DAYS else "warn")
    hue = 0.0
    for (d1, h1), (d2, h2) in zip(_HUES, _HUES[1:]):
        if d2 <= days <= d1:
            hue = h2 + (h1 - h2) * (days - d2) / (d1 - d2)
            break
    return {"level": level, "hue": round(hue, 1), "days": days}


def training_rate(rows: list[dict]) -> float | None:
    """SP per hour of the first queue entry ESI gave full timing and SP figures for."""
    for r in rows:
        if r.get("start") and r.get("finish") and r.get("start_sp") is not None and r.get("end_sp"):
            hours = (r["finish"] - r["start"]).total_seconds() / 3600
            if hours > 0.05 and r["end_sp"] > r["start_sp"]:
                return (r["end_sp"] - r["start_sp"]) / hours
    return None


# Omega trains at (primary + secondary / 2) SP a minute; Alpha at half that. Attributes run
# 17-32 with implants, so Omega is never under 1,530 SP/h and Alpha never over 1,440
# (cerebral accelerators can push an Alpha past that line).
OMEGA_MIN_RATE = 1500


def clone_state(rate: float | None) -> str | None:
    if rate is None:
        return None
    return "omega" if rate >= OMEGA_MIN_RATE else "alpha"


# ------------------------------------------------------------------ implant labels

import re as _re

ATTR_SHORT = {"perception": "Per", "memory": "Mem", "willpower": "Wil", "intelligence": "Int",
              "charisma": "Cha"}
ATTRIBUTE_IMPLANTS = {"Ocular Filter": "Per", "Memory Augmentation": "Mem", "Neural Boost": "Wil",
                      "Cybernetic Subprocessor": "Int", "Social Adaptation Chip": "Cha"}
GRADES = {"Basic": 3, "Standard": 4, "Improved": 5}
_ATTR_RE = _re.compile(r"^(?P<limited>Limited )?(?P<base>" + "|".join(ATTRIBUTE_IMPLANTS)
                       + r")(?: - (?P<grade>Beta|Basic|Standard|Improved))?$")
_SPECIAL_RE = _re.compile(r"'[^']+'")       # Zainou 'Beancounter' ..., Eifyr and Co. 'Alchemist' ...


# What the named skill hardwirings do, by (series, code letters). The number in the code is the
# bonus in per cent (BX-804 = 4%), the first digits are the slot (8; 10 for NR-1005).
HARDWIRING_EFFECTS = {
    ("beancounter", "BX"): "manufacturing time -{n}%", ("beancounter", "RX"): "refining waste -{n}%",
    ("beancounter", "RR"): "blueprint time research +{n}%", ("beancounter", "MY"): "material research speed +{n}%",
    ("beancounter", "SC"): "blueprint copying speed +{n}%",
    ("alchemist", "BY"): "booster duration +{n}%", ("alchemist", "NC"): "booster side effects -{n}%",
    ("alchemist", "NR"): "booster handling", ("alchemist", "GH"): "gas harvesting",
}
_HW_RE = _re.compile(r"^(?P<l>[A-Z]{1,4})-?(?P<d>\d{3,4})$")


def implant_tip(name: str, series: str | None) -> str:
    """Hover text for a named implant: its full name, then slot and what it does."""
    code = (name or "").split()[-1] if name else ""
    m = _HW_RE.match(code)
    if not m:
        return name
    d = m["d"]
    slot, n = (int(d[:1]), int(d[1:])) if len(d) == 3 else (int(d[:2]), int(d[2:]))
    eff = HARDWIRING_EFFECTS.get(((series or "").lower(), m["l"]))
    return f"{name}\nSlot {slot}" + (f" · {eff.format(n=n)}" if eff else "")


def alpha_flags(db: Session, chars: list[Character]) -> set[int]:
    """Characters synced as Alpha: some trained skill is above what the clone can use."""
    ids = [c.character_id for c in chars]
    if not ids:
        return set()
    return set(db.scalars(select(CharacterSkill.character_id).where(
        CharacterSkill.character_id.in_(ids), CharacterSkill.active_level < CharacterSkill.trained_level).distinct()))


# Pirate implant sets ("High-grade Amulet Alpha"): a symbol each, close to what they are.
SET_RE = __import__("re").compile(r"^(?P<grade>Low|Mid|High)-grade (?P<set>[A-Za-z]+) (?P<slot>Alpha|Beta|Gamma|Delta|Epsilon|Omega)$")
SET_SYMBOLS = {
    "Amulet": "☥", "Slave": "⛓", "Snake": "∿", "Crystal": "◆", "Halo": "◯", "Talisman": "✦",
    "Ascendancy": "⇧", "Nirvana": "❀", "Virtue": "✚", "Grail": "♆", "Hydra": "✺", "Centurion": "⛨",
    "Harvest": "⚒", "Nomad": "➶", "Rapture": "ϟ", "Savior": "✙", "Spur": "➹", "Talon": "⚚",
    "Edge": "⟋", "Jackal": "⚔", "Asklepian": "⚕", "Mimesis": "◐", "Genolution": "⌬",
}


def implant_label(name: str) -> dict:
    """Short label for the plain attribute implants (slots 1-5), e.g. "Improved +5" (Per);
    named hardwirings ('Beancounter', 'Alchemist', ...) are flagged special; anything else
    is shown as it is."""
    m = _ATTR_RE.match(name or "")
    if m:
        attr = ATTRIBUTE_IMPLANTS[m["base"]]
        if m["limited"]:
            grade, bonus = ("Limited Beta", 2) if m["grade"] == "Beta" else ("Limited", 1)
        elif m["grade"] in GRADES:
            grade, bonus = m["grade"], GRADES[m["grade"]]
        else:
            return {"text": name, "full": name, "kind": "other", "order": 9}
        return {"text": f"{grade} +{bonus}", "short": f"{attr} +{bonus}", "attr": attr,
                "bonus": bonus, "full": name, "kind": "attribute",
                "order": list(ATTRIBUTE_IMPLANTS.values()).index(attr)}
    st = SET_RE.match(name or "")
    if st:
        sym = SET_SYMBOLS.get(st["set"], "◈")
        return {"text": name, "short": f"{st['set']} {st['slot']}", "full": name, "kind": "set",
                "set": st["set"], "grade": st["grade"][0] + "G", "symbol": sym, "order": 5,
                "tip": f"{name}\n{st['grade']}-grade {st['set']} set · {st['slot']}"}
    special = _SPECIAL_RE.search(name or "")
    short = name
    if special:
        # "Eifyr and Co. 'Alchemist' Biology BY-810" -> "Alchemist BY-810"
        code = (name or "").split()[-1]
        short = special.group(0).strip("'")
        if _CODE_RE.match(code):
            short += " " + code
    tip = implant_tip(name, special.group(0).strip("'") if special else None)
    return {"text": name, "short": short, "full": name, **({"tip": tip} if tip != name else {}),
            "kind": "special" if special else "other", "order": 6 if special else 7}


_CODE_RE = _re.compile(r"^[A-Z]{1,4}-?\d{1,4}[A-Z]?$")
BASE_ATTRIBUTE_POINTS = 99      # 5 x 17 + 14 remappable points, without implants


def effective_attributes(attrs: dict, bonus: dict,
                         other_names: tuple | list = ()) -> tuple[dict, dict, bool, int]:
    """(base, effective, implants_included, accelerator bonus).

    ESI's /attributes gives the character's current values, implants included (and a
    cerebral accelerator's bonus with them). The five remappable base values always add
    up to 99, so: total - 99 - implant bonus = what an accelerator adds, the same to all
    five attributes. If the total is below 99 + implants, ESI left the implants out and
    they're added on top."""
    if not attrs or any(attrs.get(a) is None for a in ATTRS):
        return {}, {}, False, 0
    total = sum(attrs[a] for a in ATTRS)
    imp = sum(bonus.get(a, 0) for a in ATTRS)
    extra = total - BASE_ATTRIBUTE_POINTS - imp
    if extra < 0 and imp:                                   # implants not counted by ESI
        base = {a: attrs[a] for a in ATTRS}
        return base, {a: attrs[a] + bonus.get(a, 0) for a in ATTRS}, False, 0
    accel = extra // 5 if extra >= 5 and extra % 5 == 0 else 0
    if accel and any("Genolution" in i for i in other_names):
        accel = 0                  # those add attributes too; can't tell them apart
    base = {a: attrs[a] - bonus.get(a, 0) - accel for a in ATTRS}
    return base, {a: attrs[a] for a in ATTRS}, imp > 0, accel


def accelerator(info: dict, detected: int, now: datetime) -> dict | None:
    """The cerebral accelerator in use: what ESI's attributes show (+N to all), with when
    it was first seen and the end time you entered (ESI doesn't give one). One you
    entered by hand shows until its end time even if ESI's numbers don't include it."""
    acc = info.get("accelerator") or {}
    ends = _dt(acc.get("ends"))
    bonus = detected or (acc.get("bonus") if ends and ends > now else 0)
    if not bonus:
        return None
    if ends and ends <= now and detected:
        ends = None                         # the end you set passed but it's still active
    return {"bonus": bonus, "since": _dt(acc.get("seen")), "ends": ends,
            "left": (ends - now) if ends else None, "detected": bool(detected),
            "manual": not detected}


def track_accelerator(db: Session, cid: int, detected: int) -> None:
    """Remember when an accelerator was first seen; forget it once it's gone."""
    info = get(db, cid)
    acc = info.get("accelerator") or {}
    if detected:
        if acc.get("bonus") != detected or not acc.get("seen") or acc.get("manual"):
            ends = _dt(acc.get("ends"))
            keep = acc.get("ends") if ends and ends > utcnow() else None
            update(db, cid, accelerator={"bonus": detected, "seen": acc.get("seen") or utcnow().isoformat(),
                                         "ends": keep})
    elif acc and not acc.get("manual"):
        update(db, cid, accelerator=None)


def _others(labels: list[dict]) -> list[str]:
    return [i["full"] for i in labels if i.get("kind") != "attribute"]


def set_accelerator_end(db: Session, cid: int, ends: datetime | None, bonus: int = 0) -> None:
    """You tell the app when the accelerator runs out (ESI can't). With a bonus and none
    detected, it's recorded by hand and shown until then."""
    acc = dict(get(db, cid).get("accelerator") or {})
    if ends is None:
        update(db, cid, accelerator=None if acc.get("manual") else dict(acc, ends=None))
        return
    if not acc.get("bonus"):
        if bonus <= 0:
            return
        acc = {"bonus": bonus, "seen": utcnow().isoformat(), "manual": True}
    acc["ends"] = ends.isoformat()
    update(db, cid, accelerator=acc)


def implant_grade(attr_labels: list[dict], total: int) -> dict:
    """How a character's attribute implants rank: the best grade worn (+5, +4, +3), how
    many slots wear it, a sort key (+5 wearers first, then +4, +3; more of them first),
    and `missing_one` when four of the five slots share a grade and the fifth doesn't."""
    by_attr = {i["attr"]: i.get("bonus", 0) for i in attr_labels if i.get("attr")}
    grade = max(by_attr.values(), default=0)
    at_grade = sum(1 for b in by_attr.values() if b == grade) if grade else 0
    missing = None
    for g in (5, 4, 3):
        have = [a for a, b in by_attr.items() if b >= g]
        if len([a for a, b in by_attr.items() if b == g]) >= 4 and len(have) == 4:
            gap = next(a for a in ATTRIBUTE_IMPLANTS.values() if a not in have)
            slot = {"Per": 1, "Mem": 2, "Wil": 3, "Int": 4, "Cha": 5}[gap]
            missing = {"grade": g, "attr": gap, "slot": slot,
                       "name": next(n for n, a in ATTRIBUTE_IMPLANTS.items() if a == gap)}
            break
    return {"grade": grade, "at_grade": at_grade, "missing_one": missing,
            "sort_key": grade * 1000 + at_grade * 100 + total}


def implant_bonus(labels: list[dict]) -> dict[str, int]:
    return {a: sum(i.get("bonus", 0) for i in labels if i.get("attr") == short)
            for a, short in ATTR_SHORT.items()}


def accelerators(db: Session, chars: list[Character], now: datetime | None = None) -> dict:
    """{character id: accelerator} for the ones using one (for the portraits)."""
    now = now or utcnow()
    out = {}
    for ch in chars:
        info = get(db, ch.character_id)
        names = _names(db, info.get("implants") or [])
        labels = [implant_label(names.get(i, str(i))) for i in info.get("implants") or []]
        detected = effective_attributes(info.get("attributes") or {}, implant_bonus(labels),
                                        _others(labels))[3]
        acc = accelerator(info, detected, now)
        if acc:
            out[ch.character_id] = acc
    return out
