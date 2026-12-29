"""Courier / jump-freight contract tracking."""
import json
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UTCDateTime, utcnow

# ESI contract statuses
OPEN_STATUSES = {"outstanding", "in_progress"}
CLOSED_STATUSES = {"finished_issuer", "finished_contractor", "finished", "cancelled",
                   "rejected", "failed", "deleted", "reversed"}

# Your internal workflow, independent of ESI
WORK_STATUSES = ["new", "queued", "accepted", "in_transit", "delivered", "rejected"]


class Customer(Base):
    __tablename__ = "customers"

    character_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str | None] = mapped_column(String(64))
    corporation_id: Mapped[int | None] = mapped_column(BigInteger)
    corporation_name: Mapped[str | None] = mapped_column(String(64))
    tag: Mapped[str | None] = mapped_column(String(32))   # vip, alliance, ...
    notes: Mapped[str | None] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    # Abuse controls. muted = tracked but no DMs; blocked = no DMs, hidden, no lookups.
    muted: Mapped[bool] = mapped_column(Boolean, default=False)
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    flag_reason: Mapped[str | None] = mapped_column(Text)
    flagged_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    @property
    def silenced(self) -> bool:
        return bool(self.muted or self.blocked)

    contracts: Mapped[list["Contract"]] = relationship(back_populates="customer")


class Contract(Base):
    __tablename__ = "contracts"
    __table_args__ = (
        Index("ix_contracts_status_issued", "status", "date_issued"),
        Index("ix_contracts_issuer", "issuer_id"),
        Index("ix_contracts_type_status", "type", "status"),
        Index("ix_contracts_completed", "date_completed"),
    )

    contract_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    corporation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("corporations.corporation_id"))
    issuer_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("customers.character_id"))
    issuer_corp_id: Mapped[int | None] = mapped_column(BigInteger)
    acceptor_id: Mapped[int | None] = mapped_column(BigInteger)
    assignee_id: Mapped[int | None] = mapped_column(BigInteger)
    type: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(24))
    title: Mapped[str | None] = mapped_column(String(256))
    start_location_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("locations.location_id"))
    end_location_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("locations.location_id"))
    volume_m3: Mapped[float | None] = mapped_column(Float)
    reward_isk: Mapped[float | None] = mapped_column(Float)
    collateral_isk: Mapped[float | None] = mapped_column(Float)
    # Item exchange only: what the acceptor pays (0 for "haul this for me" bulk contracts).
    price_isk: Mapped[float | None] = mapped_column(Float)
    # Bulk (item exchange) contracts belong to a job; their goods' Jita buy value is
    # fixed when first priced, so later price moves don't rewrite history.
    job_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("bulk_jobs.id", ondelete="SET NULL"), index=True)
    value_isk: Mapped[float | None] = mapped_column(Float)
    days_to_complete: Mapped[int | None] = mapped_column(Integer)
    date_issued: Mapped[datetime] = mapped_column(UTCDateTime)
    date_expired: Mapped[datetime | None] = mapped_column(UTCDateTime)
    date_accepted: Mapped[datetime | None] = mapped_column(UTCDateTime)
    date_completed: Mapped[datetime | None] = mapped_column(UTCDateTime)

    work_status: Mapped[str] = mapped_column(String(16), default="new")
    # Bulk intake, set by you: "haul" = taken in from the inbox (a paid or unusual item
    # exchange), "not_haul" = never a bulk contract. None = the automatic rules decide.
    haul_mark: Mapped[str | None] = mapped_column(String(12))
    # Bulk jobs: where THIS contract's goods go (read from its title, or set by you). None: the job's drop-off.
    drop_system_id: Mapped[int | None] = mapped_column(Integer)
    drop_manual: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    notes: Mapped[str | None] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    raw_json: Mapped[str | None] = mapped_column(Text)

    # Joined like the two locations: lists show the customer on every row, and one query per
    # row adds up (a 300-row page was 300 extra queries).
    customer: Mapped[Customer] = relationship(back_populates="contracts", lazy="joined")
    start_location = relationship("Location", foreign_keys=[start_location_id], lazy="joined")
    end_location = relationship("Location", foreign_keys=[end_location_id], lazy="joined")
    events: Mapped[list["ContractEvent"]] = relationship(
        back_populates="contract", cascade="all, delete-orphan",
        order_by="ContractEvent.observed_at.desc()")

    items: Mapped[list["ContractItem"]] = relationship(
        back_populates="contract", cascade="all, delete-orphan", order_by="ContractItem.record_id")
    job: Mapped["BulkJob | None"] = relationship(back_populates="contracts")

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @property
    def for_corporation(self) -> bool:
        """Issued on behalf of the issuer's corporation (from the raw ESI row)."""
        try:
            return bool(json.loads(self.raw_json or "{}").get("for_corporation"))
        except ValueError:
            return False

    @property
    def from_name(self) -> str:
        """Who the contract is from, as the game shows it: the corporation when it was
        issued on the corp's behalf, else the character."""
        cust = self.customer
        if self.for_corporation and self.issuer_corp_id:
            if cust is not None and cust.corporation_id == self.issuer_corp_id and cust.corporation_name:
                return cust.corporation_name
            from sqlalchemy.orm import object_session

            from app.models.core import EntityName
            db = object_session(self)
            row = db.get(EntityName, self.issuer_corp_id) if db is not None else None
            return row.name if row else f"Corporation {self.issuer_corp_id}"
        return (cust.name if cust is not None and cust.name else None) or str(self.issuer_id)

    @property
    def via_name(self) -> str | None:
        """The character behind a corp-issued contract (not shown in game)."""
        if not (self.for_corporation and self.issuer_corp_id):
            return None
        cust = self.customer
        return cust.name if cust is not None and cust.name else None

    @property
    def is_bulk(self) -> bool:
        return self.type == "item_exchange"

    @property
    def deadline(self) -> datetime | None:
        """When an accepted courier must be delivered."""
        if self.date_accepted and self.days_to_complete:
            from datetime import timedelta
            return self.date_accepted + timedelta(days=self.days_to_complete)
        return None


