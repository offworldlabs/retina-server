"""Request and response models for the v1 node API.

These models are the wire contract rather than a transcription of one. It used
to be the other way round: the contract was a hand-written `nodes_api_v1.yml`
outside the repo and every bound here was copied from it. That file is retired,
and `contracts/nodes-v1.openapi.yaml` is generated from what is below, so a
bound changed here changes the published contract in the same commit.

Which raises the stakes rather than lowering them. The node client and the
conformance harness are independent implementations built against a pinned
version, so a bound is a promise to them: tightening one is a breaking change
and wants `NODE_API_VERSION` raised, not a quiet edit.

Request models forbid unknown keys, so the published schemas carry
`additionalProperties: false`. Response models do not, since this end emits them.
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    PlainSerializer,
    SerializerFunctionWrapHandler,
    StrictBool,
    WithJsonSchema,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from core.node_ids import DESKTOP, FLEET, node_id_pattern
from services.node_config import config_json_schema


def _reject_non_number(value: Any) -> Any:
    """Three shapes that are not a JSON `number` but that Pydantic's lax mode
    would otherwise accept for one.

    `bool` subclasses `int`, so `true` would be filed as 1.0. A numeric string
    coerces, so `"14.2"` would be filed as 14.2. Both would leave a frame
    carrying `"snr": [true]` or `"config_version": "7"` silently accepted
    instead of refused.
    """
    if isinstance(value, bool | str):
        raise ValueError("expected a number, not a boolean or a string")
    return value


def _rfc3339_z(value: datetime) -> str:
    """UTC with a `Z`, which is the form every example in the spec uses.

    Pydantic's default renders `+00:00`. Both are valid RFC 3339, but two other
    implementations read this field and one of them asserts on the suffix.
    """
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# `allow_inf_nan=False` closes the third hole `_reject_non_number` cannot: Starlette
# parses bodies with the stdlib `json` module, which accepts the bare `NaN` and
# `Infinity` literals, and a non-finite delay or SNR would otherwise reach the
# solver. Confirmed to survive the merge with a field's own `Field(ge=...)`.
Number = Annotated[float, BeforeValidator(_reject_non_number), Field(allow_inf_nan=False)]
# Ints cannot be non-finite, so only the shared string/bool guard applies here.
Count = Annotated[int, BeforeValidator(_reject_non_number)]
# AwareDatetime rather than datetime: `_rfc3339_z` calls `astimezone(UTC)`, which
# reads a naive value as local time, so a handler passing `datetime.utcnow()` would
# silently emit a `server_time` an hour wrong under BST instead of raising. This is
# the one field a node uses to detect clock skew, so a silent shift is the worst
# failure mode available.
#
# `WithJsonSchema` because the serialiser above replaces the serialization schema
# with a plain string, and serialization is the mode FastAPI documents responses
# in: without it the published contract types this field as a bare string and a
# generated client stops parsing it as a datetime.
ServerTime = Annotated[
    AwareDatetime,
    PlainSerializer(_rfc3339_z, return_type=str),
    WithJsonSchema({"type": "string", "format": "date-time"}, mode="serialization"),
]
# Fleet only: this is the Mender-anchored door, and no other system registers here.
NodeId = Annotated[str, Field(pattern=node_id_pattern(FLEET))]
# What the other door, linking a computer to its owner, answers with.
DesktopNodeId = Annotated[str, Field(pattern=node_id_pattern(DESKTOP))]
# A computer's hash of its own system id. The id itself never leaves it.
MachineId = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
DesktopDeviceType = Annotated[str, Field(pattern=r"^desktop-(macos|linux|windows)-(arm64|amd64)$")]
DesktopAppVersion = Annotated[str, Field(pattern=r"^[0-9A-Za-z.+_-]{1,32}$")]
NodeRef = Annotated[str, Field(pattern=r"^(nde|sim)[0-9a-z]{12}$")]
BootId = Annotated[str, Field(pattern=r"^[0-9a-z]{8,32}$")]

# Every bound below is declared ahead of its validator, and the ordering is the
# only reason these are named types rather than a `Field(...)` on each field. A
# constraint stacked on top of something that already carries a validator lands
# on the validator, and pydantic then publishes it as `ge`, which is not a JSON
# Schema keyword: a consumer of the generated contract drops the bound without
# saying so. Enforcement is identical either way — both orderings reject an
# out-of-range value — so this changes nothing but what reaches the schema.
ConfigVersion = Annotated[int, Field(ge=1), BeforeValidator(_reject_non_number)]
CpuPercent = Annotated[float, Field(ge=0, le=100, allow_inf_nan=False), BeforeValidator(_reject_non_number)]
Celsius = Annotated[float, Field(ge=-50, le=150, allow_inf_nan=False), BeforeValidator(_reject_non_number)]
DiskFreeMb = Annotated[int, Field(ge=0), BeforeValidator(_reject_non_number)]

# A body guard rather than a statement about how many detections a CPI produces,
# which is single figures in practice.
MAX_DETECTIONS = 512

AdsbHex = Annotated[str, Field(pattern=r"^[0-9a-f]{6}$")] | None

# A node's tracker confirms a handful of tracks at a time; the bound keeps a
# frame's track list at about 5 KB inside the 64 KiB body cap.
MAX_TRACKS = 32
# The tracker's run and track identifiers are opaque to the server, which keys
# on them and echoes them, so they are bounded to what a key and a log line hold.
TrackerToken = Annotated[str, Field(pattern=r"^[0-9A-Za-z._-]{1,64}$")]
# The tracker's anomaly names are lower snake case, `instant_direction_change`
# the longest today.
AnomalyType = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
DetectionIndex = Annotated[int, Field(ge=0), BeforeValidator(_reject_non_number)]
Associations = Annotated[int, Field(ge=1), BeforeValidator(_reject_non_number)]
Misses = Annotated[int, Field(ge=0), BeforeValidator(_reject_non_number)]
Speed = Annotated[float, Field(ge=0, allow_inf_nan=False), BeforeValidator(_reject_non_number)]
EpochSeconds = Annotated[float, Field(ge=0, allow_inf_nan=False), BeforeValidator(_reject_non_number)]
Fraction = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False), BeforeValidator(_reject_non_number)]

# Six values as of contract 1.1.0. `stalled` is a healthy node whose radar has
# stopped, which the server cannot tell from a network fault on its own.
NodeState = Literal["starting", "streaming", "stalled", "paused", "error", "stopping"]
ServiceState = Literal["up", "down", "unknown"]


class _RequestModel(BaseModel):
    """Base for every request model: an unexpected key is a 422, not a silent drop."""

    model_config = ConfigDict(extra="forbid")


class AcceptanceRecord(_RequestModel):
    """One versioned thing the owner accepted, and when."""

    version: str = Field(max_length=32)
    # Aware rather than plain: `format: date-time` carries an offset, and a naive
    # value would quietly mean whatever timezone the server happens to run in.
    accepted_at: AwareDatetime


class PublicationChoice(_RequestModel):
    """Whether this node's location is published, which is the only thing the
    choice governs. Either way the node runs its full pipeline, joins track
    association and contributes to multinode solves, and the network keeps
    everything it detects.

    `public`: the receiver appears on the public map at an approximate position,
    displaced by the deployment's location fuzz, with the uncertainty radius
    declared beside it. There is no option to publish a precise position.

    `private`: nothing that locates the receiver is published — no marker, no
    uncertainty disc, no coverage polygon, no ambiguity arcs, no single-node
    aircraft, no receiver coordinate, no archive listing. Solves the node
    contributed to are still published; the node's id is struck from the
    membership lists they carry.

    `choice` is required, with no default: a node must send an explicit value.
    It stands until the node registers again, which replaces it. Once an owner
    has chosen on the website, that choice stands instead, and what the node
    sends is not applied. A website choice of `public` ends when the node is
    released or given another owner, and the next registration decides again.
    """

    version: str = Field(max_length=32)
    accepted_at: AwareDatetime
    # The onboarding flow's own design preselects `public`; a default here
    # would let a body that never named the choice pass regardless, which is a
    # weaker check than that flow asks for. Two values and no third: a per-node
    # opt-out of the fuzz was considered and rejected, the fuzz being the
    # deployment's floor rather than a preference.
    choice: Literal["public", "private"]


class Agreements(_RequestModel):
    """Three separately versioned records, because they are withdrawn separately."""

    licence: AcceptanceRecord
    remote_management: AcceptanceRecord
    publication: PublicationChoice


class RegisterRequest(_RequestModel):
    node_id: NodeId
    board_model: str = Field(max_length=64)
    agreements: Agreements
    # Deliberately untyped, for the reason routes/node_register.py's module
    # docstring gives: a Pydantic model here would refuse a bad value before the
    # handler runs, ahead of identity resolution. Validation is
    # services/node_config.validate_config, from inside the handler.
    #
    # WithJsonSchema describes without enforcing: it replaces what is published
    # and leaves validation alone, so anything this schema forbids still reaches
    # the handler and is refused there.
    config: Annotated[dict[str, Any], WithJsonSchema(config_json_schema())]


class RegisterResponse(BaseModel):
    token: str = Field(min_length=32, max_length=128)
    node_ref: NodeRef
    config_version: ConfigVersion
    server_time: ServerTime


class LinkStartRequest(_RequestModel):
    """A computer asking for a code its owner can link it with."""

    machine_id: MachineId
    device_type: DesktopDeviceType
    app_version: DesktopAppVersion | None = None


class LinkStartResponse(BaseModel):
    """The two codes of one request, named as in RFC 8628, section 3.2.

    `device_code` is a secret the computer keeps: it polls and registers with
    it. `user_code` is shown to the owner, who confirms it at
    `verification_uri` while signed in, or opens `verification_uri_complete`,
    which has the code in it.
    """

    device_code: str = Field(min_length=32, max_length=128)
    user_code: str = Field(max_length=32)
    verification_uri: str
    verification_uri_complete: str
    # Seconds, both. `interval` is the least time between two polls.
    expires_in: int = Field(ge=1)
    interval: int = Field(ge=1)


class LinkPollRequest(_RequestModel):
    # Bounded and no more: what is not a code is answered as an unknown one is.
    device_code: str = Field(max_length=128)


class LinkPollResponse(BaseModel):
    """Where a request stands.

    `slow_down` is a poll that came too soon, and raises the `interval` to keep
    from then on. `expired` covers a code that is unknown or already used too.
    """

    status: Literal["pending", "slow_down", "approved", "denied", "expired"]
    interval: int = Field(ge=1)


class LinkAgreements(_RequestModel):
    """What the owner of a desktop accepts. Nobody manages a desktop remotely,
    so there is no such record to send."""

    licence: AcceptanceRecord
    publication: PublicationChoice


class LinkRegisterRequest(_RequestModel):
    device_code: str = Field(max_length=128)
    # The one the request was made with: a code is good on its own computer only.
    machine_id: MachineId
    board_model: str = Field(max_length=64)
    agreements: LinkAgreements
    # Untyped, and published all the same, as RegisterRequest's is: a
    # configuration is looked at only once the grant behind the code is good.
    config: Annotated[dict[str, Any], WithJsonSchema(config_json_schema())]


class LinkRegisterResponse(RegisterResponse):
    """As a registration's, with the id the server gave the node or kept for it."""

    node_id: DesktopNodeId


