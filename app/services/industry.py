"""Industry: slot capacity from skills, job tracking, blueprint library.

ESI budget (all calls honour each endpoint's Expires/ETag via sync_state):
  * skills       1 call per character per INDUSTRY_SKILLS_POLL_MINUTES
  * jobs         1 call per character + 1 per corp (paged) per INDUSTRY_JOBS_POLL_MINUTES
  * blueprints   1 call per character + 1 per corp (paged) per INDUSTRY_BLUEPRINTS_POLL_MINUTES
  * divisions    1 call per corp, with the blueprint sync
  * names        skill/type IDs resolved once in batches and cached forever
"""
import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db import session_scope, utcnow
from app.esi import client as esi
from app.config import get_settings
from app.esi import resolver
from app.services import prefs
from app.services.notifier import enqueue
from app.services import places
from app.services.type_info import resolve_market_groups, resolve_types
from app.models import (
    Blueprint, Character, CharacterSkill, Corporation, EntityName, EsiToken, IndustryJob, JobHistory,
    Setting, SkillQueue, SyncState, TypeInfo,
)

log = logging.getLogger(__name__)

SCOPE_SKILLS = "esi-skills.read_skills.v1"
SCOPE_SKILLQUEUE = "esi-skills.read_skillqueue.v1"
SCOPE_CHAR_JOBS = "esi-industry.read_character_jobs.v1"
SCOPE_CORP_JOBS = "esi-industry.read_corporation_jobs.v1"
SCOPE_CHAR_BPS = "esi-characters.read_blueprints.v1"
SCOPE_CORP_BPS = "esi-corporations.read_blueprints.v1"
SCOPE_DIVISIONS = "esi-corporations.read_divisions.v1"
SCOPE_CHAR_ASSETS = "esi-assets.read_assets.v1"
SCOPE_CORP_ASSETS = "esi-assets.read_corporation_assets.v1"
SCOPE_STRUCTURES = "esi-universe.read_structures.v1"
BLUEPRINT_TYPE_LOOKUPS = 150   # one-time static lookups for categories; the rest next hour

# ---------------------------------------------------------------- slot math (pure)

# Each category: 1 base slot + level of the first skill + level of the advanced skill.
SLOT_SKILLS = {
    "manufacturing": ("Mass Production", "Advanced Mass Production"),
    "science": ("Laboratory Operation", "Advanced Laboratory Operation"),
    "reactions": ("Mass Reactions", "Advanced Mass Reactions"),
}
MAX_SLOTS = 11
REACTIONS_PREREQ = "Reactions"   # no reaction jobs at all without it
CAPITAL_SKILL = "Capital Ship Construction"
CAPITAL_TIERS = {
    0: "None",
    1: "Components only",
    2: "Components only",
    3: "Capital Hulls",
    4: "JF & Supers",
    5: "Titans",
}
GOLD_SLOTS = 10   # a "full" industry character: 10+ slots of a kind
# Hover rows for Capital Ship Construction: (lowest level, label, tier)
CAPITAL_TIER_ROWS = [(1, "Level 1–2", "Components only"), (3, "Level 3", "Capital Hulls"),
                     (4, "Level 4", "JF & Supers"), (5, "Level 5", "Titans")]
# Remote-start skills: without them, jobs can only be started in your current system.
REMOTE_SKILLS = {
    "manufacturing": "Supply Chain Management",
    "science": "Scientific Networking",
    "reactions": "Remote Reactions",
}
# All three: +5 jumps per level, 25 at V; untrained = current system only.
REMOTE_JUMPS_PER_LEVEL = {"Supply Chain Management": 5, "Scientific Networking": 5,
                          "Remote Reactions": 5}
CATEGORY_LABELS = {"manufacturing": "Manufacturing", "science": "Research",
                   "reactions": "Reactions"}
TRACKED_SKILLS = {s for pair in SLOT_SKILLS.values() for s in pair} | {
    REACTIONS_PREREQ, CAPITAL_SKILL, "Industry", "Advanced Industry"} | set(REMOTE_SKILLS.values())

# ESI activity_id -> slot category
ACTIVITY_CATEGORY = {1: "manufacturing", 3: "science", 4: "science", 5: "science",
                     7: "science", 8: "science", 9: "reactions", 11: "reactions"}
ACTIVITY_NAMES = {1: "Manufacturing", 3: "TE research", 4: "ME research", 5: "Copying",
                  7: "Reverse engineering", 8: "Invention", 9: "Reactions", 11: "Reactions"}


def slot_capacity(levels: dict[str, int]) -> dict[str, int]:
    """levels: skill name -> active level. Returns max slots per category."""
    out = {}
    for cat, (base, adv) in SLOT_SKILLS.items():
        out[cat] = 1 + levels.get(base, 0) + levels.get(adv, 0)
    if levels.get(REACTIONS_PREREQ, 0) == 0:
        out["reactions"] = 0
    return out


