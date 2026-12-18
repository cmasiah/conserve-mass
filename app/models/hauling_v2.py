"""Hauling v2 tables. They sit beside the existing hauling tables (contracts, bulk jobs,
booked costs), which v2 shares; nothing existing is changed except one new nullable column
on contract_items."""
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UTCDateTime, utcnow

TIERS = ("initiative", "cherry", "outside")
MEMBER_KINDS = ("character", "corporation")


class HaulCustomerGroup(Base):
    """One customer: a main, its alts and an alt corp linked together. Trust, price tier,
    discount and the quote block are set here and every member inherits them."""

    __tablename__ = "hv2_customer_groups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(96))          # only when the owner typed one
    tier: Mapped[str | None] = mapped_column(String(16))          # None = worked out from the sender
    trusted: Mapped[bool] = mapped_column(Boolean, default=False)
    discount: Mapped[float] = mapped_column(Float, default=0.0)   # a fraction: 0.05 = 5%
    upfront_tolerant: Mapped[bool] = mapped_column(Boolean, default=False)
    quotes_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    block_message: Mapped[str | None] = mapped_column(Text)       # None = the default message
    markup_min: Mapped[float] = mapped_column(Float, default=0.0)  # quotes raised by a hidden amount between
    markup_max: Mapped[float] = mapped_column(Float, default=0.0)  # these two fractions (0 and 0 = off)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    members: Mapped[list["HaulGroupMember"]] = relationship(
        back_populates="group", cascade="all, delete-orphan", order_by="HaulGroupMember.id")

    @property
    def display_name(self) -> str:
        """Its alt corp's name when it has one, otherwise the main's (the first character)."""
        if self.name:
            return self.name
        head = next((m for m in self.members if m.is_head), None)
        corp = next((m for m in self.members if m.kind == "corporation"), None)
        first = head or corp or (self.members[0] if self.members else None)
        return (first.name if first is not None and first.name else None) or f"Customer {self.id}"


class HaulGroupMember(Base):
    """A character or a corporation in a customer group. Each can be in one group only."""

    __tablename__ = "hv2_group_members"
    __table_args__ = (UniqueConstraint("kind", "entity_id", name="uq_hv2_member"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("hv2_customer_groups.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(12))                 # character | corporation
    entity_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str | None] = mapped_column(String(96))
    is_head: Mapped[bool] = mapped_column(Boolean, default=False)  # the name the group shows under

    group: Mapped[HaulCustomerGroup] = relationship(back_populates="members")


class HaulCompetitorQuote(Base):
    """A price another hauler quoted: who, when, the route, the volume and the price."""

    __tablename__ = "hv2_competitor_quotes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    competitor: Mapped[str] = mapped_column(String(64), default="Competitor 1")
    quoted_on: Mapped[datetime | None] = mapped_column(UTCDateTime)
    from_system: Mapped[str] = mapped_column(String(32))
    to_system: Mapped[str] = mapped_column(String(32))
    m3: Mapped[float | None] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class HaulPriceSnapshot(Base):
    """The three prices as they stood when a price was set (pricing.Quote.snapshot()).
    Never recalculated, so later competitor data or fuel prices don't rewrite the past."""

    __tablename__ = "hv2_price_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))                 # courier | bulk
    source: Mapped[str] = mapped_column(String(12), default="job")  # job | quote (never became a job)
    contract_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    job_id: Mapped[int | None] = mapped_column(Integer, index=True)
    group_id: Mapped[int | None] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(160), default="")   # "LJ-TZW → C-N4OD · 250,000 m³"
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    price: Mapped[float] = mapped_column(Float, default=0.0)
    competitor: Mapped[float] = mapped_column(Float, default=0.0)
    competitor_source: Mapped[str] = mapped_column(String(12), default="estimate")
    rate_card: Mapped[float] = mapped_column(Float, default=0.0)
    fuel: Mapped[float] = mapped_column(Float, default=0.0)
    rule: Mapped[str] = mapped_column(String(16), default="")
    data: Mapped[str] = mapped_column(Text, default="{}")         # the whole snapshot, as JSON
    # A Discord quote: who asked and what, as fields, so it can be matched to the contract that
    # followed (Win / Loss page). Empty on jobs and on quotes from before 0054.
    discord_user_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    character_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    pickup: Mapped[str | None] = mapped_column(String(64))
    dest: Mapped[str | None] = mapped_column(String(64))
    m3: Mapped[float | None] = mapped_column(Float)
    collateral: Mapped[float | None] = mapped_column(Float)


class HaulCreditEntry(Base):
    """The private credit ledger: what pairing a customer's own couriers saved. Recorded
    only; nothing is shown to customers or taken off a price until the owner releases it."""

    __tablename__ = "hv2_credit_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(Integer, index=True)
    job_ref: Mapped[str | None] = mapped_column(String(64))       # what it came from or was spent on
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    kind: Mapped[str] = mapped_column(String(12))                 # recorded | granted | spent | refunded
    amount: Mapped[float] = mapped_column(Float, default=0.0)     # credit moved (0 for 'recorded')
    paid: Mapped[float | None] = mapped_column(Float)             # what the customer paid for the run
    fuel_flown: Mapped[float | None] = mapped_column(Float)
    fuel_saved: Mapped[float | None] = mapped_column(Float)       # against flying each alone
    paired_quote: Mapped[float | None] = mapped_column(Float)     # what the pair would have quoted together
    note: Mapped[str | None] = mapped_column(Text)


class HaulDiscordUser(Base):
    """A Discord account the bot has met: who it proved to be (EVE sign-in), which customer
    it belongs to, and whether it gets a custom message instead of a quote."""

    __tablename__ = "hv2_discord_users"

    discord_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    discord_name: Mapped[str | None] = mapped_column(String(64))
    character_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    character_name: Mapped[str | None] = mapped_column(String(64))
    corporation_id: Mapped[int | None] = mapped_column(BigInteger)
    alliance_id: Mapped[int | None] = mapped_column(BigInteger)
    linked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    quotes_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    block_message: Mapped[str | None] = mapped_column(Text)
    markup_min: Mapped[float] = mapped_column(Float, default=0.0)  # as on a group: a hidden raise on this account's quotes
    markup_max: Mapped[float] = mapped_column(Float, default=0.0)
    delivery_alerts: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")  # DM when their haul is delivered
    pickup_alerts: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")  # DM when it's picked up: off until they ask
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class HaulWebCustomer(Base):
    """A customer who signed in on the public hauling site (EVE SSO, no scopes: nothing of
    theirs is stored but who they are). Their price tier is worked out from the corporation
    and alliance, never picked by them."""

    __tablename__ = "hv2_web_customers"

    character_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    character_name: Mapped[str] = mapped_column(String(64), default="")
    corporation_id: Mapped[int | None] = mapped_column(BigInteger)
    alliance_id: Mapped[int | None] = mapped_column(BigInteger)
    first_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)   # corporation last confirmed with EVE


