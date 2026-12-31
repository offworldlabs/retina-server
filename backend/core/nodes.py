"""Node data model, minimal.

This is ADR section 6 with the archive, rotation, reactivation, ownership and
mirror columns left out. They are in `docs/superpowers/plans/2026-08-06-node-api-v1.md`
with their reasons; adding one back later is a migration, which is what Alembic
is here for.
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    DDL,
    JSON,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from core.timestamps import UTCDateTime
from core.users import Base

NODE_STATUSES = ("active", "retired", "blocked")


def _column_pair(name: str, first: str, second: str, doc: str) -> property:
    """A wire pair over the two columns that store it, set and read as one.

    Both columns or neither, which the table's CHECK holds too: a pair is a list
    of two values or None, and anything else, half a pair included, raises
    ValueError here rather than leaving one column written and the other not.
    """

    def get(row: Any) -> list[Any] | None:
        values = [getattr(row, first), getattr(row, second)]
        return None if values == [None, None] else values

    def put(row: Any, value: Sequence[Any] | None) -> None:
        if value is None:
            value = (None, None)
        elif not isinstance(value, (list, tuple)) or len(value) != 2 or None in value:
            raise ValueError(f"{name} takes two values, [{first}, {second}], or None, not {value!r}")
        setattr(row, first, value[0])
        setattr(row, second, value[1])

    return property(get, put, doc=doc)


class Node(Base):
    """One radar node. `node_id` comes off the board and is what Mender knows it
    as; `node_ref` is the handle used anywhere public, so it can be rotated
    without the board being reflashed.

    `proved_key_fingerprint` is the key the node proved at its last registration
    with a signature, as services/registration_proof.py gives it. Null until it
    first does, and a registration without a signature leaves it alone.
    """

    __tablename__ = "nodes"

    node_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    node_ref: Mapped[str] = mapped_column(String(15), unique=True, index=True)
    board_model: Mapped[str] = mapped_column(String(64), default="", server_default="")
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")
    active_config_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    licence_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    licence_accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    remote_management_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    remote_management_accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    publication: Mapped[str] = mapped_column(String(8), default="public", server_default="public")
    publication_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    publication_chosen_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    proved_key_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)


class NodeConfig(Base):
    """One row per configuration version, append-only.

    A detection frame arrives stamped with the version it was computed under, so
    superseded rows have to stay readable; updating in place would leave archived
    detections referring to geometry that no longer exists.
    """

    __tablename__ = "node_configs"
    __table_args__ = (
        UniqueConstraint("node_id", "version", name="uq_node_configs_node_version"),
        # Each wire pair is both its columns or neither. Half of one is nothing a
        # node can send or the contract can publish, and it would never compare
        # equal to a validated config, so upsert_config would mint a version on
        # every resend. Migration 0030 writes the same two.
        CheckConstraint(
            "(gain_reduction_ref_db IS NULL) = (gain_reduction_surv_db IS NULL)",
            name="ck_node_configs_gain_reduction_pair",
        ),
        CheckConstraint("(notch_dab IS NULL) = (notch_rf IS NULL)", name="ck_node_configs_notch_filters_pair"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    # Nullable since contract 1.1.3: an owner cannot always supply the geometry
    # at setup, and such a node is carried without being placed. Latitude and
    # longitude are validated as a pair; altitude stands alone.
    rx_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    rx_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    rx_alt_ft: Mapped[float | None] = mapped_column(Float, nullable=True)
    tx_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    tx_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    tx_alt_ft: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Nullable since 1.2.2: an owner who cannot name the illuminator, the same
    # case the coordinates above carry.
    tx_callsign: Mapped[str | None] = mapped_column(String(32), nullable=True)
    fc_hz: Mapped[float] = mapped_column(Float)
    fs_hz: Mapped[float] = mapped_column(Float)
    # Both nullable, and neither null may be filled in. A null width means the
    # antenna is not characterised, which is every node in the fleet: retina-gui
    # does not collect the geometry from owners, and an invented width would be
    # wrong data indistinguishable from a measurement. A null azimuth means
    # broadside or, equally, not characterised, and 0.0 is aimed due north.
    beam_width_deg: Mapped[float | None] = mapped_column(Float, nullable=True)
    beam_azimuth_deg: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_range_km: Mapped[float] = mapped_column(Float)
    # Processing parameters, required on the wire since contract 1.1.0. Not null
    # like the other required columns: the validator rejects a config missing any
    # of them, so a null here would mean a bug upstream rather than a node that
    # genuinely has no CPI, and a made-up default would hide it.
    cpi_s: Mapped[float] = mapped_column(Float)
    delay_tolerance_us: Mapped[float] = mapped_column(Float)
    doppler_tolerance_hz: Mapped[float] = mapped_column(Float)
    # The node's hardware, optional on the wire since contract 1.7.0. Nullable
    # with no default because absent means unknown: the node did not say, and a
    # value filled in here would be indistinguishable from one it reported. The
    # wire carries gain reduction and the notch filters as pairs; each pair is
    # stored as two columns, one per value, mapped by the properties below.
    sdr_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    gain_reduction_ref_db: Mapped[float | None] = mapped_column(Float, nullable=True)
    gain_reduction_surv_db: Mapped[float | None] = mapped_column(Float, nullable=True)
    # A register state of the SDR, so what it means depends on sdr_model.
    lna_state: Mapped[int | None] = mapped_column(Integer, nullable=True)
    antenna_model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    antenna_gain_dbi: Mapped[float | None] = mapped_column(Float, nullable=True)
    antenna_polarisation: Mapped[str | None] = mapped_column(String(16), nullable=True)
    feedline_loss_db: Mapped[float | None] = mapped_column(Float, nullable=True)
    local_adsb_receiver: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    notch_dab: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    notch_rf: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Server-derived, filled in by the tower match: never part of a version's
    # comparison, since the node does not send them.
    tower_callsign: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tower_eirp_dbm: Mapped[float | None] = mapped_column(Float, nullable=True)
    tower_antenna_height_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    tower_band: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tower_polarisation: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tower_match_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    tower_matched_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())
    superseded_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    # The wire's two pairs over the columns that store them, so a validated
    # config constructs a row as it stands. Plain properties, neither mapped nor
    # hybrid: the registry mirror copies every column, and these are not
    # columns. node_pipeline's _WIRE_FIELDS names none of the hardware either,
    # so the pipeline's config hash and the detection mirror do not move.
    gain_reduction_db = _column_pair(
        "gain_reduction_db",
        "gain_reduction_ref_db",
        "gain_reduction_surv_db",
        "`[reference, surveillance]`, or None when the node reported neither.",
    )
    notch_filters = _column_pair(
        "notch_filters", "notch_dab", "notch_rf", "`[dab, rf]`, or None when the node reported neither."
    )


class NodeContact(Base):
    """Whom to contact about a node, as its owner reported it.

    Unverified by construction: it arrives over the node's bearer token, so
    whoever holds that token can set it. A support artefact, never an identity;
    when claiming binds a node to an account the account's verified email is the
    source of truth and this is the fallback for unclaimed nodes.

    Mutable, one row per node, unlike NodeConfig above. A frame references a
    configuration version for as long as the archive holds it, so personal data
    there could be neither corrected nor removed.

    Every retirement erases it (services/node_retirement.py), though the nodes
    row it hangs off stays, and a re-registration clears it too.
    """

    __tablename__ = "node_contacts"

    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), primary_key=True)
    first_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # ISO 3166-1 alpha-2, so the phone number above resolves: a national number
    # says nothing about where it is dialable from.
    country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())


class NodeClaim(Base):
    """Who owns a node, the address it was claimed with, and whether that
    address was ever confirmed.

    Separate from NodeContact above, which is the site contact: freely
    writable, replaced wholesale, granting nothing. This one is an
    authorisation boundary: `user_id` is what gates an owner's data. The address
    cannot be rewritten while the node has an owner, an omission does not clear
    it, and clearing it is release rather than a write from the node.

    Outside `node_contacts` for a second reason: routes/node_register.py calls
    delete_contact, so a re-register wipes that document, and neither the
    binding nor the confirmed address may go with it.

    `verified` is not `user_id IS NOT NULL` under another name. A click sets
    both, but an owner an administrator assigned has `user_id` set and
    `verified` false, and that difference is the whole of what the flag carries.

    Only a registered node can be owned: the foreign key makes an owner for an
    id that never came through v1 registration an integrity error, which the
    administrator's route answers as 404 before it writes.

    `owned_since` is when the current owner took the node, and
    `owned_since_user_id` the owner it was written for. Every writer here
    that changes `user_id` writes both in the same statement, and a release
    deletes the row. An owner is shown the node's history from then on and
    nothing before it (core/auth.py, get_user_tenures): what a node recorded
    under its last owner is that owner's. Code that does not know these
    columns changes `user_id` alone: the registry a receiving environment is
    pushed from production, or an image from before migration 0024 serving
    after a rollback. Every such writer stamps `updated_at` in the same
    write, and the read takes that instead.

    The trigger below drops the last owner's start in that write. Left on
    the row, it would be theirs again once the node went back to them by
    another such write, and with it the time somebody else held the node. It
    drops whatever start the write that changes `user_id` leaves unless it
    names the new owner, so a writer that sets the owner and writes the
    start in a later statement loses it. `updated_at` is no start otherwise:
    it also moves for writes that leave the owner as they found it, such as a
    second claim link clicked by the owner's own address.
    """

    __tablename__ = "node_claims"

    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), primary_key=True)
    # Indexed because "which nodes does this account own" is the hot lookup:
    # the owner websocket resolves it per connection and the analytics payload
    # per request.
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # A hard bounce from the provider's feed. Not a state: a node whose address
    # bounced is unclaimed, with the field live and a different address accepted
    # normally. The flag only changes what its setup UI says about the address
    # still on file, and refuses a re-send to that one.
    undeliverable: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # The person at the address declined, from the link its mail carried. Not a
    # state either: the node reads unclaimed with the address on file, as a
    # dropped challenge leaves it. It is the address's side the flag closes:
    # the claim is no longer offered to that person, on the dashboard or by a
    # mail they ask for again, so a decline cannot be taken back without
    # anybody at the node. The node asking again, by its resend or with
    # another address, clears it (services/claim_resend.py, send).
    declined: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())
    # Both null on a row with no owner.
    owned_since: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    owned_since_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


# NodeClaim's start follows its owner. Migration 0028 creates this on a
# migrated database, and this listener on one create_all builds; the parity
# test in tests/test_migrations.py holds the two to the same statement.
event.listen(
    NodeClaim.__table__,
    "after_create",
    DDL(
        """
        CREATE TRIGGER tr_node_claims_owner_start_follows_owner
        AFTER UPDATE OF user_id ON node_claims
        FOR EACH ROW
        WHEN NEW.user_id IS NOT OLD.user_id AND NEW.owned_since_user_id IS NOT NEW.user_id
        BEGIN
            UPDATE node_claims SET owned_since = NULL, owned_since_user_id = NULL WHERE node_id = NEW.node_id;
        END
        """
    ).execute_if(dialect="sqlite"),
)


class NodeLabel(Base):
    """What a node's owner calls it, on their own pages and nowhere else.

    Not the name a node supplies in its config, which is published: this one
    never reaches public_name or any public payload, and only the owner routes
    read it.

    Stored with the owner who set it and read only while `user_id` is still the
    node's owner in `node_claims`, so a node that changes hands, by a release,
    a new claim or an administrator, stops showing the last owner's label
    without any of those paths having to clear it. One row per node: the next
    owner's label replaces it. Deleting the account that set a label deletes it
    (core/sessions.py, remove_account), also on a node the account no longer
    owns.

    `user_id` is held as node_claims holds it, without a foreign key to `user`:
    an owner can be an administrator's Access identity, which has no account
    row. The node's key cascades, since a label is no record worth keeping a
    node for.
    """

    __tablename__ = "node_labels"

    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(255))
    label: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())


class NodeClaimChallenge(Base):
    """The one address a node has awaiting verification.

    `node_id` is the primary key, so "at most one pending challenge per node"
    is the schema's rule rather than a convention its writers keep. Nominating
    a new address replaces this row, and the handle it held is invalidated by
    the caller that displaced it, which is what stops a link mailed to a
    mistyped address working once the address is corrected.

    `handle` is what services/claim_links.py returns and what invalidation is
    called with. The token that goes in the mail is never stored.
    """

    __tablename__ = "node_claim_challenges"

    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), primary_key=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    handle: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[float] = mapped_column(Float)
    expires_at: Mapped[float] = mapped_column(Float)


class NodeToken(Base):
    """A node's bearer credential, stored only as a SHA-256.

    There is no expiry: authentication is `revoked_at IS NULL` and nothing else.
    Revoked rows are kept rather than deleted so that when a board was reflashed,
    and when its previous credential died, stays answerable.
    """

    __tablename__ = "node_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    issued_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    revoked_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class NodeReregisterApproval(Base):
    """An owner's or an administrator's approval for a registered node to
    register again (services/reregistration.py).

    Good for one registration until `expires_at`. Registering with it sets
    `used_at`; cancelling it, or a newer approval for the node, sets
    `cancelled_at` and `cancelled_by`. Closed rows are kept as the record of who
    allowed what. `granted_by` and `cancelled_by` name who allowed or cancelled:
    an owner by their account's id, an administrator by their Access identity.
    A row written before owners were named by id can hold the owner's address,
    and deleting that account rewrites it to the id (core/sessions.py,
    remove_account).

    `granted_by_role` is 'owner' or 'admin'. An owner's approval counts only
    while `granted_by_user_id` is still the node's verified owner, so one given
    before the node changed hands counts for nobody after it.

    `key_fingerprint` is the one key the approval is good for, the one the held
    attempt had proved when it was given. Null when it had proved none: the
    approval is then not tied to a key.

    The partial unique index keeps at most one row per node with neither
    `used_at` nor `cancelled_at` set. An expired row nobody closed is one of
    them, so a new approval closes every such row of the node before it is
    written.
    """

    __tablename__ = "node_reregister_approvals"
    __table_args__ = (
        CheckConstraint("granted_by_role IN ('owner', 'admin')", name="ck_node_reregister_approvals_role"),
        Index(
            "ux_node_reregister_approvals_open",
            "node_id",
            unique=True,
            sqlite_where=text("used_at IS NULL AND cancelled_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    granted_by_role: Mapped[str] = mapped_column(String(8))
    # The account that gave an owner's approval, in node_claims.user_id's
    # spelling; an administrator's account id when there is one.
    granted_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    granted_by: Mapped[str] = mapped_column(String(255))
    key_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    cancelled_by: Mapped[str | None] = mapped_column(String(255), nullable=True)


class NodeReregisterHold(Base):
    """A registered node's attempts to register again that waited for an
    approval, one row per node.

    `last_held_at` is when the attempt kept here was made: the latest since the
    node last registered, except that one that proved no key does not replace
    one that proved the key Mender accepts now. `proved_key_fingerprint` is the
    key it proved, null for none. Registering clears both. A release from
    before the key was recorded clears the time alone, and a key without a time
    counts for nothing. `last_mailed_at` is when its owner was last mailed
    about one; it outlives a registration, so the owner hears at most once per
    interval (services/reregistration.py, MAIL_INTERVAL_S).
    """

    __tablename__ = "node_reregister_holds"

    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), primary_key=True)
    last_held_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    proved_key_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_mailed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class NodeReport(Base):
    """What a node last said about itself on its heartbeat, one row per node.

    Diagnostic and untrusted: nothing decides whether a node is working from
    it, since `blah2: "up"` reads the same on a wedged node as a working one.
    It is here so an operator can read a node's own account without reaching
    the board. `errors` carries node-internal detail, so this is shown to
    administrators only.
    """

    __tablename__ = "node_reports"

    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), primary_key=True)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime())
    boot_id: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(16))
    # When `state` last changed, or the node last restarted: how long a node
    # has said `starting` is the signal, not that it says it.
    state_since: Mapped[datetime] = mapped_column(UTCDateTime())
    uptime_s: Mapped[int] = mapped_column(Integer)
    config_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    health: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    versions: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # The most recent errors across beats, oldest first, each {"at", "message"}.
    # A node clears its list once a beat is acknowledged, so the last beat's
    # list alone would lose an error a minute after it was reported.
    errors: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")


class NodeEvent(Base):
    """A human decision about a node, a retune the poller let keep its trust, or
    a desktop starting a new epoch, oldest first and never rewritten.

    Keyed to `nodes` without a cascade, so the record of who released a
    node's data outlives its registration. `actor` is `admin:<email>` for an
    administrator, the account's id for an owner, `poller` for the poller and
    `node` for a desktop whose own configuration started the epoch, or which ran
    on two computers at once.
    """

    __tablename__ = "node_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    # The polled radar's or the desktop's epoch the decision applied to.
    epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor: Mapped[str] = mapped_column(String(255))
    # Stamped here to the microsecond rather than left to the server default,
    # which keeps whole seconds: an owner's events start at NodeClaim.owned_since,
    # and a decision in the second the node changed hands has to fall on one
    # side of it. The default stays for rows written in SQL.
    occurred_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=lambda: datetime.now(UTC), server_default=func.now()
    )

    def __repr__(self) -> str:
        return f"NodeEvent(id={self.id!r}, node_id={self.node_id!r}, kind={self.kind!r})"


class PolledRadar(Base):
    """What polling a stock blah2 radar adds to its node.

    The node itself is an ordinary `nodes` row with a configuration version and
    a claim, so the pipeline, ownership and publication code read it unchanged.
    This row holds only how to reach the radar and how the poller finds it.

    The address is the operator's home: `__repr__` names neither it nor the
    credential, and the secret is Fernet ciphertext (core/secrets.py).
    """

    __tablename__ = "polled_radars"

    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), primary_key=True)
    # Moves on an endpoint edit or a config-fingerprint change: whenever what
    # the radar declares may have come from another box. Probation restarts
    # with it. Neither a credential change, the address moving network nor a
    # retune does this: an address is the operator's ISP or proxy moving them
    # about, and an operator retunes their own radar, so neither says which box
    # answers.
    epoch: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # As typed, with any userinfo removed.
    endpoint_raw: Mapped[str] = mapped_column(String(2048))
    scheme: Mapped[str] = mapped_column(String(8))
    host: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer)
    # Normalised `host:port`. Unique, so one radar cannot be registered twice
    # however differently its address was typed.
    endpoint_key: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    auth_user: Mapped[str | None] = mapped_column(String(255), nullable=True)
    auth_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Evidence of where the name pointed, never used to reach the radar.
    last_resolved_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # How often the name has moved to another network, and when it last did.
    # Evidence for the trust layer to weigh (123zgec4bxx), not a fence.
    network_moves: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_network_move_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    config_fingerprint: Mapped[str] = mapped_column(String(128))
    probe_passed_at: Mapped[datetime] = mapped_column(UTCDateTime())
    endpoint_changed_at: Mapped[datetime] = mapped_column(UTCDateTime())
    trust_state: Mapped[str] = mapped_column(String(16), default="probation", server_default="probation")
    unprotected: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # pending, streaming, stalled or unreachable.
    liveness: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    last_frame_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    # When the radar last served the configuration its epoch holds.
    last_config_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())

    def __repr__(self) -> str:
        return f"PolledRadar(node_id={self.node_id!r}, epoch={self.epoch!r}, liveness={self.liveness!r})"


class PolledRadarEndpointHistory(Base):
    """Each endpoint a polled radar has had, oldest first.

    Deleted with the registration by the database's cascade, which needs
    `PRAGMA foreign_keys=ON` (core/users.py). `changed_by` is a user id for an
    owner and `admin:<email>` for an administrator, the two being
    distinguishable because a uuid cannot contain a colon.
    """

    __tablename__ = "polled_radar_endpoint_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    node_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("polled_radars.node_id", ondelete="CASCADE"), index=True
    )
    old_key: Mapped[str | None] = mapped_column(String(320), nullable=True)
    new_key: Mapped[str] = mapped_column(String(320))
    resolved_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    changed_by: Mapped[str] = mapped_column(String(255))
    changed_at: Mapped[datetime] = mapped_column(UTCDateTime(), server_default=func.now())

    def __repr__(self) -> str:
        return f"PolledRadarEndpointHistory(id={self.id!r}, node_id={self.node_id!r})"


class Desktop(Base):
    """What running on its owner's own computer adds to a node.

    The node itself is an ordinary `nodes` row with a configuration version, a
    token and a claim. This row holds which computer it runs on and how far its
    data is trusted.

    It stays when the owner unlinks the node, so that the same account can link
    it back to the same id and history. `released_by_user_id` is that account
    and `released_owned_since` its NodeClaim.owned_since, and the two count
    only while the node has no owner. Deleting the account clears them and
    `machine_hash`, which leaves nothing here that ties the node to a person or
    a computer.
    """

    __tablename__ = "desktops"

    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), primary_key=True)
    # The computer's own hash of its system id. It recognises a computer and
    # proves nothing. Not unique: copies of one virtual machine share it, and
    # each may be a node of its own.
    machine_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    device_type: Mapped[str] = mapped_column(String(32))
    app_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    linked_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # A new one starts whenever the data may no longer be what was trusted: on
    # every link, and when the receiver or the transmitter has moved. Probation
    # restarts with it (services/desktop_trust.py). 0 until the first starts.
    epoch: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    epoch_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    trust_state: Mapped[str] = mapped_column(String(16), default="probation", server_default="probation")
    # The positions the epoch started at. A move is measured from here and not
    # from the last configuration, so many small steps add up to one.
    anchor_rx_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    anchor_rx_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    anchor_tx_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    anchor_tx_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    anchor_tx_callsign: Mapped[str | None] = mapped_column(String(32), nullable=True)
    released_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    released_owned_since: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

    def __repr__(self) -> str:
        return f"Desktop(node_id={self.node_id!r}, epoch={self.epoch!r}, trust_state={self.trust_state!r})"


class ProbationEvidence(Base):
    """How a node on probation compared with the ADS-B traffic it should have
    seen, one row per epoch and UTC day.

    For an administrator deciding whether to graduate the node: nothing
    graduates on its own. Desktops and polled radars both have these, so the
    key is to `nodes` alone. The sums and histograms are kept rather than the
    figures made of them, so that days add up.
    """

    __tablename__ = "probation_evidence"

    node_id: Mapped[str] = mapped_column(String(32), ForeignKey("nodes.node_id"), primary_key=True)
    epoch: Mapped[int] = mapped_column(Integer, primary_key=True)
    # YYYY-MM-DD.
    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    frames: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    detections: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    minutes_online: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # An aircraft in one 10 s bucket the node should have seen it in, and
    # whether a detection was where it was predicted.
    looks: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    matches: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # The same count for a prediction moved well outside the gates: what clutter
    # alone matches.
    chance_matches: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # In microseconds and hertz, over the matches.
    delay_error_sum: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    delay_error_sq_sum: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    doppler_error_sum: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    doppler_error_sq_sum: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    # Counts per fixed bin, in two rows each: the matches' own errors and the
    # moved prediction's.
    delay_histogram: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    doppler_histogram: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    # Every delay error at a fitting Doppler, matched or not, out past the
    # matching gate on both sides, where a wrong position shows as an offset.
    wide_delay_histogram: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    # Hex to [looks, matches, chance_matches].
    aircraft: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())

    def __repr__(self) -> str:
        return f"ProbationEvidence(node_id={self.node_id!r}, epoch={self.epoch!r}, day={self.day!r})"