def slot_breakdown(levels: dict[str, int], cat: str,
                   queued: dict[str, int] | None = None) -> dict:
    """What a slot count is made of, for the hover on the Slots page.
    `queued`: skill name -> highest level in the skill queue (shown as queued pips)."""
    queued = queued or {}
    base, adv = SLOT_SKILLS[cat]
    rows = []

    def row(name, note):
        return {"name": name, "level": levels.get(name, 0),
                "queued": max(queued.get(name, 0), levels.get(name, 0)), "note": note}

    if cat == "reactions":
        rows.append(row(REACTIONS_PREREQ, "required" if levels.get(REACTIONS_PREREQ, 0)
                        else "required — not trained"))
    rows.append(row(base, "+1 slot / level"))
    rows.append(row(adv, "+1 slot / level"))
    remote = REMOTE_SKILLS[cat]
    rl = levels.get(remote, 0)
    per = REMOTE_JUMPS_PER_LEVEL.get(remote)
    if rl == 0:
        reach = "current system only"
    elif per:
        reach = f"within {rl * per} jumps"
    else:
        reach = f"level {rl} remote range"
    rq = max(queued.get(remote, 0), rl)
    return {"rows": rows, "remote": {"name": remote, "level": rl, "reach": reach,
                                     "queued": rq, "jumps": rl * (per or 0),
                                     "queued_jumps": rq * (per or 0)},
            "capacity": slot_capacity(levels)[cat]}


def capital_tier(levels: dict[str, int]) -> tuple[int, str]:
    lvl = levels.get(CAPITAL_SKILL, 0)
    return lvl, CAPITAL_TIERS.get(lvl, "None")


@dataclass
class CharacterIndustry:
    character: Character
    has_skills: bool
    levels: dict[str, int] = field(default_factory=dict)
    capacity: dict[str, int] = field(default_factory=dict)
    used: dict[str, int] = field(default_factory=dict)
    capital_level: int = 0
    capital_label: str = "None"
    skills_updated: datetime | None = None
    queued: dict[str, int] = field(default_factory=dict)   # skill name -> highest queued level

    def free(self, cat: str) -> int:
        return max(self.capacity.get(cat, 0) - self.used.get(cat, 0), 0)


# A job keeps its slot in game until it is delivered: while it runs, once it has finished and
# waits for delivery, and while it is paused.
HOLDS_SLOT = ("active", "ready", "paused")


def used_slots(jobs: list[IndustryJob]) -> dict[int, dict[str, int]]:
    """installer_id -> {category: slots held}. See HOLDS_SLOT: a finished job that still waits
    for delivery is not a free slot yet."""
    out: dict[int, dict[str, int]] = {}
    for j in jobs:
        cat = ACTIVITY_CATEGORY.get(j.activity_id)
        if cat and j.status in HOLDS_SLOT:
            out.setdefault(j.installer_id, {}).setdefault(cat, 0)
            out[j.installer_id][cat] += 1
    return out


def character_overview(db: Session) -> list[CharacterIndustry]:
    """Slot rows for characters with Slots switched on (Characters page). Worked out once a
    request: Home alone asks four times (the slot plan, the summary, the list, the alerts),
    and each time reads every character, skill, job and queue. The rows are shared: read
    them, do not change them."""
    from app.services import memo
    return list(memo.remember(db, ("industry", "character_overview"), lambda: _character_overview(db)))


def _character_overview(db: Session) -> list[CharacterIndustry]:
    chars = db.scalars(select(Character).where(Character.track_slots.is_(True))
                       .order_by(Character.name)).all()
    name_by_id = {e.entity_id: e.name for e in db.scalars(
        select(EntityName).where(EntityName.name.in_(TRACKED_SKILLS),
                                 EntityName.category == "inventory_type"))}
    rows = db.scalars(select(CharacterSkill).where(
        CharacterSkill.skill_id.in_(name_by_id.keys()))).all()
    by_char: dict[int, list[CharacterSkill]] = {}
    for r in rows:
        by_char.setdefault(r.character_id, []).append(r)
    any_skill = {cid for (cid,) in db.execute(select(CharacterSkill.character_id).distinct())}
    from app.services.charinfo import skills_checked
    checked = skills_checked(db, [c.character_id for c in chars])
    used = used_slots(db.scalars(select(IndustryJob)).all())
    queued_by_char: dict[int, dict[str, int]] = {}
    for q in db.scalars(select(SkillQueue).where(SkillQueue.queued.is_not(None))):
        try:
            raw = json.loads(q.queued)
        except ValueError:
            continue
        queued_by_char[q.character_id] = {name_by_id[int(k)]: v for k, v in raw.items()
                                          if int(k) in name_by_id}

    out = []
    for c in chars:
        skills = by_char.get(c.character_id, [])
        levels = {name_by_id[s.skill_id]: s.active_level for s in skills}
        lvl, label = capital_tier(levels)
        out.append(CharacterIndustry(
            character=c, has_skills=c.character_id in any_skill, levels=levels,
            capacity=slot_capacity(levels) if c.character_id in any_skill else {},
            used=used.get(c.character_id, {}), capital_level=lvl, capital_label=label,
            skills_updated=checked.get(c.character_id) or max((s.updated_at for s in skills), default=None),
            queued=queued_by_char.get(c.character_id, {})))
    return out