class AdsbTag(_RequestModel):
    """The node's own ADS-B correlation for one detection, position included.

    Which aircraft the node matched, and where that aircraft was, from the
    node's own receiver, at the frame instant.  The server files the position
    into its aircraft cache under the node's world, so the known lane can
    claim the detection and record a coverage calibration point without a
    position source of its own.  That matters most where the server only ever
    sees a node second-hand — the detection mirror — since a hex alone cannot
    be placed there.

    `alt` is feet: the receiver's geometric altitude (`alt_geom`) where it
    reports one, and its barometric altitude (`alt_baro`) where it does not.
    `gs` is knots and `track` degrees true, the units the node's enrichment
    reports and the TCP ingest already stores.  The expected/residual pair is
    the node's own prediction check, carried for the record; the server
    recomputes its own.
    """

    hex: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$")]
    lat: Number = Field(ge=-90, le=90)
    lon: Number = Field(ge=-180, le=180)
    alt: Number | None = None
    gs: Number | None = None
    track: Number | None = None
    expected_delay: Number | None = None
    expected_doppler: Number | None = None
    delay_residual: Number | None = None
    doppler_residual: Number | None = None


class TrackerRun(_RequestModel):
    """The tracker process whose ids a frame's tracks carry.

    The tracker's ids repeat after a same-day restart, so the server keys a
    track on (node, run, id), and a run it has not seen before starts a new
    namespace.
    """

    run: TrackerToken