class ContractEvent(Base):
    __tablename__ = "contract_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contract_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("contracts.contract_id", ondelete="CASCADE"), index=True)
    field: Mapped[str] = mapped_column(String(32))
    old_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(8))  # esi | user
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    contract: Mapped[Contract] = relationship(back_populates="events")


class ContractItem(Base):
    """What's in a contract (ESI /contracts/{id}/items), kept so nothing is lost even after
    the contract itself is gone."""
    __tablename__ = "contract_items"

    record_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    contract_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("contracts.contract_id", ondelete="CASCADE"), index=True)
    type_id: Mapped[int] = mapped_column(Integer)
    quantity: Mapped[int] = mapped_column(BigInteger)
    is_included: Mapped[bool] = mapped_column(Boolean, default=True)   # False = asked for
    is_bpc: Mapped[bool] = mapped_column(Boolean, default=False)
    # Assembled (ESI is_singleton): an assembled ship can't ride loose in a hold. None = not
    # recorded (items read before this was kept).
    is_singleton: Mapped[bool | None] = mapped_column(Boolean)
    unit_m3: Mapped[float | None] = mapped_column(Float)      # packaged volume, if known
    unit_value: Mapped[float | None] = mapped_column(Float)   # Jita buy when priced

    contract: Mapped[Contract] = relationship(back_populates="items")


# Bulk job lifecycle (ours; ESI's item-exchange status flips to "finished" the moment the
# corp accepts, which here means "in our hands", not delivered).
JOB_STATUSES = ["new", "accepted", "hauling", "delivered", "closed"]