# ---------------------------------------------------------------- sync helpers

def _tokens_with(db: Session, scope: str) -> list[EsiToken]:
    return [t for t in db.scalars(select(EsiToken).where(EsiToken.is_valid.is_(True)))
            if scope in t.scope_set]


def _personal_tokens(db: Session, scope: str, toggle: str) -> list[EsiToken]:
    """Tokens to use for a character's OWN data, skipping characters switched off for
    `toggle` on the Characters page (track_skills / track_industry)."""
    return [t for t in _tokens_with(db, scope) if getattr(t.character, f"track_{toggle}")]


ROLE_DENIED_RETRY = timedelta(hours=6)
ROLE_FOR_SCOPE = {"esi-assets.read_corporation_assets.v1": "Director",
                  "esi-corporations.read_blueprints.v1": "Director",
                  "esi-industry.read_corporation_jobs.v1": "Factory Manager"}


def _denied_key(scope: str, character_id: int) -> str:
    return f"denied:{scope}:{character_id}"


def _corp_candidates(db: Session, corp_id: int, scope: str) -> list[EsiToken]:
    """Director+ characters in `corp_id` with `scope`, the contract poller first."""
    corp = db.get(Corporation, corp_id)
    poller = corp.sync_character_id if corp else None
    cands = [t for t in _tokens_with(db, scope) if t.character.corporation_id == corp_id
             and t.character.link_role == "director"]   # Members never read corp data
    cands.sort(key=lambda t: t.character_id != poller)
    return cands


async def _corp_get(db: Session, corp_id: int, scope: str, key: str, path: str,
                    **kw) -> esi.EsiResult | None:
    """GET a corp endpoint with the first character that's allowed to.

    The scope only lets a character *ask*; the corp role decides the answer. A 403
    (no Director / Factory Manager role) moves on to the next character and parks that
    one for ROLE_DENIED_RETRY, so a member without roles doesn't cost an ESI error
    (5 rate-limit tokens, plus the global error budget) on every run."""
    now = utcnow()
    denied: list[str] = []
    for t in _corp_candidates(db, corp_id, scope):
        parked = db.get(SyncState, _denied_key(scope, t.character_id))
        if parked and parked.expires_at and parked.expires_at > now:
            denied.append(t.character.name)
            continue
        try:
            token = await esi.access_token(db, t.character_id)
            return await esi.get_cached_paged(db, key, path, token=token, **kw)
        except esi.NoValidToken:
            continue
        except esi.EsiError as e:
            if e.status not in (401, 403):
                raise
            row = parked or SyncState(key=_denied_key(scope, t.character_id))
            row.expires_at, row.last_attempt_at = now + ROLE_DENIED_RETRY, now
            row.last_error = f"{e.status}: {t.character.name} lacks the corp role"
            db.add(row)
            db.commit()
            denied.append(t.character.name)
            log.info("%s can't read %s (corp role missing); trying another character",
                     t.character.name, path)
    if denied:                                     # say it plainly instead of ESI's raw JSON
        row = db.get(SyncState, key) or SyncState(key=key)
        corp = db.get(Corporation, corp_id)
        row.last_error = (f"403: {', '.join(denied)} lack{'s' if len(denied) == 1 else ''} the in-game "
                          f"{ROLE_FOR_SCOPE.get(scope, 'corp')} role in {corp.name if corp else corp_id}. "
                          "Grant it in game, then press Sync Now.")
        db.add(row)
        db.commit()
    return None


def clear_role_parks(db: Session) -> int:
    """Forget 'this character lacks the corp role' so the next sync asks ESI again
    (pressed after granting the role in game, instead of waiting out ROLE_DENIED_RETRY)."""
    n = db.execute(delete(SyncState).where(SyncState.key.like("denied:%"))).rowcount or 0
    db.commit()
    return n


async def _corp_token(db: Session, corp_id: int, scope: str) -> str | None:
    """A usable token for `corp_id` with `scope` (for calls that aren't a cached GET)."""
    for t in _corp_candidates(db, corp_id, scope):
        parked = db.get(SyncState, _denied_key(scope, t.character_id))
        if parked and parked.expires_at and parked.expires_at > utcnow():
            continue
        try:
            return await esi.access_token(db, t.character_id)
        except esi.NoValidToken:
            continue
    return None


def _dt(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v.replace("Z", "+00:00")) if v else None


def _copy_corp_ids(db: Session) -> list[int]:
    return [c.corporation_id for c in db.scalars(
        select(Corporation).where(Corporation.copy_jobs.is_(True)))]