class Track(_RequestModel):
    """One confirmed track, sent on every frame it is alive.

    The track names the detection it took this frame by index into the frame's
    arrays, so every detection is sent once, however many tracks there are.
    Tentative tracks are not sent. `deleted` is sent once, on the track's last
    frame.
    """

    id: TrackerToken
    state: Literal["active", "coasting", "deleted"]
    # Required and nullable: an active track took a detection this frame, and a
    # coasting or deleted one took none.
    hit: DetectionIndex | None
    n_associated: Associations
    # Consecutive frames without a detection.
    n_missed: Misses
    # The hex the tracker bound to the track; the per-detection `adsb` tags are
    # what the node's correlator said each frame.
    adsb_hex: AdsbHex
    # Strict so that `"true"` or `1` is refused rather than coerced, as
    # `_reject_non_number` does for numbers.
    is_anomalous: StrictBool
    anomaly_types: list[AnomalyType] = Field(max_length=16)
    max_velocity_ms: Speed
    # Unix epoch seconds of the first associated detection.
    born_t: EpochSeconds | None = None
    # dB, mean over every detection the track has associated.
    avg_snr: Number | None = None
    shadow_fraction: Fraction | None = None
    interference_fraction: Fraction | None = None


class DetectionFrame(_RequestModel):
    """One CPI's worth of detections. Carries no node identifier: the bearer
    token resolves to a node, and the frame is stamped server side.
    """

    # `extra="forbid"`, inherited from `_RequestModel`, is load bearing here
    # rather than tidiness: a frame that smuggled a node identifier would
    # otherwise be accepted silently instead of refused.

    # Unix epoch seconds, node clock, the end of the capture window. The samples
    # behind a frame span [t - cpi_s, t], and cpi_s lives in the node's
    # configuration rather than on the hot path.
    t: Number = Field(ge=0)
    # Restart-local, so it is only interpretable alongside boot_id.
    seq: Count = Field(ge=0)
    boot_id: BootId
    config_version: ConfigVersion
    delay: list[Number] = Field(max_length=MAX_DETECTIONS)
    doppler: list[Number] = Field(max_length=MAX_DETECTIONS)
    snr: list[Number] = Field(max_length=MAX_DETECTIONS)
    # The correlation as bare hexes, the form it took before `adsb` carried the
    # position.  Optional and deprecated since 1.5.0: `adsb` says the same hex,
    # and neither column sent means the node correlated nothing.
    adsb_hex: list[AdsbHex] | None = Field(
        default=None, max_length=MAX_DETECTIONS, json_schema_extra={"deprecated": True}
    )
    # The node's ADS-B correlation, one entry per detection, null where a
    # detection matched no aircraft.  See AdsbTag.
    adsb: list[AdsbTag | None] | None = Field(default=None, max_length=MAX_DETECTIONS)
    # The node's own tracker.  Neither field sent is a node that sends no
    # tracks.  `tracks: null` beside a `tracker` is a tracker with no output for
    # this frame, which says nothing about its tracks; `[]` is one that ran and
    # holds no confirmed track.
    tracker: TrackerRun | None = None
    tracks: list[Track] | None = Field(default=None, max_length=MAX_TRACKS)

    @model_validator(mode="after")
    def _arrays_are_parallel(self) -> "DetectionFrame":
        """The arrays are one table on its side, so a mismatch is a 422.

        `adsb_hex` and `adsb` are optional columns of that table.  A node that
        sends both says one correlation twice, so a tag's hex must match the hex
        beside it rather than become a second correlation.  A hex beside a null
        tag is one correlation without a position: the node matched the aircraft
        but had no usable fix for it.
        """
        n = len(self.delay)
        if len(self.doppler) != n or len(self.snr) != n:
            raise ValueError("delay, doppler and snr must be the same length")
        if self.adsb_hex is not None and len(self.adsb_hex) != n:
            raise ValueError("adsb_hex must be the same length as delay")
        if self.adsb is not None:
            if len(self.adsb) != n:
                raise ValueError("adsb must be the same length as delay")
            if self.adsb_hex is not None:
                for i, tag in enumerate(self.adsb):
                    if tag is not None and tag.hex != self.adsb_hex[i]:
                        raise ValueError(f"adsb[{i}].hex must equal adsb_hex[{i}]")
        return self

    @model_validator(mode="after")
    def _tracks_name_this_frames_detections(self) -> "DetectionFrame":
        """A track's `hit` is an index into this frame's arrays, and the frame
        and its tracks are one unit, so any track that does not add up refuses
        the whole frame.

        Hits are unique because the tracker associates a detection with at most
        one track, and one detection filed under two tracks would be one
        aircraft solved twice.
        """
        if self.tracks is None:
            return self
        if self.tracker is None:
            raise ValueError("tracks need a tracker: a track id is scoped by the run that minted it")
        n = len(self.delay)
        ids: set[str] = set()
        hits: set[int] = set()
        for i, track in enumerate(self.tracks):
            if track.id in ids:
                raise ValueError(f"tracks[{i}].id repeats an earlier track's id")
            ids.add(track.id)
            if track.state == "active":
                if track.hit is None:
                    raise ValueError(f"tracks[{i}] is active and must name its hit")
            elif track.hit is not None:
                raise ValueError(f"tracks[{i}] is {track.state} and must not name a hit")
            if track.hit is None:
                continue
            if track.hit >= n:
                raise ValueError(f"tracks[{i}].hit is outside this frame's {n} detections")
            if track.hit in hits:
                raise ValueError(f"tracks[{i}].hit is already another track's hit")
            hits.add(track.hit)
        return self