class HaulCustomerDM(Base):
    """A private Discord message queued for a customer (not the owner): their haul was delivered.
    Sent on its own hourly budget; one per ref, so a re-sync never sends it twice."""

    __tablename__ = "hv2_customer_dms"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ref: Mapped[str] = mapped_column(String(64), unique=True)          # e.g. courier:<contract id>:<discord id>
    discord_user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    title: Mapped[str] = mapped_column(String(256))
    body: Mapped[str] = mapped_column(Text, default="")
    fields: Mapped[str | None] = mapped_column(Text)                    # JSON [[name, value, inline], ...]: the card's fields
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)  # pending|sent|skipped|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class DiscordPost(Base):
    """A message the bot keeps in a Discord channel, written on the Discord page.

    `body` is the draft being edited; `live_body` is what was last published, and it is what
    the bot re-renders when a {variable} it uses changes (so an unpublished draft never leaks
    out). Built-ins (`kind` pricing, alerts, tickets, status) come with buttons or live parts
    the app adds; `custom` ones are plain text the owner adds. With no `channel_id` a built-in
    goes to the channel its .env setting names."""

    __tablename__ = "discord_posts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), default="custom", index=True)
    slug: Mapped[str | None] = mapped_column(String(32), index=True)    # a starter's fixed key (quote_terminal, ...)
    name: Mapped[str] = mapped_column(String(80))
    channel_id: Mapped[int | None] = mapped_column(BigInteger)
    body: Mapped[str] = mapped_column(Text, default="")
    live_body: Mapped[str | None] = mapped_column(Text)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    posted_channel_id: Mapped[int | None] = mapped_column(BigInteger)   # where message_id lives
    posted_hash: Mapped[str | None] = mapped_column(String(16))
    posted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    error: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)



class DiscordTemplate(Base):
    """A saved wording for one channel message, to load back into its draft later."""

    __tablename__ = "discord_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("discord_posts.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    body: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class HaulPairLink(Base):
    """Two jobs running opposite ways, quoted as one and sent to the customer as one link
    (/order/p<id>): each way's price as quoted, and the discount taken off the return load."""

    __tablename__ = "hv2_pair_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    out_job_id: Mapped[int] = mapped_column(Integer, index=True)       # the bigger way
    back_job_id: Mapped[int] = mapped_column(Integer, index=True)      # the return load
    out_price: Mapped[float] = mapped_column(Float, default=0.0)
    back_price: Mapped[float] = mapped_column(Float, default=0.0)      # before the discount
    discount: Mapped[float] = mapped_column(Float, default=0.0)        # a fraction of the return price
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    @property
    def back_after(self) -> float:
        return round(self.back_price * (1 - (self.discount or 0.0)))

    @property
    def total(self) -> float:
        return self.out_price + self.back_after