def _replace_copy_jobs(db: Session, corp_id: int, rows: list[dict]) -> int:
    """Keep only the corp's copying jobs, in the Orchard's own tables: the ones running now
    (CherryCopyJob) and every one seen, finished ones too (CherryCopyLog: who copies, and
    how much). A cancelled or reverted job made nothing and leaves the log."""
    from app.models import CherryCopyJob, CherryCopyLog
    now = utcnow()
    db.execute(delete(CherryCopyJob).where(CherryCopyJob.corporation_id == corp_id))
    kept = 0
    for j in rows:
        if j.get("activity_id") != 5:
            continue
        if j.get("status") in ("cancelled", "reverted"):
            db.execute(delete(CherryCopyLog).where(CherryCopyLog.job_id == j["job_id"]))
        else:
            db.merge(CherryCopyLog(
                job_id=j["job_id"], corporation_id=corp_id, installer_id=j["installer_id"],
                blueprint_type_id=j["blueprint_type_id"], runs=j.get("runs", 1), licensed_runs=j.get("licensed_runs"),
                status=j["status"], start_date=_dt(j["start_date"]), end_date=_dt(j["end_date"])))
        if j.get("status") not in ("active", "ready"):
            continue
        db.merge(CherryCopyJob(
            job_id=j["job_id"], corporation_id=corp_id, installer_id=j["installer_id"],
            blueprint_type_id=j["blueprint_type_id"], blueprint_id=j.get("blueprint_id"), runs=j.get("runs", 1),
            status=j["status"], start_date=_dt(j["start_date"]), end_date=_dt(j["end_date"]), last_seen_at=now))
        kept += 1
    return kept


def _tracked_corp_ids(db: Session) -> list[int]:
    return [c.corporation_id for c in db.scalars(
        select(Corporation).where(Corporation.is_tracked.is_(True)))]


# ---------------------------------------------------------------- skills

def _refetch_if_missing(db: Session, cid: int, part: str, etag_key: str) -> None:
    """Data stored for the Characters page tabs only arrives with a full answer from ESI.
    If it's missing (e.g. after an update added it), drop the ETag so ESI sends it all
    again instead of "not modified"."""
    from app.services import charinfo
    data = charinfo.get(db, cid)
    stale = part not in data
    if part == "queue" and not stale:
        # Queues stored before the SP figures were kept: fetch once more to fill them in.
        stale = any("end_sp" not in e for e in data.get("queue") or [])
    if stale:
        state = db.get(SyncState, etag_key)
        if state is not None and (state.etag or state.expires_at):
            state.etag, state.expires_at = None, None
            db.flush()


async def sync_skills() -> None:
    with session_scope() as db:
        for tok in _personal_tokens(db, SCOPE_SKILLS, "skills"):
            cid = tok.character_id
            _refetch_if_missing(db, cid, "total_sp", f"skills:{cid}")
            try:
                token = await esi.access_token(db, cid)
                res = await esi.get_cached_paged(db, f"skills:{cid}", f"/characters/{cid}/skills",
                                                 token=token, paged=False)
            except (esi.EsiError, esi.NoValidToken) as e:
                log.warning("Skill sync failed for %s: %s", cid, e)
                db.commit()
                continue
            if res.not_modified:
                continue
            now = utcnow()
            skills = res.data.get("skills", [])
            from app.services import charinfo
            charinfo.update(db, cid, total_sp=res.data.get("total_sp"),
                            unallocated_sp=res.data.get("unallocated_sp") or 0)
            db.execute(delete(CharacterSkill).where(CharacterSkill.character_id == cid))
            for s in skills:
                db.add(CharacterSkill(character_id=cid, skill_id=s["skill_id"],
                                      trained_level=s.get("trained_skill_level", 0),
                                      active_level=s.get("active_skill_level", 0),
                                      updated_at=now))
            db.commit()  # skills + ETag together, before the name lookup goes to ESI
            # Skill names: one batched call the first time, cached forever after.
            await resolver.resolve_names(db, {s["skill_id"] for s in skills})
            db.commit()
            log.info("Skills synced for %s (%d skills)", tok.character.name, len(skills))

        for tok in _personal_tokens(db, SCOPE_SKILLQUEUE, "skills"):
            cid = tok.character_id
            _refetch_if_missing(db, cid, "queue", f"skillqueue:{cid}")
            try:
                token = await esi.access_token(db, cid)
                res = await esi.get_cached_paged(db, f"skillqueue:{cid}",
                                                 f"/characters/{cid}/skillqueue",
                                                 token=token, paged=False)
            except (esi.EsiError, esi.NoValidToken) as e:
                log.warning("Skill queue sync failed for %s: %s", cid, e)
                db.commit()
                continue
            if res.not_modified:
                continue
            store_skill_queue(db, cid, res.data or [])
            db.commit()
            await resolver.resolve_names(db, {e["skill_id"] for e in (res.data or [])})
            db.commit()

    # Implants, jump clones and attributes for the Characters page tabs (own session).
    from app.services.charinfo import ensure_skill_attributes, sync_character_info
    await sync_character_info()
    await ensure_skill_attributes()       # what each skill in training trains on