class DetectionAck(BaseModel):
    # v1 accepts a frame whole or not at all, so this always equals the array
    # length. The field exists so a later plausibility gate can accept fewer
    # without a new response shape.
    accepted: Count = Field(ge=0)
    config_stale: bool
    streaming_allowed: bool


class NodeHealth(_RequestModel):
    """Diagnostic only. The server decides whether a node is working from its own
    record of frame arrivals, not from this.

    The four values a node can always attempt to read are required and nullable,
    so a value it could not obtain arrives as an explicit null rather than as an
    absent key. `cpu_pct` is the motivating case: /proc/stat is cumulative, so
    the first beat after a start has no percentage to report.
    """

    cpu_pct: CpuPercent | None
    disk_free_mb: DiskFreeMb | None
    temp_c: Celsius | None
    blah2: ServiceState | None
    # Omitted entirely when ADS-B is disabled in node configuration, so absence
    # means disabled rather than unknown. An explicit null reads the same way.
    adsb: ServiceState | None = None


class NodeVersions(_RequestModel):
    owl_os: Annotated[str, Field(max_length=64)] | None = None
    retina_node: Annotated[str, Field(max_length=64)] | None = None
    blah2_image: Annotated[str, Field(max_length=64)] | None = None
    # The release of the tracker whose tracks the node sends.
    retina_tracker: Annotated[str, Field(max_length=64)] | None = None


