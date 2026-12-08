# Audit report — Conserve Mass Ops

Branch `auto/audit-and-optimize`, cut from `beta` at `f004ff6` (#108). Unattended run, 2026-12-06.
Baseline before any change: **481 tests passed**.

## 1. Architecture map

| Layer | What is there |
|---|---|
| Runtime | Python 3.12 (`python:3.12-slim`), one container, one uvicorn worker, `tini` + `gosu` entrypoint that runs `alembic upgrade head` then the app |
| Web | FastAPI 0.115 / Starlette, Jinja2 templates (autoescape on), signed-cookie sessions (`SessionMiddleware`), 176 routes in 16 routers under `app/web/routes/` |
| Data | SQLite in WAL mode at `/config/conserve-mass.db`, SQLAlchemy 2.0 ORM, Alembic (44 revisions), nightly online backup to `/config/backups` |
| Background | APScheduler `AsyncIOScheduler` in-process (`app/jobs/scheduler.py`): contracts, industry (skills/jobs/blueprints/assets), wallets, orders, planets, alerts, prices, SDE, incursions, version check, backup, icon prune |
| Bot | `discord.py` client in the same event loop (`app/discord_bot.py`): owner DMs plus `/contracts`, `/sync`, `/freight`, `/freight_bulk` |
| External APIs | EVE ESI + EVE SSO (OAuth2, JWT checked against CCP's JWKS), CCP static data zip (HTTP range reads), CCP image server (disk-cached), Jita price feed with fallback, GitHub + GHCR (update check), Discord |
| Secrets | `.env` in the appdata folder; ESI tokens Fernet-encrypted at rest (`TOKEN_ENCRYPTION_KEY`) |
| Updates | The app never touches Docker: it drops a request file that the host watcher (`unraid/update-watcher.sh`) acts on |
| Code size | ~26.8k lines of Python in `app/`, 43 test files |

Request path: `require_user` (session) on every router → sync or async handler → `get_db`
session (per-request memo) → services → templates. Writes follow the "network first, short
write after" rule documented in `app/db.py`.

## 2. Findings

Severity: **CRITICAL** exploitable without login · **HIGH** auth bypass under a
misconfiguration, or a page/sync that breaks · **MEDIUM** hardening · **LOW** polish.

### Security

| ID | Sev | Finding |
|---|---|---|
| S1 | HIGH | `app/main.py` signs sessions with the literal `"dev-only-insecure"` when `SESSION_SECRET` is empty. The repo is public, so with that variable unset anyone can forge a `cmass_session` cookie containing a `user` and get full access. |
| S2 | MEDIUM | No security response headers: pages can be framed (clickjacking), no `nosniff`, full referrer leaks to the outbound EveWho/zKill links. |
| S3 | MEDIUM | A session is trusted for 14 days without re-checking the character still exists / is still allowed. Removing a character does not end its session. *Deferred — see §3.* |
| S4 | LOW | With `ADMIN_CHARACTER_IDS` empty, the first EVE login becomes the admin (trust on first use). Documented behaviour; set the variable on any server reachable from outside. |
| S5 | LOW | uvicorn runs with `--forwarded-allow-ips=*`. Only matters if the port is reachable without the reverse proxy. |

Checked and found sound (no change needed):
- **Auth coverage:** all 176 routes enumerated from the live app; only `/healthz`, `/login`, `/auth/login`, `/auth/callback`, `/logout` are reachable without a session, as intended.
- **CSRF:** every POST checks the session token; cookies are `SameSite=Lax`.
- **Object ownership:** manufacturing builds and tasks are filtered by account (`_mine`, `mfg_tasks.scope`, `edit_task`).
- **SQL injection:** all queries are ORM/parameterised; the one f-string is an integer PRAGMA.
- **XSS:** autoescape on; the five `| safe` uses are constants; client-side `innerHTML` either escapes or re-uses server-rendered HTML; JSON islands use `tojson`.
- **Redirects / paths:** `back=` targets are prefix-checked; log download and icon routes reject traversal; rollback tags are validated twice (app and host script).
- **Secrets:** nothing sensitive is logged; tokens are encrypted; CI refuses tracked `.env`/`.db` files.

### Correctness

| ID | Sev | Finding |
|---|---|---|
| B1 | HIGH | `app/web/routes/hauls.py::_split_alternative` uses `bulk_plan` without importing it → `NameError` (HTTP 500) on the haul plan page whenever an equal-trips alternative exists. Its result is also never passed to the template, so the "Equal trips / Fill each trip first" card from #84 can never show. |
| B2 | HIGH | `app/services/jf_pricing.py::quote_bulk_job` calls `quote_chain`, which was renamed to `quote_jobs` → `NameError` for any caller. |
| B3 | HIGH | `app/esi/client.py::_send` does not catch network errors (timeout, DNS, reset). Most sync loops only catch `EsiError`, so one dropped connection aborts the whole job for every remaining character. Malformed rate-limit headers (`int()` on a date-style `Retry-After`) also raise. |
| B4 | MEDIUM | A failed token refresh that is not a revocation (SSO 5xx, network) escapes as `SSOError`/`httpx` error, again past the `EsiError`/`NoValidToken` handlers. |
| B5 | LOW | Rounding edges: `required_trips` and the under-10 branch of `buffered` use a bare `ceil` on a float product (other call sites already subtract an epsilon); `undercut` steps a full 10-ISK-class tick down from an exact power of ten (10,000.00 → 9,990 instead of 9,999). |

### Performance

| ID | Sev | Finding |
|---|---|---|
| P1 | MEDIUM | N+1: `Contract.customer` is lazy-loaded per row in the contract tables, Discord `/contracts`, structures and revenue (locations are already joined). |
| P2 | MEDIUM | `jump.search_systems` loads every solar system as an ORM object on each autocomplete keystroke. |
| P3 | LOW | Missing indexes on columns filtered constantly: `notifications.status` (polled every 20 s), `contracts(type, status)`, `contracts.date_completed`, `assets.location_id`, `locations.system_id`. |
| P4 | LOW | Group names (`sde_groups`) are re-read from the database in three places although `mfg.groups()` already caches them. |

### Code quality

- Unused imports/variables reported by pyflakes in 11 modules; an f-string with no placeholders.
- Duplicated logic is limited: freight quoting is already shared between web and bot through `services/freight.py`; the remaining duplicate is the group-name lookup (P4).
- No float money bugs beyond B5: ISK values are rounded to cents at the edges (`_money`), material maths uses `ceil(round(x, 2))`.
- No blocking network calls on the event loop (all HTTP is `httpx.AsyncClient`); disk work for backups and icon pruning already runs in threads.

## 3. Completed Changes & Review Guide

Final state: **505 tests pass** (481 before + 24 new), pyflakes clean apart from two
deliberate leftovers (`old_cats` in `cherry.py`, a `noqa` import in `haul_pricing.py`).
No linter or type checker is configured in the repo, so none was run beyond pyflakes.
The app was also booted for real on a freshly migrated database (`/healthz` 200 with the new
headers, `/` redirects to `/login`).

Nothing was pushed. Four commits on `auto/audit-and-optimize`, one per phase, each
revertable on its own.

### 3.1 Files changed, and why

| File | Why |
|---|---|
| `app/main.py` | S1: no fixed fallback signing key (random per start when `SESSION_SECRET` is unset). S2: `SecurityHeaders` middleware. |
| `app/esi/client.py` | B3: network errors retried (2 extra tries, 0.5 s then 1 s), then raised as `EsiError(503)`; after giving up, later calls skip the retries for 30 s so a page doesn't wait several times. Rate-limit headers parsed safely and capped at 15 min; non-JSON 200s become `EsiError(502)`. B4: a non-revocation refresh failure becomes `EsiError(503)` and leaves the token valid. |
| `app/web/routes/hauls.py` | B1: import `bulk_plan` in `_split_alternative`; pass `split_alt` to the template. |
| `app/services/jf_pricing.py` | B2: `quote_bulk_job` calls `quote_jobs`. B5: `required_trips` epsilon. Unused import removed. |
| `app/services/mfg.py` | B5: `buffered` epsilon. P4: `group_names()` / `category_names()` on the existing static-data cache. Dead variable removed. |
| `app/services/mfg_supply.py` | B5: `undercut` of an exact power of ten uses the finer tick (10,000 → 9,999). |
| `app/models/couriers.py` | P1: `Contract.customer` is loaded with the contract (`lazy="joined"`). P3: two indexes. |
| `app/models/core.py`, `app/models/industry.py` | P3: indexes on `notifications.status`, `locations.system_id`, `assets.location_id`. |
| `migrations/versions/0045_audit_indexes.py` | P3: creates the five indexes; idempotent; `downgrade` drops them. No column or data changes. |
| `app/services/jump.py` | P2: system search uses an in-memory index (table fingerprint checked per search, 10-minute backstop, cleared on map import). |
| `app/services/cherry.py`, `app/web/routes/pages.py` | P4: group/category names from the shared cache instead of three separate table reads. Unused imports removed. |
| `app/services/haul_plan.py`, `mfg_window.py`, `npc_bpo.py`, `reminders.py`, `app/web/routes/cherry.py` | Unused imports / dead variables only. |
| `tests/test_audit_smoke.py` | New: 24 tests (see 3.3). |
| `tests/conftest.py` | Clears the in-memory lookups between tests. |
| `tests/test_migrations.py` | Head revision is now `0045_audit_indexes`. |
| `AUDIT_REPORT.md` | This report. |

Measured effect of P1 (statements per page load, 60 open + 60 finished contracts seeded):
`/contracts` 79 → 19, `/hauls/plan` 83 → 23, and both are now flat as contracts are added
(before: one more query per contract).

### 3.2 Fixed vs deferred

**Fixed:** S1, S2, B1, B2, B3, B4, B5, P1, P2, P3, P4, and the lint findings.

**Deferred (lower priority, or a decision that is yours):**

| ID | Why it was left |
|---|---|
| S3 | Re-checking the session against the database on every request is a behaviour change (and most tests log in without a stored character). Suggested: check that the character still exists and end the session if not. |
| S4 | First-login-becomes-admin is documented, intended behaviour. Set `ADMIN_CHARACTER_IDS` to close it. |
| S5 | `--forwarded-allow-ips=*` depends on how the container is exposed; changing it could break a working proxy setup. |
| — | No Content-Security-Policy: the templates use inline scripts and styles, so a useful policy needs nonces across every template. |
| — | Rolling the image back across *any* migration needs the database downgraded first (the older image's `alembic upgrade head` does not know the newer revision). Pre-existing; the commands are in 3.4. |
| — | The remaining 36 `except Exception` blocks were reviewed: each logs and carries on by design (sync loops, optional lookups). Left as they are. |

### 3.3 Things to look at when reviewing

1. **The "Equal trips / Fill each trip first" card can now appear on the haul plan page.**
   It was written in #84 but could never show (and crashed when it tried). It appears only
   when the other split has the same trip count and differs in cost by at least 0.5%. The
   markup is unchanged from #84 and has **not** been through `scripts/layout_check.py` in
   this run; do that before shipping.
2. **Sessions when `SESSION_SECRET` is unset** now end at every restart. With it set (any
   working install), nothing changes.
3. **ESI outage behaviour:** a sync that hits a dropped connection now logs
   `ESI unreachable for …` and skips that character instead of raising out of the job.
4. **`undercut(10,000.00)`** now lists at 9,999.00 rather than 9,990.00. Every other price
   is unchanged.
5. `Contract.customer` is now always joined. No query result changes; contract loads are
   one statement instead of one plus one per customer.

What `tests/test_audit_smoke.py` covers: app start and module imports; every route in the
live route table refuses an anonymous request; every POST refuses a missing CSRF token; a
cookie signed with the old fallback key is rejected; security headers; build ownership;
log-download traversal; undercut / buffer / trip / material rounding and zero edges; bulk
quote and split-alternative paths; ESI retry, outage, header and non-JSON handling; token
refresh outage; contract-list query count; system-search cache; group-name cache; the
index migration up, down and up again.

### 3.4 Commands

Test locally (Python 3.12, as in CI):

```
# the branch was not pushed; it is delivered as audit-and-optimize.patch
git fetch origin
git checkout -b auto/audit-and-optimize origin/beta
git am -3 audit-and-optimize.patch
pip install -r requirements.txt pytest
# run the usual privacy grep over app/ tests/ migrations/: it must print nothing
pytest -q                                   # 505 passed
pytest -q tests/test_audit_smoke.py         # the 24 new ones, a few seconds
```

Try it on Unraid without publishing an image (from the source folder, on this branch):

```
docker build -t ghcr.io/cmasiah/conserve-mass:audit .
CMASS_IMAGE_TAG=audit docker compose up -d
docker logs -f conserve-mass                # expect "Running upgrade 0044_cherry_history -> 0045_audit_indexes"
curl -fsS http://127.0.0.1:<your port>/healthz
```

Go back to the published build afterwards. The database must step back first, using the
audit image while it is still running:

```
docker exec -u 99:100 conserve-mass alembic downgrade 0044_cherry_history
docker compose up -d                        # back on the tag in your .env
```

Merge (the repo's usual route: one PR into `beta`, squash, auto-merge once CI is green):

```
git push -u origin auto/audit-and-optimize
gh api repos/cmasiah/conserve-mass/pulls -f title='Audit: hardening, bug fixes, indexes' \
   -f head=auto/audit-and-optimize -f base=beta -f body='See AUDIT_REPORT.md'
gh api -X PUT repos/cmasiah/conserve-mass/pulls/<n>/ccr/auto_merge -f merge_method=squash
```

Revert:

```
git revert <phase commit>                   # one phase; see `git log --oneline origin/beta..`
git branch -D auto/audit-and-optimize       # before merging: drop the whole thing
git revert <squash commit on beta>          # after merging; run the downgrade above first
```