class BulkJob(Base):
    """A batch of bulk-haul (item exchange) contracts from one requester, arriving together.
    Paid upfront (ISK on the contracts) or priced after (0 ISK, reward agreed later)."""
    __tablename__ = "bulk_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    issuer_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("customers.character_id"),
                                           index=True)
    corporation_id: Mapped[int] = mapped_column(BigInteger)
    pickups_auto: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")   # ticked by itself once
    # A reprocessing job: the loot is reprocessed at the drop-off and the minerals go back
    # (reprocess_move: after a freighter move in-system to the output station, the Sotiyo).
    reprocess: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    reprocess_move: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    # The reprocessing tax paid for it: wallet journal line ids, comma separated ("x" = none,
    # set by hand: nothing is claimed by itself any more).
    reprocess_taxes: Mapped[str] = mapped_column(Text, default="", server_default="")
    title: Mapped[str | None] = mapped_column(String(128))
    first_issued_at: Mapped[datetime] = mapped_column(UTCDateTime)
    last_issued_at: Mapped[datetime] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(16), default="new")
    # Destination hub: nearest by default; dest_override marks a manual choice.
    dest_system_id: Mapped[int | None] = mapped_column(BigInteger)
    dest_override: Mapped[bool] = mapped_column(Boolean, default=False)
    # "Price after" jobs: what was quoted / actually paid, entered later (Batch B watches
    # the return contract).
    agreed_reward_isk: Mapped[float | None] = mapped_column(Float)
    # A one-time discount on this job's quote (a fraction), after its customer's own.
    discount: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    # A route you set by hand, in place of what the contracts say (JSON {"hub": system id,
    # "stops": [{"s": system id, "m3", "done"}]}). See hauls.job_route.
    route: Mapped[str | None] = mapped_column(Text)
    return_collateral_isk: Mapped[float | None] = mapped_column(Float)
    priced_at: Mapped[datetime | None] = mapped_column(UTCDateTime)  # value snapshot time
    delivered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    paid_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Short code (CM-7Q3K) the hauler puts in return contracts' description to link them.
    code: Mapped[str | None] = mapped_column(String(12), unique=True, index=True)
    # "quote" = 0 ISK, you set the price later · "upfront" = paid on the contracts or agreed
    price_type: Mapped[str | None] = mapped_column(String(8))

    customer: Mapped[Customer] = relationship()
    pickups_done: Mapped[list["BulkPickup"]] = relationship(cascade="all, delete-orphan")
    returns: Mapped[list["BulkReturn"]] = relationship(cascade="all, delete-orphan",
                                                       order_by="BulkReturn.date_issued")
    costs: Mapped[list["BulkCost"]] = relationship(cascade="all, delete-orphan",
                                                   order_by="BulkCost.at")
    contracts: Mapped[list[Contract]] = relationship(back_populates="job",
                                                     order_by="Contract.date_issued")

    @property
    def by_corp(self) -> bool:
        """Contracted on behalf of a corporation (ESI's for_corporation), not personally."""
        return any(c.for_corporation for c in self.contracts)

    @property
    def requester(self) -> str:
        """Who contracted the job: the corporation when the contracts were issued on its
        behalf (e.g. Small Industries Services), else the character who issued them."""
        corp = next((x for x in self.contracts if x.for_corporation and x.issuer_corp_id), None)
        if corp is not None:
            return corp.from_name
        c = self.customer
        if c is None:
            return str(self.issuer_id)
        return c.name or c.corporation_name or str(self.issuer_id)

    @property
    def issuer_name(self) -> str:
        c = self.customer
        return (c.name if c and c.name else str(self.issuer_id))

    @property
    def live(self) -> list[Contract]:
        """Contracts still part of the job: not deleted, cancelled, rejected or expired
        unaccepted. Totals and value count these only."""
        return [c for c in self.contracts if not is_withdrawn(c)]

    @property
    def withdrawn(self) -> list[Contract]:
        return [c for c in self.contracts if is_withdrawn(c)]

    @property
    def waiting(self) -> list[Contract]:
        """Not accepted yet and still acceptable."""
        return [c for c in self.live if c.status == "outstanding"]

    @property
    def upfront_isk(self) -> float:
        return sum(c.reward_isk or 0 for c in self.live)

    @property
    def price_mode(self) -> str:
        """'upfront': the contracts pay ISK. 'after': 0 ISK, you set the reward later."""
        return "upfront" if self.upfront_isk > 0 else "after"

    @property
    def m3(self) -> float:
        return sum(c.volume_m3 or 0 for c in self.live)

    @property
    def value_isk(self) -> float:
        return sum(c.value_isk or 0 for c in self.live)

    @property
    def exposure_isk(self) -> float:
        """Collateral you've committed to if a return contract is set, else the goods'
        value while they're in your hands (accepted, not yet delivered)."""
        if self.status in ("delivered", "closed"):
            return 0.0
        held = sum(c.value_isk or 0 for c in self.live if c.status in FINISHED_EX)
        if self.return_collateral_isk and held:
            return self.return_collateral_isk
        return held

    @property
    def paid_isk(self) -> float | None:
        """What the customer actually paid on the return contracts they accepted (a return is
        an item exchange with the fee as its price), or None while none is accepted with a
        price. This is the figure after any discount given when the goods were sent back."""
        # Asked of the database, not of self.returns: reading the list here would keep an old
        # copy of it in a long-lived session, and a return added afterwards would go unseen.
        from sqlalchemy import select
        from sqlalchemy.orm import object_session
        sess = object_session(self)
        if sess is None or self.id is None:
            found = [(r.status, r.price_isk) for r in self.returns]
        else:
            found = sess.execute(select(BulkReturn.status, BulkReturn.price_isk).where(BulkReturn.job_id == self.id)).all()
        paid = [p for st, p in found if st in FINISHED_EX and (p or 0) > 0]
        if sess is not None and self.id is not None:
            # One contract can pay for several jobs (BulkReturnShare): the part that belongs to
            # another job comes off here, and this job's part of another job's return is added.
            mine = set(sess.scalars(select(BulkReturn.contract_id).where(BulkReturn.job_id == self.id)))
            for cid, jid, st, part in sess.execute(select(BulkReturnShare.contract_id, BulkReturnShare.job_id,
                                                          BulkReturnShare.status, BulkReturnShare.price_isk)
                                                   .where((BulkReturnShare.job_id == self.id)
                                                          | BulkReturnShare.contract_id.in_(mine or {0}))):
                if st in FINISHED_EX and (part or 0) > 0:
                    paid.append(part if jid == self.id else -part)
        return float(sum(paid)) if paid else None

    @property
    def earned_isk(self) -> float:
        """What the job brought in: paid up front, else what was really paid on its accepted
        returns, else (nothing accepted yet) the reward agreed."""
        if self.price_mode == "upfront":
            return self.upfront_isk
        paid = self.paid_isk
        return paid if paid is not None else (self.agreed_reward_isk or 0)