class HeartbeatRequest(_RequestModel):
    state: NodeState
    uptime_s: Count = Field(ge=0)
    boot_id: BootId
    # Required and nullable. Only the server issues a version, so there is a
    # window at every start where the node genuinely holds none, and a node that
    # cannot build a configuration at all is the one most worth hearing from.
    config_version: ConfigVersion | None
    health: NodeHealth | None = None
    versions: NodeVersions | None = None
    # Accumulated since the last beat rather than a single slot, so transient
    # faults between beats are not lost. Anything beyond the bound is dropped
    # node side rather than truncating the request.
    errors: list[Annotated[str, Field(max_length=512)]] = Field(default_factory=list, max_length=32)


# Three states, and a bounce is not a fourth. A node whose address could not be
# delivered to is unclaimed: its address field is live and a different address
# is accepted normally, which is exactly what unclaimed means. What differs is
# only what its setup UI should say, so that travels as `undeliverable`.
ClaimState = Literal["unclaimed", "pending", "owned"]


class HeartbeatResponse(BaseModel):
    server_time: ServerTime
    config_stale: bool
    streaming_allowed: bool
    # The only place the node learns its public identifier has rotated.
    node_ref: NodeRef
    # Restated every beat rather than sent on change, like everything else here.
    # `GET /v1/nodes/claim` covers the minutes around setup, when somebody is
    # watching a wizard; this covers the years afterwards, and is how a release
    # performed in the dashboard reaches a node that stopped polling long ago.
    claim_state: ClaimState
    # No defaults: every handler that builds one of these sets all three, and a
    # default would let a future one omit a field and publish `unclaimed` for a
    # node that is owned. Required here also means non-optional in a generated
    # client, which is what a node author wants to read.
    claim_email: str | None
    claim_undeliverable: bool


