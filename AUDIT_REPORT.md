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
| S3 | MEDIUM | A session is trusted for 14 days without re-checking the character still exists / is still allowed. Removing a character does not end its session. *Deferred — see §4.* |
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

- Unused imports/variables reported by pyflakes in 11 modules; an f-string with no placeholders; an unreachable `return` in `advertised_rate_card`.
- Duplicated logic is limited: freight quoting is already shared between web and bot through `services/freight.py`; the remaining duplicate is the group-name lookup (P4).
- No float money bugs beyond B5: ISK values are rounded to cents at the edges (`_money`), material maths uses `ceil(round(x, 2))`.
- No blocking network calls on the event loop (all HTTP is `httpx.AsyncClient`); disk work for backups and icon pruning already runs in threads.
