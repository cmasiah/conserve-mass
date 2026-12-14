"""Notification preferences: which Discord DMs you want, and which industry jobs to watch.

Stored as rows in the `settings` table (keys starting with "notify:"), cached in memory
and refreshed whenever the settings page saves.
"""
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Setting

PREFIX = "notify:"


@dataclass(frozen=True)
class Kind:
    key: str
    label: str
    help: str
    group: str
    default: bool = True   # only for kinds that existed before; new kinds start off


KINDS: list[Kind] = [
    Kind("new_contract", "New courier or bulk job received",
         "A courier: from, route, m³, reward. A bulk job: m³ and the price or quote, if there is one.", "Hauling"),
    Kind("expiring", "Unaccepted contract expiring soon",
         "A courier or bulk contract to the corp nobody has accepted, or your return contract the requester "
         "hasn't accepted, expires within the warning window below.", "Hauling"),
    Kind("delivery_due", "Delivery deadline approaching",
         "An accepted courier is near its delivery deadline.", "Hauling"),
    Kind("status_accepted", "Return contract accepted",
         "A bulk job's requester accepted your return contract (never when you accept a job).", "Hauling"),
    Kind("return_mismatch", "Return contract doesn't match the job",
         "Right away when a return holds items that were never part of the bulk job (or more than came in), "
         "or was made away from the drop-off system.", "Hauling"),
    Kind("status_failed", "Contract failed", "", "Hauling"),
    Kind("status_cancelled", "Contract cancelled by issuer", "", "Hauling"),
    Kind("status_deleted", "Contract deleted by issuer", "", "Hauling"),
    Kind("status_rejected", "Contract rejected", "", "Hauling"),
    Kind("inbox_contract", "Contract waiting in the Contracts inbox",
         "An item exchange waiting on you: a purchase, or a haul from someone not on your bulk list. "
         "One per issuer per hour.", "Hauling"),
    Kind("jf_fuel_low", "Jump freighter low on isotopes",
         "A hull has fewer isotopes aboard than the limit set in the Command Center's Fuel panel.", "Hauling"),
    Kind("char_accepted", "Your contract accepted",
         "Someone accepted a contract one of your characters (or the corp) put up: a sale or an exchange.",
         "Character/Corp"),
    Kind("char_expiring", "Your contract expiring unaccepted",
         "A contract one of your characters (or the corp) put up hasn't been accepted and expires within "
         "the warning window.", "Character/Corp"),
    Kind("sp_free", "Free skillpoints (every Tuesday)",
         "Claim them in the New Eden Store. Once each Tuesday, while you're awake.",
         "Character/Corp"),
    Kind("skill_queue", "Skill queue empty, paused or nearly done",
         "Empty or paused queue, or under 5 days left.", "Character/Corp"),
    Kind("industry_job_ready", "Watched ship or item built",
         "A job matching the groups or keywords below is ready.",
         "Industry"),
    Kind("research_job_ready", "Research job finished",
         "ME/TE research, copying or invention is ready.",
         "Industry", default=False),
    Kind("slots_idle", "Free industry slots",
         "Manufacturing or reaction slots sitting idle.",
         "Industry", default=False),
    Kind("stock_low", "Stockpile under its minimum",
         "A watched place is below the minimum set on Materials.", "Industry"),
    Kind("cherry_low", "Cherry Orchard hull or part running low",
         "A hull or part in the Cherry Orchard is at its red number (set in the Cherry settings).", "Industry"),
    Kind("orchard_order", "Blueprint request from a corp mate",
         "Someone ordered blueprints on the Orchard page.", "Industry"),
    Kind("pi_extractor", "PI extractor ending",
         "Per character: how many planets have an extractor stopping within 4 hours (or stopped), with the planets listed.", "Industry"),
    Kind("order_undercut", "Sell order undercut",
         "Someone lists the same item cheaper in the same market.",
         "Industry"),
    Kind("spam_detected", "Possible contract spam",
         "An issuer was auto-muted for posting too many contracts.", "Safety & system"),
    Kind("token_invalid", "ESI login expired",
         "A character needs re-linking.", "Safety & system"),
    Kind("update_available", "New main release",
         "Once per stable release. Betas never ping.",
         "Safety & system"),
]


