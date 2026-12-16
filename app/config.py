import os
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_NAME = "Conserve Mass Ops"
# Set by hand only for a release (0.7.0, 0.8.0 ...). Beta builds number themselves from
# it: each merge into beta is the next patch (0.7.1, 0.7.2 ...), worked out by CI and
# baked into the image as APP_BUILD_VERSION.
APP_VERSION = "0.11.0"
APP_VERSION = os.environ.get("APP_BUILD_VERSION", "").strip() or APP_VERSION


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    config_dir: Path = Path("/config")
    base_url: str = "http://localhost:8000"

    esi_client_id: str = ""
    esi_client_secret: str = ""
    esi_contact: str = ""

    admin_character_ids: str = ""
    corporation_id: int | None = None

    session_secret: str = ""
    # Other names this app is opened under besides BASE_URL's (comma-separated host names).
    # Only matters while the public link page is on: any other name gets the link page only.
    trusted_hosts: str = ""
    token_encryption_key: str = ""

    discord_bot_token: str = ""
    discord_owner_user_id: int | None = None

    # How often to *check*; ESI is only called once its cache (Expires header) lapses.
    contract_poll_seconds: int = 60
    expiry_warning_hours: int = 24
    backup_keep_days: int = 14
    img_cache_mb: int = 64          # most disk the icon cache may use
    log_level: str = "INFO"

    # GitHub repo checked for new versions (owner/name).
    update_repo: str = "cmasiah/conserve-mass"

    # --- abuse / spam protection ---
    # Auto-mute an issuer who posts more than this many new contracts within an hour.
    spam_contracts_per_hour: int = 10
    # More than this many pending alerts of one kind are merged into a single digest DM.
    digest_threshold: int = 3
    # Hard cap on Discord messages per hour; anything beyond waits and gets digested.
    discord_max_messages_per_hour: int = 30
    # The customer server (optional). With the server's ID set, a customer who logs in with
    # /login gets their character's name as their nickname there, the Pilot role, and the
    # Cherry role when their corporation has hub prices. The bot's role needs Manage Nicknames
    # and Manage Roles and must sit above both roles. All empty = the bot changes nothing.
    discord_guild_id: int | None = None
    discord_pilot_role_id: int | None = None
    discord_cherry_role_id: int | None = None
    # The channel the bot keeps the service-status message in (and posts Fountain incursions to).
    # The bot's role needs View Channel, Send Messages and Embed Links there.
    discord_status_channel_id: int | None = None
    # Two locked channels the bot RENAMES as sidebar signs: the order state, and Fountain
    # incursions. The bot's role needs Manage Channels on those two channels.
    discord_status_sign_id: int | None = None
    discord_incursion_sign_id: int | None = None
    # Support tickets: the channel holding the "Open a ticket" button (tickets are private
    # threads in it), and the role pinged when one opens. The bot's role needs View Channel,
    # Send Messages, Create Private Threads, Send Messages in Threads and Manage Threads there.
    discord_support_channel_id: int | None = None
    discord_dispatch_role_id: int | None = None
    discord_freight_public: bool = False     # let anyone, not just the owner, use /freight and /freight_bulk
    # Customer alerts: the freight channel, where the bot keeps the alert on/off buttons, and the role that mirrors
    # "delivery alerts on" (given at /login unless switched off). The bot's role needs View
    # Channel and Send Messages there, and Manage Roles above the alerts role.
    discord_freight_channel_id: int | None = None
    discord_alerts_role_id: int | None = None
    discord_customer_dms_per_hour: int = 60  # customers' own budget, apart from the owner's alerts
    # The channel the bot keeps the pricing post in, built from the Hauling Setup values.
    discord_pricing_channel_id: int | None = None
    # More channels the Discord page posts to or links with {variables}: welcome-and-rules,
    # announcements, and the quote terminal (where customers run the commands).
    discord_welcome_channel_id: int | None = None
    discord_announcements_channel_id: int | None = None
    discord_quote_channel_id: int | None = None
    # Hauling v2 linking: customers prove their EVE character to the bot on a public page.
    # A second EVE application with NO scopes, and the public address that page is reached at
    # (a tunnel that exposes /link only). All three empty = linking is off.
    link_client_id: str = ""
    link_client_secret: str = ""
    link_base_url: str = ""
    # Cherry Orchard for corp mates: a public page on its own port (only that page is served
    # there), signed in to with a third EVE application with NO scopes. ORCHARD_BASE_URL is
    # the public address (its callback is <address>/auth/callback). All empty = off.
    orchard_client_id: str = ""
    orchard_client_secret: str = ""
    orchard_base_url: str = ""
    orchard_port: int = 3001
    # The customer hauling site: sign in, quote a courier or bulk job on the map, see your own
    # contracts. A public page on its own port (only that site is served there), signed in to
    # with a fourth EVE application with NO scopes. HAUL_BASE_URL is the public address (its
    # callback is <address>/auth/callback). All empty = off.
    haul_client_id: str = ""
    haul_client_secret: str = ""
    haul_base_url: str = ""
    haul_port: int = 3002
    # Janice (janice.e-351.com): lets /freight_bulk take a pasted appraisal link. Needs a key from its developer; empty = off.
    janice_api_key: str = ""
    # New location lookups per sync (each unknown structure is one ESI call).
    max_location_lookups_per_sync: int = 25

    # --- industry polling (ESI's own cache timers are always respected on top) ---
    industry_skills_poll_minutes: int = 60
    industry_jobs_poll_minutes: int = 5
    industry_blueprints_poll_minutes: int = 60
    assets_poll_minutes: int = 60

    @field_validator("corporation_id", "discord_owner_user_id", "discord_guild_id", "discord_pilot_role_id",
                     "discord_cherry_role_id", "discord_status_channel_id", "discord_status_sign_id",
                     "discord_incursion_sign_id", "discord_support_channel_id", "discord_dispatch_role_id", mode="before")
    @classmethod
    def _blank_to_none(cls, v):
        if v is None or (isinstance(v, str) and not v.strip().strip('"\'')):
            return None
        return v.strip().strip('"\'') if isinstance(v, str) else v

    @field_validator("*", mode="before")
    @classmethod
    def _strip_whitespace(cls, v):
        # .env files edited on Windows carry \r; quotes sometimes get pasted too.
        if isinstance(v, str):
            return v.strip().strip('"').strip("'").strip()
        return v

    @field_validator("base_url")
    @classmethod
    def _strip_slash(cls, v: str) -> str:
        return v.rstrip("/")

    @property
    def trusted_host_set(self) -> set[str]:
        return {h.strip().lower().rstrip(".") for h in self.trusted_hosts.split(",") if h.strip()}

    @property
    def admin_ids(self) -> set[int]:
        return {int(x) for x in self.admin_character_ids.replace(" ", "").split(",") if x}

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.config_dir / 'conserve-mass.db'}"

    @property
    def backup_dir(self) -> Path:
        return self.config_dir / "backups"

    @property
    def sso_callback_url(self) -> str:
        return f"{self.base_url}/auth/callback"

    @property
    def secret_weak(self) -> bool:
        """SESSION_SECRET is set but short. People outside the app hold things signed with it
        (an Orchard cookie, a login link), so a short one can be guessed offline and used to
        forge a login. Unset is fine: a long random key is made up for each run."""
        return 0 < len(self.session_secret) < 32

    @property
    def orchard_ready(self) -> bool:
        return bool(self.orchard_client_id and self.orchard_client_secret and self.orchard_base_url
                    and not self.secret_weak)

    @property
    def orchard_root(self) -> str:
        from urllib.parse import urlparse
        u = urlparse(self.orchard_base_url.strip())
        return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else self.orchard_base_url.strip().rstrip("/")

    @property
    def haul_ready(self) -> bool:
        return bool(self.haul_client_id and self.haul_client_secret and self.haul_base_url
                    and not self.secret_weak)

    @property
    def haul_root(self) -> str:
        from urllib.parse import urlparse
        u = urlparse(self.haul_base_url.strip())
        return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else self.haul_base_url.strip().rstrip("/")

    @property
    def link_ready(self) -> bool:
        return bool(self.link_client_id and self.link_client_secret and self.link_base_url
                    and not self.secret_weak)

    @property
    def link_root(self) -> str:
        """LINK_BASE_URL as the bare address (scheme and host only). The link page always
        lives at /link under it, so a path pasted on the end (the page's own address, or the
        callback's) is dropped; kept, it would hand out an address that doesn't exist."""
        from urllib.parse import urlparse
        raw = self.link_base_url.strip().strip('"\'')
        u = urlparse(raw)
        return f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else raw.rstrip("/")

    @property
    def link_callback_url(self) -> str:
        return f"{self.link_root}/link/callback"

    @property
    def user_agent(self) -> str:
        # CCP asks for app/version plus a contact; email strongly preferred.
        parts = [p for p in (self.esi_contact, f"+https://github.com/{self.update_repo}") if p]
        return f"ConserveMassOps/{APP_VERSION} ({'; '.join(parts)})"

    def missing_required(self) -> list[str]:
        required = {
            "ESI_CLIENT_ID": self.esi_client_id,
            "ESI_CLIENT_SECRET": self.esi_client_secret,
            "SESSION_SECRET": self.session_secret,
            "TOKEN_ENCRYPTION_KEY": self.token_encryption_key,
        }
        return [k for k, v in required.items() if not v]


@lru_cache
def get_settings() -> Settings:
    return Settings()
