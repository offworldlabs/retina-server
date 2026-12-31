"""PUT /v1/nodes/config, where a node resends its full configuration.

The router carries no prefix: `routes/nodes.py` supplies it at mount. The
handler lands here and answers 200 on success.

Distinct from `services/node_config.py`, which validates a payload, and from
`services/node_config_store.py`, which versions it. Import both by their full
paths to keep them apart from this module.

Registration shares both, so the version this endpoint returns for an unchanged
resend is the one POST /v1/nodes/register would return.
"""

import logging

from fastapi import APIRouter, Depends, Request, Security
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from core.node_ids import DESKTOP, system_of
from core.nodes import Node
from core.users import get_async_session
from routes.node_responses import (
    INVALID_CONFIG,
    NODE_BODY_LIMITS,
    RATE_LIMITED_CONFIG,
    SERVER_ERROR,
    TOO_LARGE,
    UNAUTHORIZED,
)
from routes.node_schemas import ConfigResponse, ErrorBody
from services import desktop_trust, probation, publication
from services.node_auth import bearer_node, node_bearer_scheme
from services.node_config import ConfigInvalid, config_json_schema, validate_config
from services.node_config_store import upsert_config
from services.node_pipeline import register_with_pipeline
from services.node_rate_limits import token_rate_limiter

logger = logging.getLogger(__name__)

# Tag and security scheme as in routes/node_stream.py, and for the same reasons.
router = APIRouter(tags=["configuration"], dependencies=[Security(node_bearer_scheme)])


# `Error.detail`'s bound, from the contract and from ErrorBody in routes/node_schemas.py.
_MAX_DETAIL = 512


def _error(status_code: int, error: str, detail: str | None = None) -> JSONResponse:
    """The contract's `Error` shape. `detail` is dropped when absent, not nulled.

    Truncated rather than passed through: on an unknown field the detail is a key
    the caller chose, and a key longer than the bound would fail ErrorBody's own
    validation inside the handler and turn a 400 into a 500. A node retries a 5XX
    and does not retry a 400, so the body that says "this will never be accepted"
    is exactly the one that must not arrive as a server error.
    """
    if detail is not None:
        detail = detail[:_MAX_DETAIL]
    return JSONResponse(ErrorBody(error=error, detail=detail).model_dump(), status_code=status_code)


# The published description, written for whoever implements a node against this
# document. Given explicitly rather than left to the handler's docstring, which
# FastAPI would otherwise publish: that docstring is for whoever changes this
# module and talks about oracles and parse ordering, which is not the client's
# half of the story and not one this end should be broadcasting.
_DESCRIPTION = """\
The full configuration, in the same shape as the `config` object of a registration. Sent
when the node's configuration changes locally, and whenever a response carries
`config_stale: true` or a detection POST answers `409`.

The server creates a new version if the configuration differs from the active one, and
returns the active `config_version` either way. The node adopts whatever comes back and
stamps subsequent frames with it.

One thing to know: a configuration that moves the receiver a significant distance may
rotate the node's public `node_ref`, which the node learns from its next heartbeat. This
response does not mention it, and nothing about streaming depends on the node noticing.
"""