def _parse_dt(v):
    if not v:
        return None
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


def store_skill_queue(db: Session, cid: int, entries: list[dict]) -> SkillQueue:
    """Summarise ESI /skillqueue. Finished entries can linger until login, so skip them."""
    now = utcnow()
    live = sorted((e for e in entries
                   if not e.get("finish_date") or _parse_dt(e["finish_date"]) > now),
                  key=lambda e: e.get("queue_position", 0))
    finishes = [_parse_dt(e["finish_date"]) for e in live if e.get("finish_date")]
    cur = live[0] if live else None
    row = db.get(SkillQueue, cid) or SkillQueue(character_id=cid)
    row.length = len(live)
    row.current_skill_id = cur["skill_id"] if cur else None
    row.current_level = cur.get("finished_level") if cur else None
    row.current_end = _parse_dt(cur.get("finish_date")) if cur else None
    row.queue_end = max(finishes) if finishes and len(finishes) == len(live) else None
    top: dict[str, int] = {}
    for e in live:
        k = str(e["skill_id"])
        top[k] = max(top.get(k, 0), e.get("finished_level") or 0)
    row.queued = json.dumps(top)
    from app.services import charinfo
    charinfo.update(db, cid, queue=[{"skill_id": e["skill_id"], "level": e.get("finished_level"),
                                     "start": e.get("start_date"), "finish": e.get("finish_date"),
                                     "start_sp": e.get("training_start_sp"),
                                     "end_sp": e.get("level_end_sp")}
                                    for e in live])
    row.updated_at = now
    db.merge(row)
    return row


# ---------------------------------------------------------------- jobs

def _remember_jobs(db: Session, owner_type: str, owner_id: int, rows: list[dict], now) -> None:
    """Keep every listed job in the history, and close the ones this owner no longer lists:
    delivered when its end time has passed, cancelled when it went before that."""
    listed = {j["job_id"]: j for j in rows if j.get("status") in ("active", "ready", "paused")}
    known = {h.job_id: h for h in db.scalars(select(JobHistory).where(
        JobHistory.owner_type == owner_type, JobHistory.owner_id == owner_id,
        JobHistory.closed_at.is_(None) | JobHistory.job_id.in_(list(listed) or [0])))}
    for jid, j in listed.items():
        h = known.get(jid)
        if h is None:
            h = JobHistory(job_id=jid, owner_type=owner_type, owner_id=owner_id, first_seen_at=now)
            db.add(h)
        h.installer_id, h.activity_id = j["installer_id"], j["activity_id"]
        h.blueprint_type_id, h.product_type_id = j["blueprint_type_id"], j.get("product_type_id")
        h.runs, h.cost, h.status = j.get("runs", 1), j.get("cost"), j["status"]
        h.location_id = j.get("output_location_id") or j.get("location_id") or j.get("station_id")
        h.facility_id = j.get("facility_id")
        h.start_date, h.end_date, h.closed_at = _dt(j["start_date"]), _dt(j["end_date"]), None
    for jid, h in known.items():
        if jid not in listed and h.closed_at is None:
            end = h.end_date if h.end_date.tzinfo else h.end_date.replace(tzinfo=now.tzinfo)
            h.status, h.closed_at = ("delivered" if end <= now else "cancelled"), now


def _replace_jobs(db: Session, owner_type: str, owner_id: int, rows: list[dict]) -> int:
    now = utcnow()
    _remember_jobs(db, owner_type, owner_id, rows, now)
    db.execute(delete(IndustryJob).where(IndustryJob.owner_type == owner_type,
                                         IndustryJob.owner_id == owner_id))
    kept = 0
    for j in rows:
        if j.get("status") not in ("active", "ready", "paused"):
            continue
        db.merge(IndustryJob(
            job_id=j["job_id"], owner_type=owner_type, owner_id=owner_id,
            installer_id=j["installer_id"], activity_id=j["activity_id"],
            blueprint_type_id=j["blueprint_type_id"], blueprint_id=j.get("blueprint_id"),
            product_type_id=j.get("product_type_id"),
            runs=j.get("runs", 1), cost=j.get("cost"), status=j["status"],
            location_id=j.get("output_location_id") or j.get("location_id")
            or j.get("station_id"),
            facility_id=j.get("facility_id"), start_date=_dt(j["start_date"]),
            end_date=_dt(j["end_date"]), last_seen_at=now))
        kept += 1
    return kept