@dataclass(frozen=True)
class Switch:
    """One toggle on the settings page. Most control one kind; a few cover several
    closely related contract updates, so the page stays short."""
    key: str
    label: str
    help: str
    group: str
    covers: tuple[str, ...]


_COMBINED = {
    "status_closed": ("Contract cancelled, failed, deleted or rejected",
                      "A courier to the corp was cancelled or deleted by its issuer, failed, or was rejected.",
                      ("status_failed", "status_cancelled", "status_deleted", "status_rejected")),
}
_IN_COMBINED = {k: sw for sw, (_l, _h, ks) in _COMBINED.items() for k in ks}


def _switches() -> list[Switch]:
    out, done = [], set()
    for k in KINDS:
        sw = _IN_COMBINED.get(k.key)
        if sw is None:
            out.append(Switch(k.key, k.label, k.help, k.group, (k.key,)))
        elif sw not in done:
            done.add(sw)
            label, help_, covers = _COMBINED[sw]
            out.append(Switch(sw, label, help_, k.group, covers))
    return out


SWITCHES = _switches()
KIND_BY_KEY = {k.key: k for k in KINDS}
ALWAYS_ON = {"test"}  # the System page's test DM

# Industry watch rules: matched against the built item's ESI group name.
# Only manufacturing jobs are considered (research has its own alert above).
CAPITAL_GROUPS = frozenset({"Carrier", "Dreadnought", "Lancer Dreadnought", "Force Auxiliary",
                            "Capital Industrial Ship", "Supercarrier", "Titan", "Freighter",
                            "Jump Freighter"})


@dataclass(frozen=True)
class Rule:
    label: str
    groups: frozenset[str]
    legacy: str          # older setting this inherits from until the page is saved


INDUSTRY_RULES: dict[str, Rule] = {
    "freighters": Rule("Freighters", frozenset({"Freighter"}), "freighters"),
    "jump_freighters": Rule("Jump Freighters", frozenset({"Jump Freighter"}), "freighters"),
    "rorquals": Rule("Rorquals", frozenset({"Capital Industrial Ship"}), "capitals"),
    "capitals": Rule("All capital ships", CAPITAL_GROUPS, "capitals"),
    "supers": Rule("Supercarriers", frozenset({"Supercarrier"}), "supercaps"),
    "titans": Rule("Titans", frozenset({"Titan"}), "supercaps"),
}
RULE_HELP = {
    "capitals": "Carriers, dreadnoughts, FAX, Rorquals, freighters, JFs, supers and titans",
}

_cache: dict[str, str] | None = None


def _load(db: Session) -> dict[str, str]:
    global _cache
    if _cache is None:
        _cache = {s.key: s.value for s in
                  db.scalars(select(Setting).where(Setting.key.like(f"{PREFIX}%")))}
    return _cache


def invalidate() -> None:
    global _cache
    _cache = None


def _flag(db: Session, key: str, default: bool) -> bool:
    v = _load(db).get(PREFIX + key)
    return default if v is None else v == "1"


def skip_own(db: Session) -> bool:
    """Leave out contract news where the other side is one of your own linked characters."""
    return _flag(db, "skip_own", True)


def is_enabled(db: Session, kind: str) -> bool:
    if kind in ALWAYS_ON:
        return True
    k = KIND_BY_KEY.get(kind)
    return _flag(db, kind, k.default if k else True)


def _rule_on(db: Session, key: str) -> bool:
    """A rule's saved value; before the page is saved with it, whatever the older,
    coarser setting said (those defaulted on), so upgrading changes nothing."""
    saved = _load(db).get(f"{PREFIX}industry:{key}")
    if saved is not None:
        return saved == "1"
    legacy = _load(db).get(f"{PREFIX}industry:{INDUSTRY_RULES[key].legacy}")
    return True if legacy is None else legacy == "1"


def industry_rules(db: Session) -> tuple[set[str], list[str]]:
    rules = {key for key in INDUSTRY_RULES if _rule_on(db, key)}
    raw = _load(db).get(PREFIX + "industry:keywords", "")
    keywords = [w.strip().lower() for w in raw.replace("\n", ",").split(",") if w.strip()]
    return rules, keywords


