"""What Mender knows about each device, for the admin console's fleet pages.

Separate from the Mender mirror (core/mender_mirror.py), which answers
registration and holds only what registration needs. Nothing here decides
whether a node may register, stream or be heard: it is read by administrators
and by the daily fleet check, and a row that is wrong or missing costs a
column on a page.

A sender outside the server reads Mender and posts devices in batches
(routes/fleet_mender_sync.py, and the admin route beside the other fleet
routes). A batch names the devices it carries and changes no other row, so a
fleet of any size arrives a page at a time and a sender may post only what
changed. How fresh a row is, is the row's own `reported_at`.

`node_id` carries no foreign key, as in the mirror: Mender can know a device
the registry has never seen.
"""

from datetime import datetime

from sqlalchemy import JSON, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from core.timestamps import UTCDateTime
from core.users import Base


class FleetMenderDevice(Base):
    """One Mender device as a sender last described it, keyed on Mender's id.

    Every value is a column, not a document, so a page can be sorted and
    filtered in the database. `open_deployments` is the exception: a short
    list that is only ever shown.

    Timestamps:
    - `generated_at`: when the sender read this device from Mender. A batch
      older than the stored one for a device does not replace it.
    - `reported_at`: when the server stored it.
    The rest are Mender's own, as sent.
    """

    __tablename__ = "fleet_mender_devices"
    __table_args__ = (Index("ix_fleet_mender_devices_node_id", "node_id"),)

    mender_device_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_checkin_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    inventory_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    os_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    retina_node: Mapped[str | None] = mapped_column(String(64), nullable=True)
    artifact_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    device_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mender_client: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kernel: Mapped[str | None] = mapped_column(String(128), nullable=True)
    update_poll_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    inventory_poll_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deployments_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deployments_failed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_deployment_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    last_deployment_artifact: Mapped[str | None] = mapped_column(String(256), nullable=True)
    last_deployment_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_deployment_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_failure_name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    last_failure_artifact: Mapped[str | None] = mapped_column(String(256), nullable=True)
    last_failure_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_failure_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    open_deployments: Mapped[list | None] = mapped_column(JSON, nullable=True)
    generated_at: Mapped[datetime] = mapped_column(UTCDateTime())
    reported_at: Mapped[datetime] = mapped_column(UTCDateTime())
    source: Mapped[str] = mapped_column(String(128))