def _refetch_if_unrecorded(db: Session, key: str, model, *where) -> None:
    """Jobs stored before they recorded their blueprint item (blueprint_id) would stay that way:
    while nothing changes ESI answers 'not modified' and the stored jobs are kept as they are.
    So when any job of this owner lacks it, forget the ETag and take the whole list once."""
    if db.scalar(select(model.job_id).where(*where, model.blueprint_id.is_(None)).limit(1)) is None:
        return
    state = db.get(SyncState, key)
    if state is not None and state.etag:
        state.etag = None


async def sync_jobs() -> None:
    with session_scope() as db:
        type_ids: set[int] = set()
        for tok in _personal_tokens(db, SCOPE_CHAR_JOBS, "industry"):
            cid = tok.character_id
            _refetch_if_unrecorded(db, f"jobs:char:{cid}", IndustryJob,
                                   IndustryJob.owner_type == "character", IndustryJob.owner_id == cid)
            try:
                token = await esi.access_token(db, cid)
                res = await esi.get_cached_paged(
                    db, f"jobs:char:{cid}", f"/characters/{cid}/industry/jobs", token=token,
                    params={"include_completed": "false"}, paged=False)
            except (esi.EsiError, esi.NoValidToken) as e:
                log.warning("Job sync failed for %s: %s", cid, e)
                db.commit()
                continue
            if not res.not_modified:
                _replace_jobs(db, "character", cid, res.data)
                type_ids |= {j.get("product_type_id") or 0 for j in res.data}
                type_ids |= {j.get("blueprint_type_id") or 0 for j in res.data}
            # One owner at a time: its jobs and ETag land together, and the write lock
            # is released before the next character's ESI call.
            db.commit()

        for corp_id in _tracked_corp_ids(db):
            _refetch_if_unrecorded(db, f"jobs:corp:{corp_id}", IndustryJob,
                                   IndustryJob.owner_type == "corporation", IndustryJob.owner_id == corp_id)
            try:
                res = await _corp_get(db, corp_id, SCOPE_CORP_JOBS, f"jobs:corp:{corp_id}",
                                      f"/corporations/{corp_id}/industry/jobs",
                                      params={"include_completed": "false"})
            except esi.EsiError as e:
                log.warning("Corp job sync failed for %s: %s", corp_id, e)
                db.commit()
                continue
            if res is None:
                continue  # nobody linked with the Factory Manager role
            if not res.not_modified:
                _replace_jobs(db, "corporation", corp_id, res.data)
                type_ids |= {j.get("product_type_id") or 0 for j in res.data}
                type_ids |= {j.get("blueprint_type_id") or 0 for j in res.data}
            db.commit()

        for corp_id in _copy_corp_ids(db):       # copying jobs only, kept apart from everything above
            from app.models import CherryCopyJob
            _refetch_if_unrecorded(db, f"cjobs:corp:{corp_id}", CherryCopyJob, CherryCopyJob.corporation_id == corp_id)
            try:
                res = await _corp_get(db, corp_id, SCOPE_CORP_JOBS, f"cjobs:corp:{corp_id}",
                                      f"/corporations/{corp_id}/industry/jobs",
                                      params={"include_completed": "true"})    # finished ones too: who copied what
            except esi.EsiError as e:
                log.warning("Copy job sync failed for %s: %s", corp_id, e)
                db.commit()
                continue
            if res is not None and not res.not_modified:
                _replace_copy_jobs(db, corp_id, res.data)
                installers_c = {j["installer_id"] for j in res.data if j.get("activity_id") == 5}
                await resolver.resolve_names(db, installers_c | {
                    j.get("blueprint_type_id") or 0 for j in res.data if j.get("activity_id") == 5})
            db.commit()

        installers = {j.installer_id for j in db.scalars(select(IndustryJob))}
        await resolver.resolve_names(db, type_ids | installers)
        # Group lookups only for what manufacturing jobs build (alert rules use the group).
        await resolve_types(db, {j.product_type_id for j in db.scalars(
            select(IndustryJob).where(IndustryJob.activity_id == 1))})
        queue_job_alerts(db)
        try:                            # started builds (Planner): count the jobs just installed
            from app.services import planner
            planner.observe(db)
        except Exception:               # noqa: BLE001 — never let it stop the jobs sync
            log.warning("Could not update started builds", exc_info=True)
        db.commit()


RESEARCH_ACTIVITIES = (3, 4, 5, 8)   # TE, ME, copying, invention


def _owner_text(j: IndustryJob, corps: dict) -> str:
    if j.owner_type != "corporation":
        return "personal job"
    c = corps.get(j.owner_id)
    return f"[{c.ticker}] corp job" if c and c.ticker else "corp job"


def queue_job_alerts(db: Session) -> int:
    """DMs for finished jobs: watched manufacturing (groups/keywords) and, if switched on,
    research. Once per job. DB-only (no ESI): every 5 minutes."""
    return _manufacturing_alerts(db) + _research_alerts(db)


