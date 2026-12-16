# Conserve Mass Ops

Self-hosted ops app for the **Conserve Mass** corporation (EVE Online).
It tracks the corp's courier contracts, keeps a record of repeat customers, and sends you a Discord DM when work arrives.

- Single container: FastAPI with server-rendered pages, APScheduler and a discord.py bot.
- SQLite in `/config` (WAL mode, nightly online backups).
- Unraid-native: `PUID=99`/`PGID=100`, all state in `/mnt/user/appdata/conserve-mass`, host port configurable (default **8000**).

---

## 1. One-time setup

### 1a. Unraid storage
Shares → `appdata` → **Primary storage: Cache**, **Secondary: None**.
Settings → Global Share Settings → **Permit exclusive shares: Yes**.
With that, `/mnt/user/appdata` bypasses the FUSE layer, which SQLite needs to be reliable.

### 1b. EVE developer application
1. Go to https://developers.eveonline.com/applications and create an application.
2. Set **Callback URL** to `https://<your-npm-host>/auth/callback`. It must match `BASE_URL` + `/auth/callback` exactly.
3. Select these scopes: `esi-contracts.read_corporation_contracts.v1` and `esi-universe.read_structures.v1`.
   Also select the industry ones now so you don't have to edit the app later: `esi-industry.read_character_jobs.v1`, `esi-industry.read_corporation_jobs.v1`, `esi-skills.read_skills.v1`, `esi-skills.read_skillqueue.v1`, `esi-assets.read_assets.v1`, `esi-assets.read_corporation_assets.v1`, `esi-characters.read_blueprints.v1`, `esi-corporations.read_blueprints.v1`, `esi-corporations.read_divisions.v1`.
4. Copy the Client ID and Secret.

> The app never needs to be reachable from the internet. SSO redirects your *browser* to the callback, so a LAN-only NPM hostname works.

### 1c. Discord bot
1. Go to https://discord.com/developers/applications → New Application → **Bot** → Reset Token and copy it.
2. In **General Information**, copy the **Application ID**. Then open this link with your ID filled in and add the bot to a private server you're in:
   `https://discord.com/oauth2/authorize?client_id=YOUR_APP_ID&scope=bot+applications.commands&permissions=0`
   The bot needs no server permissions; it only joins so it can DM you.
3. In Discord, turn on Settings → Advanced → **Developer Mode**. Right-click your name → **Copy User ID**.
4. Right-click the server icon → **Privacy Settings** → allow **Direct Messages**.

No privileged intents are required.

### 1d. Config (Unraid terminal, no Python needed)
```bash
mkdir -p /mnt/user/appdata/conserve-mass
curl -fsSL https://raw.githubusercontent.com/cmasiah/conserve-mass/main/.env.example \
  -o /mnt/user/appdata/conserve-mass/.env
chmod 600 /mnt/user/appdata/conserve-mass/.env

openssl rand -base64 48 | tr -d '\n'; echo                  # -> SESSION_SECRET
openssl rand -base64 32 | tr '+/' '-_'                        # -> TOKEN_ENCRYPTION_KEY (valid Fernet key)

nano /mnt/user/appdata/conserve-mass/.env                     # paste values, Ctrl+O, Enter, Ctrl+X
```

**Back up `TOKEN_ENCRYPTION_KEY`.** If it's lost, the stored ESI tokens can't be decrypted and every character has to log in again.

## 2. Run

The image is built by GitHub Actions and published as `ghcr.io/cmasiah/conserve-mass` (public; it contains code only, no secrets).
On Unraid you only need a few files in `/mnt/user/appdata/conserve-mass-src`. The public `docker-compose.yml` holds only generic defaults; your own values go in two **local** files that are never committed and never overwritten by `update.sh`:

