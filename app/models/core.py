"""Shared tables: characters, tokens, corporations, name caches, notifications, sync state.

Industry modules (jobs, skills, stockpiles) will hang off `characters` and
`corporations` in later migrations.
"""
from datetime import datetime

from sqlalchemy import (
    BigInteger, Boolean, Float, ForeignKey, Index, Integer, LargeBinary, String, Text,
    UniqueConstraint, false, true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UTCDateTime, utcnow


class Account(Base):
    """One person: their characters and everything saved under them. The main character
    can change; the account stays the same."""
    __tablename__ = "accounts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)          # uuid
    main_character_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Character(Base):
    __tablename__ = "characters"

    character_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(64))
    corporation_id: Mapped[int | None] = mapped_column(BigInteger)
    alliance_id: Mapped[int | None] = mapped_column(BigInteger)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    account_id: Mapped[str | None] = mapped_column(String(36), index=True)   # whose character it is
    # What to sync and show for this character (Characters page toggles). All on by default.
    track_skills: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    track_slots: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    track_industry: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    track_assets: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # Warn (Home, Queues) when the skill queue is empty or paused. Off for characters whose
    # queue never runs on purpose (e.g. only holding unallocated SP).
    queue_alerts: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # member = only its own data; director = its token may also read corp data (Director+).
    link_role: Mapped[str] = mapped_column(String(12), default="member",
                                           server_default="member")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    token: Mapped["EsiToken | None"] = relationship(back_populates="character", uselist=False,
                                                    cascade="all, delete-orphan")


class EsiToken(Base):
    __tablename__ = "esi_tokens"

    character_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("characters.character_id", ondelete="CASCADE"), primary_key=True)
    refresh_token_enc: Mapped[bytes] = mapped_column(LargeBinary)
    access_token_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    access_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    scopes: Mapped[str] = mapped_column(Text, default="")
    is_valid: Mapped[bool] = mapped_column(Boolean, default=True)
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    character: Mapped[Character] = relationship(back_populates="token")

    @property
    def scope_set(self) -> set[str]:
        return set(self.scopes.split())


class Corporation(Base):
    __tablename__ = "corporations"

    corporation_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str | None] = mapped_column(String(64))
    ticker: Mapped[str | None] = mapped_column(String(8))
    is_tracked: Mapped[bool] = mapped_column(Boolean, default=False)   # sync corp data
    is_home: Mapped[bool] = mapped_column(Boolean, default=False,       # contracts corp
                                          server_default=false())
    # Read only this corp's copying jobs, for the Orchard's "being copied" bars; they never
    # reach the Jobs views, alerts or slot counts (own table). Independent of is_tracked.
    copy_jobs: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    sync_character_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("characters.character_id", ondelete="SET NULL"))


class EntityName(Base):
    """Cache of /universe/names results (characters, corps, alliances, systems, types)."""

    __tablename__ = "entity_names"

    entity_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(32))
    resolved_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Location(Base):
    __tablename__ = "locations"

    location_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str | None] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16), default="unknown")  # station|structure|unknown
    system_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    system_name: Mapped[str | None] = mapped_column(String(64))
    security: Mapped[float | None] = mapped_column(Float)
    type_id: Mapped[int | None] = mapped_column(BigInteger)   # station / structure type
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Structures no character can read (not on the access list): how many lookups in a
    # row failed (the wait doubles each time) and which characters were turned away.
    access_fails: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    denied: Mapped[str] = mapped_column(Text, default="", server_default="")

    @property
    def display(self) -> str:
        return self.name or f"Unknown location {self.location_id}"


class Notification(Base):
    """Outbox for Discord DMs. UNIQUE(ref, kind) guarantees no duplicate alerts."""

    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("ref", "kind", name="uq_notification_ref_kind"),
                      Index("ix_notifications_status", "status"))   # the outbox is polled every 20s

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ref: Mapped[str] = mapped_column(String(64))          # e.g. "contract:212345678"
    kind: Mapped[str] = mapped_column(String(32))         # new_contract, expiring, token_invalid...
    title: Mapped[str] = mapped_column(String(256))
    body: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str | None] = mapped_column(String(512))
    line: Mapped[str | None] = mapped_column(Text)        # one-line summary used in digests
    subject_id: Mapped[int | None] = mapped_column(BigInteger, index=True)  # issuer it's about
    # Pictures for the Discord card (EVE's public image server): a corner thumbnail, a large
    # image (a ship's render), and the character shown at the top (portrait + name).
    thumb: Mapped[str | None] = mapped_column(String(300))
    image: Mapped[str | None] = mapped_column(String(300))
    author_id: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|sent|failed|dropped
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class SyncState(Base):
    __tablename__ = "sync_state"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    etag: Mapped[str | None] = mapped_column(String(256))
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_success_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_error: Mapped[str | None] = mapped_column(Text)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