def _manufacturing_alerts(db: Session) -> int:
    if not prefs.is_enabled(db, "industry_job_ready"):
        return 0
    rules, keywords = prefs.industry_rules(db)
    if not rules and not keywords:
        return 0
    now = utcnow()
    done = db.scalars(select(IndustryJob).where(
        IndustryJob.activity_id == 1,
        (IndustryJob.status == "ready") | (IndustryJob.end_date <= now))).all()
    names = {e.entity_id: e.name for e in db.scalars(select(EntityName).where(
        EntityName.entity_id.in_({j.installer_id for j in done})))}
    corps = {c.corporation_id: c for c in db.scalars(select(Corporation))}
    base = get_settings().base_url
    queued = 0
    for j in done:
        ti = db.get(TypeInfo, j.product_type_id) if j.product_type_id else None
        if ti is None:
            continue  # type not looked up yet; next run
        rule = prefs.job_rule_match(j.activity_id, ti.name, ti.group_name, rules, keywords)
        if not rule:
            continue
        who = names.get(j.installer_id, str(j.installer_id))
        if enqueue(db, ref=f"job:{j.job_id}", kind="industry_job_ready",
                   title=f"🏭 {ti.name} ready for delivery",
                   body=(f"**{j.runs}× {ti.name}** ({ti.group_name or 'item'}) finished.\n"
                         f"**Installer:** {who} · {_owner_text(j, corps)}\n"
                         f"**Watched because:** {rule}"),
                   url=f"{base}/industry/jobs", line=f"{j.runs}× {ti.name} · {who}",
                   type_id=j.product_type_id, author_id=j.installer_id):
            queued += 1
    return queued


def _research_alerts(db: Session) -> int:
    if not prefs.is_enabled(db, "research_job_ready"):
        return 0
    now = utcnow()
    done = db.scalars(select(IndustryJob).where(
        IndustryJob.activity_id.in_(RESEARCH_ACTIVITIES),
        (IndustryJob.status == "ready") | (IndustryJob.end_date <= now))).all()
    if not done:
        return 0
    ids = {j.installer_id for j in done} | {j.blueprint_type_id for j in done} \
        | {j.product_type_id for j in done if j.product_type_id}
    names = {e.entity_id: e.name for e in db.scalars(select(EntityName).where(
        EntityName.entity_id.in_(ids)))}
    corps = {c.corporation_id: c for c in db.scalars(select(Corporation))}
    base = get_settings().base_url
    queued = 0
    for j in done:
        what = names.get(j.product_type_id or j.blueprint_type_id, "a blueprint")
        activity = ACTIVITY_NAMES.get(j.activity_id, "Research")
        who = names.get(j.installer_id, str(j.installer_id))
        if enqueue(db, ref=f"job:{j.job_id}", kind="research_job_ready",
                   title=f"🔬 {activity} finished: {what}",
                   body=(f"**{activity}** of **{what}** ({j.runs} run{'s' if j.runs != 1 else ''})"
                         f" is ready to deliver.\n**Installer:** {who} · {_owner_text(j, corps)}"),
                   url=f"{base}/industry/jobs", line=f"{activity}: {what} · {who}",
                   type_id=j.blueprint_type_id, author_id=j.installer_id):
            queued += 1
    return queued


def _check_job_alerts_sync() -> None:
    with session_scope() as db:
        queue_job_alerts(db)


async def check_job_alerts() -> None:
    await asyncio.to_thread(_check_job_alerts_sync)       # off the loop, like the other alerts


# ---------------------------------------------------------------- blueprints

def _replace_blueprints(db: Session, owner_type: str, owner_id: int, rows: list[dict]) -> None:
    now = utcnow()
    db.execute(delete(Blueprint).where(Blueprint.owner_type == owner_type,
                                       Blueprint.owner_id == owner_id))
    for b in rows:
        db.merge(Blueprint(
            item_id=b["item_id"], owner_type=owner_type, owner_id=owner_id,
            type_id=b["type_id"], location_id=b["location_id"],
            location_flag=b.get("location_flag", ""), quantity=b.get("quantity", -1),
            material_efficiency=b.get("material_efficiency", 0),
            time_efficiency=b.get("time_efficiency", 0), runs=b.get("runs", -1),
            last_seen_at=now))


async def _sync_divisions(db: Session, corp_id: int) -> None:
    try:
        res = await _corp_get(db, corp_id, SCOPE_DIVISIONS, f"divisions:{corp_id}",
                              f"/corporations/{corp_id}/divisions", paged=False)
    except esi.EsiError as e:
        log.warning("Division names unavailable for %s: %s", corp_id, e)
        return
    if res is None or res.not_modified:
        return
    for d in res.data.get("hangar", []):
        key = f"division:{corp_id}:{d['division']}"
        row = db.get(Setting, key) or Setting(key=key, value="")
        row.value = d.get("name") or f"Division {d['division']}"
        db.add(row)
    db.commit()