def job_rule_match(activity_id: int, product_name: str | None, group_name: str | None,
                   rules: set[str], keywords: list[str]) -> str | None:
    """Return the label of the first matching watch rule, or None."""
    if activity_id != 1:  # manufacturing only
        return None
    # Most specific rule first, so a titan says "Titans", not "All capital ships".
    for key in sorted(rules, key=lambda k: len(INDUSTRY_RULES[k].groups)):
        rule = INDUSTRY_RULES[key]
        if group_name in rule.groups:
            return rule.label
    name = (product_name or "").lower()
    for kw in keywords:
        if kw in name:
            return f'keyword "{kw}"'
    return None


def expiry_hours(db: Session) -> int:
    """How long before a deadline the 'expiring' / 'due' warnings fire. Set on the
    Notifications page; until then, EXPIRY_WARNING_HOURS from the environment (24)."""
    from app.config import get_settings
    v = _load(db).get(PREFIX + "expiry_hours")
    try:
        return max(1, min(720, int(v))) if v else get_settings().expiry_warning_hours
    except ValueError:
        return get_settings().expiry_warning_hours


def _set(db: Session, key: str, value: str) -> None:
    row = db.get(Setting, PREFIX + key) or Setting(key=PREFIX + key, value=value)
    row.value = value
    db.add(row)


def reminder_clock(db: Session) -> tuple[str, int, int]:
    """(time zone name or '', first hour, last hour) for weekly reminders. Set on the
    Notifications page (never in code), so a reminder arrives while you are awake."""
    v = _load(db)

    def hour(key: str, default: int) -> int:
        try:
            return max(0, min(23, int(v.get(PREFIX + key, default))))
        except (TypeError, ValueError):
            return default
    return (v.get(PREFIX + "tz", "") or "").strip(), hour("awake_from", 9), hour("awake_to", 21)


def set_timezone(db: Session, tz: str) -> bool:
    """Save a time zone name on its own (the full save resets every switch it isn't sent)."""
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        return False
    _set(db, "tz", tz)
    db.commit()
    invalidate()
    return True


def save(db: Session, form: dict[str, str]) -> None:
    """form: submitted checkbox names (present = on) plus 'industry_keywords'."""
    for sw in SWITCHES:
        on = "1" if form.get(f"kind_{sw.key}") else "0"
        for kind in sw.covers:
            _set(db, kind, on)
    for key in INDUSTRY_RULES:
        _set(db, f"industry:{key}", "1" if form.get(f"rule_{key}") else "0")
    _set(db, "industry:keywords", (form.get("industry_keywords") or "").strip()[:1000])
    tz = (form.get("reminder_tz") or "").strip()
    if tz:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
            _set(db, "tz", tz)
        except Exception:  # noqa: BLE001 — unknown name: keep what was saved
            pass
    for f, key in (("awake_from", "awake_from"), ("awake_to", "awake_to")):
        if (form.get(f) or "").strip().isdigit():
            _set(db, key, str(max(0, min(23, int(form[f])))))
    _set(db, "skip_own", "1" if form.get("skip_own") else "0")
    hours = (form.get("expiry_hours") or "").strip()
    if hours.isdigit():
        _set(db, "expiry_hours", str(max(1, min(720, int(hours)))))
    db.commit()
    invalidate()


def snapshot(db: Session) -> dict:
    """Everything the settings page needs."""
    rules, keywords = industry_rules(db)
    groups: dict[str, list[tuple[Switch, bool]]] = {}
    for sw in SWITCHES:
        # A combined switch shows on if any part is on (older settings may differ);
        # saving the page sets all its parts the same.
        groups.setdefault(sw.group, []).append(
            (sw, any(is_enabled(db, k) for k in sw.covers)))
    return {"groups": groups,
            "rules": [(key, r.label, RULE_HELP.get(key) or ", ".join(sorted(r.groups)),
                       key in rules) for key, r in INDUSTRY_RULES.items()],
            "keywords": keywords, "expiry_hours": expiry_hours(db), "skip_own": skip_own(db),
            "reminder_tz": reminder_clock(db)[0], "awake_from": reminder_clock(db)[1],
            "awake_to": reminder_clock(db)[2]}