@router.put(
    "/config",
    response_model=ConfigResponse,
    responses={
        400: INVALID_CONFIG,
        401: UNAUTHORIZED,
        413: TOO_LARGE,
        429: RATE_LIMITED_CONFIG,
        "5XX": SERVER_ERROR,
    },
    summary="Resend the full configuration.",
    description=_DESCRIPTION,
    response_description="The active configuration version, whether or not this call created it.",
    operation_id="putConfig",
    openapi_extra={
        "x-cadence": "on local configuration change, on `config_stale`, and on a 409 from a frame",
        "x-max-body-bytes": NODE_BODY_LIMITS["/v1/nodes/config"],
        # The body is read inside the handler rather than declared, so FastAPI has
        # nothing to describe it with and the published operation would otherwise
        # take no body at all. The same object registration's `config` publishes,
        # which scripts/generate_openapi.py then hoists into the one component
        # both operations reference.
        "requestBody": {
            "required": True,
            "description": "The full configuration, in the same shape as `config` on `POST /v1/nodes/register`.",
            "content": {"application/json": {"schema": config_json_schema()}},
        },
    },
)
async def put_config(
    request: Request,
    node_id: str = Depends(bearer_node),
    session: AsyncSession = Depends(get_async_session),
) -> ConfigResponse | JSONResponse:
    """Store the configuration if it differs from the active one, and return the active version.

    The body is read here rather than declared as a parameter, and the bearer is
    resolved before it is touched. A body declared on the signature is parsed and
    validated by FastAPI ahead of the handler, which would put a body-shaped
    refusal in front of identity resolution and make the difference between it and
    a 401 an oracle for which tokens are live. Resolving the bearer as a dependency
    keeps that ordering — dependencies run first, and nothing here declares a body
    for FastAPI to parse. All that is asked of a body sooner is whether its text can
    be stored (routes/nodes.py), and a live token and a dead one get the same answer
    to that. It is also why the payload stays an untyped dict, as
    `RegisterRequest.config` does: `services/node_config.py` owns configuration
    validation, and it is called once identity has resolved.

    The limiter is asked in between, as routes/node_stream.py asks it: after the
    bearer, which says whose allowance is spent, and ahead of the validation, so
    an invalid configuration spends one as a valid one does.
    """
    refusal = token_rate_limiter.admit(node_id, "config")
    if refusal is not None:
        return JSONResponse(
            refusal.body,
            status_code=refusal.status_code,
            headers={"Retry-After": str(refusal.retry_after_s)},
        )

    try:
        payload = await request.json()
    except ValueError:
        # A body that is not JSON at all fails validation the same way a body that is
        # JSON but not a configuration does, and for the node the remedy is the same:
        # resending it unchanged will not help.
        return _error(400, "invalid_config", "config")

    try:
        config = validate_config(payload)
    except ConfigInvalid as exc:
        return _error(400, "invalid_config", exc.field)

    version = await upsert_config(session, node_id, config)
    node = await session.get_one(Node, node_id)
    changed = node.active_config_version != version
    node.active_config_version = version
    left = await desktop_trust.follow_config(session, node_id, config) if system_of(node_id) == DESKTOP else None
    await session.commit()
    if left is not None:
        # Before the pipeline has the new geometry, or a frame placed by it would
        # go out on the trust the old place had earned.
        probation.invalidate()
        publication.invalidate()
        logger.warning("node_api: %s starts a new epoch, on probation (%s)", node_id, left)

    # After the commit, so the pipeline is only told what the database has already
    # accepted; registering first and then failing to commit would leave the solver
    # using geometry no row records.
    if changed:
        logger.info("node_api: %s moved to configuration version %d", node_id, version)
        await _hand_to_pipeline(session, node, version)

    return ConfigResponse(config_version=version)


async def _hand_to_pipeline(session: AsyncSession, node: Node, version: int) -> None:
    """Put the new geometry in front of the solver, and alert rather than fail if it will not go.

    The version is stored and committed by this point, so the node's own job is done
    and a 500 would only have it resend a configuration the server already holds. Same
    shape, and the same reasoning, as prime_pipeline_at_startup.

    Be clear about what a failure costs, because it is not membership. Registration
    writes state.connected_nodes first and the analytics and associator registries
    after, so a failure in either of those leaves connected_nodes advertising the new
    configuration and its hash while the associator still holds the old geometry: the
    three disagree until the next restart primes them from the table. Nor is it
    retried. The version is committed, so the node row already reads it, and the next
    identical resend finds nothing changed and never reaches here. The alert is
    therefore the whole of the recovery path, which is why it carries the version.
    """
    from services.alerting import send_alert

    try:
        await register_with_pipeline(session, node)
    except Exception as exc:
        logger.exception("node_api: %s reached version %d but not the pipeline", node.node_id, version)
        send_alert(
            "node_config_handoff_failed",
            f"{node.node_id} stored configuration version {version} but did not reach the pipeline",
            {"node_id": node.node_id, "config_version": version, "error": str(exc)},
        )