def division_names(db: Session, corp_id: int) -> dict[str, str]:
    """location_flag (CorpSAG1..7) -> division name."""
    from app.services import memo
    keys = [f"division:{corp_id}:{n}" for n in range(1, 8)]
    # the seven names in one read, remembered for the request
    named = memo.remember(db, ("divisions", corp_id), lambda: dict(db.execute(
        select(Setting.key, Setting.value).where(Setting.key.in_(keys))).all()))
    return {f"CorpSAG{n}": named.get(keys[n - 1]) or f"Division {n}" for n in range(1, 8)}


def _owner_blueprints(db: Session, owner_type: str, owner_id: int) -> list[dict]:
    return [{"location_id": b.location_id, "location_flag": b.location_flag}
            for b in db.scalars(select(Blueprint).where(Blueprint.owner_type == owner_type,
                                                        Blueprint.owner_id == owner_id))]


async def _place_character(db: Session, tok: EsiToken, budget) -> None:
    """Which structure each of a character's blueprints is in (see services/places)."""
    cid = tok.character_id
    bps = _owner_blueprints(db, "character", cid)
    if not bps:
        return
    token = await esi.access_token(db, cid)
    can_assets = tok.character.track_assets and SCOPE_CHAR_ASSETS in tok.scope_set

    async def fetch():
        return await esi.get_cached_paged(db, f"assets:char:{cid}",
                                          f"/characters/{cid}/assets", token=token)

    async def names(ids):
        return await esi.post(f"/characters/{cid}/assets/names", ids, token=token)

    await places.locate(db, "character", cid, bps,
                        fetch_assets=fetch if can_assets else None,
                        post_names=names if can_assets else None,
                        token=token if SCOPE_STRUCTURES in tok.scope_set else None,
                        budget=budget)


async def _place_corporation(db: Session, corp_id: int, budget) -> None:
    bps = _owner_blueprints(db, "corporation", corp_id)
    if not bps:
        return
    can_assets = bool(_corp_candidates(db, corp_id, SCOPE_CORP_ASSETS))

    async def fetch():
        return await _corp_get(db, corp_id, SCOPE_CORP_ASSETS, f"assets:corp:{corp_id}",
                               f"/corporations/{corp_id}/assets")

    async def names(ids):
        token = await _corp_token(db, corp_id, SCOPE_CORP_ASSETS)
        if not token:
            return []
        return await esi.post(f"/corporations/{corp_id}/assets/names", ids, token=token)

    await places.locate(db, "corporation", corp_id, bps,
                        fetch_assets=fetch if can_assets else None,
                        post_names=names if can_assets else None,
                        token=await _corp_token(db, corp_id, SCOPE_STRUCTURES), budget=budget)


async def sync_blueprints() -> None:
    with session_scope() as db:
        type_ids: set[int] = set()
        budget = resolver.LookupBudget(get_settings().max_location_lookups_per_sync)
        for tok in _personal_tokens(db, SCOPE_CHAR_BPS, "industry"):
            cid = tok.character_id
            try:
                token = await esi.access_token(db, cid)
                res = await esi.get_cached_paged(db, f"bps:char:{cid}",
                                                 f"/characters/{cid}/blueprints", token=token)
            except (esi.EsiError, esi.NoValidToken) as e:
                log.warning("Blueprint sync failed for %s: %s", cid, e)
                db.commit()
                continue
            if not res.not_modified:
                _replace_blueprints(db, "character", cid, res.data)
                type_ids |= {b["type_id"] for b in res.data}
            db.commit()  # per owner: blueprints + ETag together, lock released
            try:
                await _place_character(db, tok, budget)
            except (esi.EsiError, esi.NoValidToken) as e:
                log.info("Couldn't place %s's blueprints: %s", tok.character.name, e)
                db.rollback()

        for corp_id in _tracked_corp_ids(db):
            await _sync_divisions(db, corp_id)
            try:
                res = await _corp_get(db, corp_id, SCOPE_CORP_BPS, f"bps:corp:{corp_id}",
                                      f"/corporations/{corp_id}/blueprints")
            except esi.EsiError as e:
                log.warning("Corp blueprint sync failed for %s: %s", corp_id, e)
                db.commit()
                continue
            if res is None:
                continue  # nobody linked with the Director role
            if not res.not_modified:
                _replace_blueprints(db, "corporation", corp_id, res.data)
                type_ids |= {b["type_id"] for b in res.data}
                log.info("Corp blueprints synced: %d", len(res.data))
            db.commit()
            try:
                await _place_corporation(db, corp_id, budget)
            except esi.EsiError as e:
                log.info("Couldn't place corp %s blueprints: %s", corp_id, e)
                db.rollback()

        await resolver.resolve_names(db, type_ids)
        # Categories (item 7): every blueprint type's market group, fetched once ever.
        all_types = set(db.scalars(select(Blueprint.type_id).distinct()))
        infos = await resolve_types(db, all_types, budget=BLUEPRINT_TYPE_LOOKUPS)
        await resolve_market_groups(db, {t.market_group_id for t in infos.values()
                                         if t.market_group_id})
        db.commit()