class ConfigResponse(BaseModel):
    config_version: ConfigVersion


class ContactResponse(BaseModel):
    updated_at: ServerTime
    # The same three the heartbeat carries. A node correcting a phone number
    # learns its claim state from the answer rather than waiting for a beat,
    # which costs nothing: the handler has already read the node.
    claim_state: ClaimState
    # No defaults: every handler that builds one of these sets all three, and a
    # default would let a future one omit a field and publish `unclaimed` for a
    # node that is owned. Required here also means non-optional in a generated
    # client, which is what a node author wants to read.
    claim_email: str | None
    claim_undeliverable: bool


class ClaimResponse(BaseModel):
    """What the node is told about its own claim.

    Carried by `GET` and `PUT /v1/nodes/claim` alike, and by the 409 a node
    gets for nominating an address for a node that already has an owner: the
    node has to reconcile from that answer rather than retry it, so it is told
    which address won in the same response.
    """

    state: ClaimState
    # The address in play: the one awaiting verification while `pending`, the
    # one the node was claimed with while `owned`, and the last one offered, or
    # null, while `unclaimed`.
    email: str | None
    # `email` bounced hard and will not be mailed again. Nominating a different
    # address clears it.
    undeliverable: bool


class ErrorBody(BaseModel):
    """The shape every node-API refusal wears. `error` is a stable slug;
    `detail`, present only when it applies, names the offending field or value
    rather than describing it. Registration's own refusals never carry
    `detail`, by design.
    """

    error: str = Field(max_length=64)
    detail: Annotated[str, Field(max_length=512)] | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_detail(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Wrap rather than plain, so `exclude`, `include` and `by_alias` still do
        # what a caller expects. A plain serialiser builds the dict itself and
        # silently ignores all three.
        #
        # `detail` is typed nullable in the schema (`anyOf: [string, "null"]`)
        # because its Python type allows `None`, but the server never sends the
        # null half: this drops the key entirely rather than serialising it as
        # `"detail": null`, so an absent `detail` reads as absent rather than as
        # an explicit null a parser also has to handle. Doing it here rather
        # than asking every call site for `exclude_none=True` means a handler
        # cannot forget the flag.
        body = handler(self)
        if body.get("detail") is None:
            body.pop("detail", None)
        return body

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        # A model serialiser replaces the serialization schema with a free-form
        # object, and FastAPI documents responses in serialization mode, so an
        # error response would otherwise publish as an untyped map with the two
        # field names and their bounds gone. The fields are the same on both
        # sides of the wire, so the validation shape describes both honestly.
        if handler.mode == "serialization":
            return cls.model_json_schema(mode="validation")
        return handler(core_schema)