| Local file | Holds | Template |
|---|---|---|
| `.env` (in this folder, not the app's `.env` in appdata) | `CMASS_PORT`, `TZ`, `CMASS_APPDATA`, `CMASS_IMAGE_TAG` (release channel) | `deploy.env.example` |
| `docker-compose.override.yml` | your reverse-proxy Docker network | `docker-compose.override.example.yml` |

```bash
mkdir -p /mnt/user/appdata/conserve-mass-src && cd /mnt/user/appdata/conserve-mass-src
RAW=https://raw.githubusercontent.com/cmasiah/conserve-mass/main
for f in docker-compose.yml update.sh deploy.env.example docker-compose.override.example.yml; do curl -fsSLO "$RAW/$f"; done
cp deploy.env.example .env                                         # set your port / timezone
cp docker-compose.override.example.yml docker-compose.override.yml # set your network name
nano .env; nano docker-compose.override.yml
bash update.sh
```
### Or: from the Unraid Docker tab (editable, with Unraid's Update)

Run as a Docker-tab container and Unraid gives it the usual **Edit** page (ports, paths, variables, network) and its **Update** menu entry. App settings stay in `/mnt/user/appdata/conserve-mass/.env` either way, and so does the database, so switching keeps everything.

```bash
# 1. Stop the Compose version (keeps appdata)
cd /mnt/user/appdata/conserve-mass-src && docker compose down
# 2. Put the template where Unraid looks for yours
curl -fsSL https://raw.githubusercontent.com/cmasiah/conserve-mass/main/unraid/conserve-mass.xml \
  -o /boot/config/plugins/dockerMan/templates-user/my-conserve-mass.xml
```
3. **Docker → Add Container → Template:** pick **conserve-mass** (under User templates).
4. Set **Repository** to `ghcr.io/cmasiah/conserve-mass:beta` for the beta channel (`:latest` is stable), **Network Type** to your proxy's network, and the ports (8000 for the app, 3001 for the Orchard, 3002 for the hauling site). **Apply.**

From then on: change anything with **Edit**, update with the container's **Update** entry (it appears when a new image is published), and the app's **Update now** button keeps working (the updater script sees the Docker-tab container and uses Unraid's own updater). To go back to a build, Edit and set Repository to its tag (`sha-<commit>` or a version).

The compose file sets Unraid labels, so the Docker tab shows the app's icon and a **WebUI** entry in the container's menu. To make WebUI open your proxy hostname instead of `IP:port`, set the `net.unraid.docker.webui` label in your `docker-compose.override.yml` (see the example file).

### Nginx Proxy Manager
Add a Proxy Host with:
- Forward Hostname: `conserve-mass`
- Port: `8000`
- Scheme: `http`
- SSL: your cert, Force SSL on

NPM must be on the network named in your `docker-compose.override.yml`. The host port (`CMASS_PORT`) is only for direct LAN access.
If `BASE_URL` is `https://…`, the session cookie is HTTPS-only, so log in through the NPM hostname, not `http://<server-ip>:<port>`.

## 3. First login
1. Open `BASE_URL` and click **Log in with EVE Online** as your CEO.
   With `ADMIN_CHARACTER_IDS` empty, the first character to log in becomes admin. After that, only admins (or the IDs you list) can log in.
2. Conserve Mass becomes the tracked corp, and your CEO becomes the contract poller.
3. Go to **System → Send test DM** to confirm Discord works.
4. Optional: **Characters → Link character** to add alts. Alts are stored for the upcoming character and industry features but can't log in.

## 4. How it works
- Every 60 seconds the scheduler checks whether ESI's cache for corp contracts (about 5 minutes) has expired. If it has, it fetches the list, using ETag and pagination.
- Only `courier` contracts **assigned to Conserve Mass** are stored. Every status change is written to `contract_events`.
- ESI only returns roughly the last 30 days of contracts, so this database is your permanent history.
- The Customers tab lists people with at least one **delivered** contract (toggle to show every issuer). Earnings and volume count delivered contracts only.
- Alerts go into an outbox table (`notifications`) with a unique constraint on (ref, kind). Restarts and Discord outages never lose an alert or send one twice.

| Alert | When |
|---|---|
| 🚚 New courier contract | A new, unexpired `outstanding` contract appears |
| ⏳ Expiring soon | An outstanding contract expires within `EXPIRY_WARNING_HOURS` |
| 📦 Accepted / ✅ Delivered | Status changes to `in_progress` / `finished` |
| ⏰ Delivery due | An accepted contract's deadline is within `EXPIRY_WARNING_HOURS` |
| ❌ Failed / 🚫 Cancelled / 🗑️ Deleted | Issuer or game state changed it |
| ⚠️ Token revoked | The refresh token was rejected, so you need to log in again |

Discord slash commands (owner only, work in DMs): `/contracts` and `/sync`.

### Spam & flood protection
- **Digests:** if more than `DIGEST_THRESHOLD` (3) alerts of one kind are waiting, you get one message ("🚚 37 new courier contracts", top 15 listed) instead of 37 pings. There are also at most 3 messages per 20 s and `DISCORD_MAX_MESSAGES_PER_HOUR` (30) per hour; extra alerts wait and get digested.
- **Auto-mute:** an issuer who posts more than `SPAM_CONTRACTS_PER_HOUR` (10) contracts within an hour (by EVE issue time) is muted automatically, their queued alerts are dropped, and you get **one** "possible spam" DM.
- **Mute / Block** on each customer's page. *Muted*: tracked, no pings. *Blocked*: no pings, hidden from the dashboard, no ESI lookups for their contracts. ESI can't reject contracts, so reject junk in-game.
- **ESI frugality:** the contract list is one call no matter how many contracts exist. Names are batched (one call per 1000 IDs); unknown locations are capped at `MAX_LOCATION_LOOKUPS_PER_SYNC` (25) per sync; IDs that can't be resolved are remembered for 24 h; the app pauses when a rate-limit bucket drops under 10%.

## Home
The landing page pulls together what needs a look right now, from data the app already has (it makes no extra ESI calls):
- **Needs attention:** auto-muted issuers, ESI logins to re-link, sync errors, Discord problems, available updates.
- **Hauling:** open and in-transit contracts, collateral at risk, ISK earned per week (last 8 weeks), next deadlines, top customers this month.
- **Industry:** free slots, jobs ready and finishing in the next 24 hours, characters with free slots (idle ones first), skill queues that are empty, paused or about to run out.

The previous dashboard is now **Services → Dashboard** (`/hauling`).

## Hauling Command Center (v2, in progress)
**Services → Command Center** (`/hauling-v2`) is the new hauling screen, built beside the current pages and reading the same contracts and jobs:
- **Board:** everything in four groups: Needs you, Ready, In flight, Delivered. Tick cards to plan them as one run; click a card for its items, customer, prices, cost and profit.
- **Map:** hubs, tether systems, jammed and incursion systems, pilots and the planned run. Schematic or true light-year layout. Right-click a system to mark it jammed or to route this plan around it.
- **Flight Manifest:** the run step by step (light years, isotopes, ISK, running totals, refits, fatigue holds). Tick steps off as you fly, mark a system jammed from its step, then book the fuel you burnt.
- **Fuel:** each pilot's pill shows the isotopes aboard its hull, in red when under your limit (100,000 by default; a Discord ping can be switched on or off under Notifications). Click a pill for the Fuel panel: range left, isotopes burnt in 7 and 30 days, days left at that rate, and every spare stack on any linked character or corp with where it sits. A planned run says what each hull burns and warns when it is short. All of it comes from the regular asset sync.
- **Quote & Simulate:** price a courier or a bulk job from a route, from pickup lines or from pasted items; save it, pin it to the Board as expected work, or copy it for Discord. Old bulk jobs can be re-priced with today's rules.

- **Ledger** (`/hauling-v2/ledger`): every finished courier and paid bulk job, and every saved quote, with what was paid next to the competitor's price and the rate card, the fuel and the profit. Each job is frozen once when it finishes and never recalculated. Totals for 30 days, 90 days or everything.
- **Credit ledger (private):** when you book a run that carried two or more couriers from the same customer, the Ledger notes what they paid, the fuel flown for them, what flying them together saved and what the pair would have been quoted as one run. It only records; nothing is shown to customers or taken off a price. A payout made by hand is noted with **Refunded in ISK**.
- **Setup** (`/hauling-v2/setup`): customers (link a main, its alts and an alt corp into one; trust, price tier, discount, no-quote message), Discord accounts that get a message instead of a quote, the detected fleet, every pricing value, competitor quotes, and the tether, kick-out and jammed lists.
- **Live jump fatigue** needs one more ESI scope, `esi-characters.read_fatigue.v1`. Tick it on your EVE developer application first, then use **Re-link for fatigue** beside each pilot on the Setup page. It is never asked for otherwise, because a scope that isn't ticked on the application makes sign-in fail.

- **Discord quotes:** `/freight` and `/freight_bulk` use the same engine as the Command Center. Every quote is shown only to the person who asked. A bulk list is taken as a Janice link only (the key saved on Setup → Discord, or `JANICE_API_KEY`; the same tab counts the calls made to Janice). **Setup → Served → Quotes for** keeps quotes to the hub-price corporations and Trusted customers. With `DISCORD_GUILD_ID` set, logging in also sets the customer's server nickname to their character and gives the Pilot and Cherry roles (`DISCORD_PILOT_ROLE_ID`, `DISCORD_CHERRY_ROLE_ID`; the bot's role needs Manage Nicknames and Manage Roles, above both). **Setup → Discord → Status updates** is Open, Slow or Paused (no quotes, for holidays) with a note and a back-on date; with `DISCORD_STATUS_CHANNEL_ID` set the bot keeps one service-status message in that channel saying so, lists the Fountain systems that can't be reached, and posts when a Fountain incursion starts or ends. **Command Center → Win / Loss** shows what became of each Discord quote: won when that customer (or their linked alt corp) contracts the same route within 7 days, lost after, by customer (with block, randomize and discount on each row) and by route. With `DISCORD_SUPPORT_CHANNEL_ID` set the bot keeps an **Open a ticket** button in that channel; a click or `/ticket` opens a private thread for the member, pings `DISCORD_DISPATCH_ROLE_ID`, and its Close button archives and locks it (one open ticket per member). Two locked channels can show the same in the sidebar by name (`DISCORD_STATUS_SIGN_ID`, `DISCORD_INCURSION_SIGN_ID`; the bot needs Manage Channels on them). A logged-in customer runs `/link` with their alt corporation's exact name; the request waits under **Setup → Discord** until you approve it, which puts the corporation in that customer's group and marks it Trusted. A courier over the volume or collateral limit is refused. Every quote given is kept in the Ledger. Someone you blocked on the Setup page (their Discord account, or the customer they belong to) gets your message instead of a quote, shown only to them.

- **Customer delivery alerts:** when a courier to the corp is delivered or a bulk job closes out, the customer gets a private message from the bot: the Discord account logged in as the character who sent it, or else their alts' accounts (characters in the same customer group, never a whole corporation). On by default; customers switch it with the buttons the bot keeps in `DISCORD_FREIGHT_CHANNEL_ID` or with `/alerts`, and `DISCORD_ALERTS_ROLE_ID` follows the switch. Your own linked characters never get them. They have their own hourly limit (`DISCORD_CUSTOMER_DMS_PER_HOUR`); someone the bot can't message (no shared server, messages closed) is skipped, not retried.
- **Discord page** (Services → Discord): everything the bot says and everyone it talks to. **Messages** holds what the bot keeps in your channels: the built-ins (service status, pricing, the alerts buttons, the Open a ticket button) and any message you add. Write in Discord markdown; `{collateral_free}` and the other variables listed beside the editor are filled in when it posts, and the bot edits the message by itself when that setting changes. A draft stays private until you press Post/Publish; Post anew moves it to the bottom of the channel; Take down removes it. **Customers** (rates, Discord accounts, blocks, alt-corp requests, bot replies), **Quotes** (win / loss), **Notifications** (your own DMs; the Admin sidebar keeps a shortcut), **Bot** (service status, which settings are set, Janice) and **Logs** (channel messages, customer DMs, your DMs) all live here.

The current hauling pages keep working unchanged until the new screen replaces them.

### Letting customers ask the bot for quotes (optional)
By default the freight commands answer only you. To open them to alliance members:
1. **A second EVE application.** At https://developers.eveonline.com/applications create another application with **no scopes**. Its only job is to tell the app which character signed in; no token is kept.
2. **A public address for one page.** Customers sign in on `/link`, so that page must be reachable from the internet. With Cloudflare Tunnel (needs a domain on Cloudflare):
   - Cloudflare dashboard → **Networking → Tunnels → Create a tunnel**, and run the `cloudflared` connector it gives you on the server (on Unraid: the `cloudflared` container from Community Applications, with the tunnel token).
   - On the tunnel's **Routes** tab → **Add route → Published application**. Hostname: a subdomain such as `link` on your domain. Service URL: `http://<the server's LAN address>:<the app's web port>`. Leave **Path** empty and leave the HTTP Host Header setting alone.
   - Use `https://<that hostname>` as `LINK_BASE_URL`, and set the second application's Callback URL to `LINK_BASE_URL` + `/link/callback`.
3. In the app's `.env` set `LINK_CLIENT_ID`, `LINK_CLIENT_SECRET`, `LINK_BASE_URL` and `DISCORD_FREIGHT_PUBLIC=true`, then restart.

What is exposed: requests that arrive under the `LINK_BASE_URL` hostname get the link page, its sign-in callback and the stylesheet, fonts and icon it needs. Every other address answers 404 under that hostname, even if the tunnel forwards everything. The same holds for anything that arrives under any name other than your `BASE_URL` hostname (a bare LAN IP address still works when no tunnel or proxy forwarded the request); if you open the app under a second name, list it in `TRUSTED_HOSTS`. You can see the page before setting any of this up: **Setup → Quote blocks → Preview link page**. Your normal address is unchanged and still needs no internet access.

How it goes for a customer: they run `/link` in Discord and get a private sign-in address good for 15 minutes; they sign in with EVE; the app stores their character, corporation and alliance against their Discord account. From then on `/freight` answers them if their alliance is one you serve (Setup → Served → Alliance IDs; your own alliance when left empty) or you marked their customer group Trusted. Their price tier and discount come from the customer group their character is linked to on the Setup page. What the bot says when it gives no quote (not linked, outside the alliances served, quotes closed, blocked) is set under Setup → Quote blocks → Bot replies.

## Industry
The left menu's **Industry** section covers:

- **Slots & Skills.** Each character's manufacturing, science and reaction slots, how many are in use right now, and their Capital Ship Construction tier.
  - Slots = 1 base + basic skill level + advanced skill level, so both skills at V gives **11**.
  - Reactions also need the *Reactions* skill.
  - Capital Ship Construction tiers: I components · III most capitals · IV jump freighters & supercarriers · V titans.
- **Jobs.** Active and ready jobs, personal and corp, with progress and time remaining.
- **Blueprints.** Searchable library of personal blueprints and corp hangar blueprints, grouped by hangar division name. Shows original/copy, ME, TE and runs.

### Scopes and roles
Enable these scopes on your EVE developer application, then use **Characters → Link with industry scopes** for each character:

| Scope | Used for | Corp role needed |
|---|---|---|
| `esi-skills.read_skills.v1` | slot counts, capital tier | none |
| `esi-skills.read_skillqueue.v1` | skill queue status on Home | none |
| `esi-industry.read_character_jobs.v1` | personal jobs, slots in use | none |
| `esi-industry.read_corporation_jobs.v1` | corp jobs | **Factory Manager** |
| `esi-characters.read_blueprints.v1` | personal blueprints | none |
| `esi-corporations.read_blueprints.v1` | corp hangar blueprints | **Director** |
| `esi-corporations.read_divisions.v1` | hangar division names | **Director** |
| `esi-assets.read_assets.v1`, `esi-assets.read_corporation_assets.v1` | (reserved for stockpiles) | Director for corp |

Polling (in minutes, ESI's cache timers apply on top): skills `INDUSTRY_SKILLS_POLL_MINUTES` (60), jobs `INDUSTRY_JOBS_POLL_MINUTES` (5), blueprints `INDUSTRY_BLUEPRINTS_POLL_MINUTES` (60).

### Logs tab
**Logs** in the left menu (Admin) shows a live view of the app's logs: level filter, text search, expandable tracebacks and an error/warning count.
It holds the last 5,000 lines in memory. Full history is written to `/config/logs/conserve-mass.log` (rotated, 5 × 5 MB) and can be downloaded from the page.

### The Orchard: Cherry Orchard for corp mates (optional)

A shop-like page where members of your corporation sign in with EVE, browse the blueprints, fill a cart and send you a request. It is served alone on its own port (3001 in the container): a tunnel pointed at that port can reach the sign-in, the catalog, a member's own orders and nothing else.

1. Create another EVE application at <https://developers.eveonline.com> with **no scopes**. Its Callback URL is your public address + `/auth/callback` (for example `https://orchard.example.test/auth/callback`).
2. Point a tunnel (Cloudflare or similar) for that hostname at port 3001 of the container.
3. In `.env` set `ORCHARD_CLIENT_ID`, `ORCHARD_CLIENT_SECRET` and `ORCHARD_BASE_URL`, then restart.

Who gets in: characters in the chosen corporation (by default the one whose character holds the blueprints, not the app's own corp), checked with EVE at sign-in and again every hour. Nothing of theirs is stored but their name. Requests arrive as a Discord message and in **Cherry Orchard → Requests**, where you mark them filled or declined; members see that under My orders. In Cherry's Settings drawer you choose who is an Officer (they also get a Stock page: your Cherry tiles with the numbers, missing and low, what needs attention, history, report and export, without containers or settings; they and you can mark a blueprint unavailable with ⊘, which is logged), whether members see stock, and the copy sizes that runs round up to.

### The hauling site: quotes for your customers (optional)

A page where a customer signs in with EVE, builds a courier or bulk job on the map and gets the quote the Discord bot would give, with the contract terms ready to copy. They also see their own past contracts and totals. It is served alone on its own port (3002 in the container): a tunnel pointed at that port can reach the sign-in, the quote page and the few files it needs, and nothing else.

1. Create another EVE application at <https://developers.eveonline.com> with **no scopes**. Its Callback URL is your public address + `/auth/callback` (for example `https://haul.example.test/auth/callback`).
2. Point a tunnel (Cloudflare or similar) for that hostname at port 3002 of the container.
3. In `.env` set `HAUL_CLIENT_ID`, `HAUL_CLIENT_SECRET` and `HAUL_BASE_URL`, then restart.

What a customer gets: the price tier is worked out from their corporation and alliance (the same rule as the bot), never picked by them, and **Setup → Served** decides who is quoted at all. A quote shows the price, ISK per m³ and the contract terms. The competitor's price, fuel, the floor, profit, the pricing rule and the flight steps are never sent to the site. The map shows the route without pilots; on **Discord → Customers → Accounts** you choose whether it shows the full path, the loaded legs only or one straight line. Blocks, discounts and randomized raises set on a customer apply here as they do on Discord, and each quote lands on Win / Loss.

Alt corporations: a customer clicks **Link alt corp** and signs in with a character of that corporation. The request appears beside the Discord ones (marked PROVEN) and nothing is linked until you approve it.

## 5. Backups & updates
- A nightly backup runs at 04:17 to `/config/backups/` and is kept for `BACKUP_KEEP_DAYS`. You can also trigger one from the System page. CA Appdata Backup will pick these up too.
- To update: `bash /mnt/user/appdata/conserve-mass-src/update.sh`. It pulls the newest image and restarts. Database migrations run automatically on start.
- To roll back: set `CMASS_IMAGE_TAG=<version>` (e.g. `0.4.3`) in your local `.env`, then run `docker compose up -d`.

### Release channels: stable and beta
| Channel | `CMASS_IMAGE_TAG` | Built from | Gets |
|---|---|---|---|
| Stable | `latest` (default) | `main` branch | Tested releases |
| Beta | `beta` | `beta` branch | New features first, for live testing |

Switch by setting `CMASS_IMAGE_TAG` in your local `.env` (next to `docker-compose.yml`) and running `update.sh`. The app knows which channel it was built for: on beta, the System tab shows a **beta channel** badge, and every new commit on `beta` counts as an update, not just a version bump.

How changes flow:
1. New work goes to a `release-*` branch and a pull request into `beta`. GitHub runs the tests on the pull request; nothing is published.
2. Merging that pull request builds the `:beta` image. Beta installs offer the update.
3. Once it's been tested live, a pull request from `beta` into `main` ("Create a merge commit") publishes it as a stable release (`:latest` and `:<version>`).

### One-click updates from the app
The **System** tab shows the running version, the newest one on GitHub, recent changes, and an **Update now** button. An "update" badge appears in the menu when a new version is out, and you get a Discord DM once per new version.

The app never controls Docker itself (that would give a web page root access to the server). Instead, **Update now** drops a request file in `/config`, and a small host script picks it up:

1. Install **User Scripts** from Community Apps.
2. Settings → User Scripts → **Add New Script**, name it `conserve-mass-updater`.
3. Replace its contents with: `bash /mnt/user/appdata/conserve-mass-src/update-watcher.sh`
4. Schedule: **Custom** → `* * * * *` → Apply.

Within a minute the System tab shows the host updater as **active**. `update.sh` keeps `update-watcher.sh` up to date automatically.

## 6. Development (optional, on a PC — not needed on Unraid)
```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest
CONFIG_DIR=./config pytest -q
# faster, one worker per CPU (what CI does): pip install pytest-xdist, then pytest -q -n auto
mkdir -p config && CONFIG_DIR=./config alembic upgrade head
CONFIG_DIR=./config BASE_URL=http://localhost:8000 uvicorn app.main:app --reload
```

## 7. Roadmap
Done: industry job tracker, slot availability, skill queue status, blueprint library, watched-job DMs.

| Next | ESI source | New tables |
|---|---|---|
| Stockpile tracking with minimum-level targets, low-stock DMs and shortfalls on Home | `/characters/{id}/assets`, `/corporations/{id}/assets` | `asset_snapshots`, `stockpile_targets` |
| Item names, groups, materials offline | CCP static data export (SDE), imported into SQLite | `sde_types`, `sde_groups`, `sde_blueprint_materials` |

SQLite still fits this workload: one writer, and asset snapshots in the tens of thousands of rows.