# An item exchange the corp accepted shows as finished: the goods are ours to haul.
FINISHED_EX = ("finished", "finished_contractor", "finished_issuer")
WITHDRAWN_EX = ("deleted", "cancelled", "rejected", "reversed", "failed")


def is_withdrawn(c: Contract) -> bool:
    """Gone without us taking the goods: withdrawn by the issuer, or expired unaccepted
    (ESI keeps showing those as 'outstanding' past their expiry date)."""
    if c.status in WITHDRAWN_EX:
        return True
    return bool(c.status == "outstanding" and c.date_expired and c.date_expired <= utcnow())


class BulkPickup(Base):
    """A pickup location of a bulk job you've cleared (loaded everything there). The
    hourly corp-asset check confirms it; the row only records your tick."""
    __tablename__ = "bulk_pickups"

    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("bulk_jobs.id", ondelete="CASCADE"),
                                        primary_key=True)
    location_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    cleared_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class BulkReturn(Base):
    """A contract the corp issued back to a bulk job's requester, linked to the job by the
    job code in its description (how="code") or by you (how="manual"). One contract
    belongs to one job. Its items count as returned."""
    __tablename__ = "bulk_returns"

    contract_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("bulk_jobs.id", ondelete="CASCADE"),
                                        index=True)
    how: Mapped[str] = mapped_column(String(8), default="manual")
    type: Mapped[str | None] = mapped_column(String(16))
    status: Mapped[str | None] = mapped_column(String(24))
    title: Mapped[str | None] = mapped_column(String(256))
    assignee_id: Mapped[int | None] = mapped_column(BigInteger)
    price_isk: Mapped[float | None] = mapped_column(Float)
    date_issued: Mapped[datetime | None] = mapped_column(UTCDateTime)
    date_completed: Mapped[datetime | None] = mapped_column(UTCDateTime)
    items_loaded: Mapped[bool] = mapped_column(Boolean, default=False)
    linked_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Where it was contracted: at the job's destination = the goods were hauled; at a
    # pickup = handed back without hauling.
    location_id: Mapped[int | None] = mapped_column(BigInteger)
    system_id: Mapped[int | None] = mapped_column(BigInteger)

    items: Mapped[list["BulkReturnItem"]] = relationship(cascade="all, delete-orphan")


class BulkReturnShare(Base):
    """One job's part of a contract that pays for more than one job: a return that carries
    several job codes, or one you marked by hand as covering this job too. The contract's
    price is split between its jobs by their agreed rewards (evenly when one has none), so
    no job counts money another one already counted."""
    __tablename__ = "bulk_return_shares"
    __table_args__ = (UniqueConstraint("contract_id", "job_id", name="uq_bulk_return_shares"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contract_id: Mapped[int] = mapped_column(BigInteger, index=True)
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("bulk_jobs.id", ondelete="CASCADE"), index=True)
    how: Mapped[str] = mapped_column(String(8), default="manual")     # code | manual
    status: Mapped[str | None] = mapped_column(String(24))
    price_isk: Mapped[float | None] = mapped_column(Float)            # this job's part


class BulkReturnItem(Base):
    __tablename__ = "bulk_return_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    contract_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("bulk_returns.contract_id", ondelete="CASCADE"), index=True)
    type_id: Mapped[int] = mapped_column(Integer)
    quantity: Mapped[int] = mapped_column(BigInteger)


class BulkCost(Base):
    """What hauling part of a bulk job cost: one row per trip you marked done in the haul
    planner (fuel at Jita buy, your time, risk on the cargo moved), or a leg home."""
    __tablename__ = "bulk_costs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # A trip is booked on a bulk job or on a courier contract (one or the other).
    job_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("bulk_jobs.id", ondelete="CASCADE"),
                                               index=True)
    contract_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    kind: Mapped[str] = mapped_column(String(8), default="trip")      # trip | home
    m3: Mapped[float] = mapped_column(Float, default=0.0)
    value: Mapped[float] = mapped_column(Float, default=0.0)
    jumps: Mapped[int] = mapped_column(Integer, default=0)
    fuel_isk: Mapped[float] = mapped_column(Float, default=0.0)
    time_isk: Mapped[float] = mapped_column(Float, default=0.0)
    risk_isk: Mapped[float] = mapped_column(Float, default=0.0)
    note: Mapped[str | None] = mapped_column(String(256))

    @property
    def total(self) -> float:
        return self.fuel_isk + self.time_isk + self.risk_isk
