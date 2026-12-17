# Mender fleet data

The contract between a sender that reads Mender and retina-server's admin
console. The sender posts what Mender knows about each device; the server
keeps it in `fleet_mender_devices` and the Fleet Data page shows it.
Operations are in the runbook, under "Mender fleet data".

Not to be confused with [`mender-snapshot.md`](mender-snapshot.md), the
mirror that answers registration. The two share no route, token or table.

## Endpoints

| | Who | Auth |
| --- | --- | --- |
| `POST /api/internal/fleet/mender` | a sender, such as node-infra's `fleet_report.py` | `Authorization: Bearer <FLEET_MENDER_TOKEN>` |
| `POST /api/admin/fleet-mender` | an administrator | the admin console's sign-in |
| `POST /api/admin/fleet-issues/sync` | an administrator, with a fleet check run | the same; the batch is the run's `mender` key |
| `GET /api/admin/fleet-mender` | the Fleet Data page | the admin console's sign-in |

The token route answers 404 until `FLEET_MENDER_TOKEN` is set to at least 32
characters, 401 to any other caller, and 413 to a body over 1 MiB, which is
also where nginx stops a request to any of these routes.

## Body

```json
{
  "generated_at": "2026-12-14T23:30:02Z",
  "source": "fleet-report@central",
  "devices": [
    {
      "mender_device_id": "6703f1…",
      "node_id": "ret1a2b3c4d",
      "status": "accepted",
      "created_at": "2026-02-03T20:08:06Z",
      "last_checkin_at": "2026-12-14T23:29:10Z",
      "inventory_updated_at": "2026-12-14T23:20:00Z",
      "os_version": "v0.20.0",
      "retina_node": "retina-node-v0.4.9.0",
      "artifact_name": "owl-os-pi5-v0.20.0",
      "device_type": "pi5-v3-arm64",
      "mender_client": "5.1.0",
      "kernel": "6.12.62",
      "update_poll_s": 1800,
      "inventory_poll_s": 28800,
      "deployments_total": 25,
      "deployments_failed": 1,
      "last_deployment": {
        "name": "All devices - owl-os-pi5-v0.20.0",
        "artifact": "owl-os-pi5-v0.20.0",
        "status": "success",
        "finished_at": "2026-11-29T17:45:26Z"
      },
      "last_failure": {
        "name": "All devices - retina-node-v0.4.3.0",
        "artifact": "retina-node-v0.4.3.0",
        "finished_at": "2026-08-10T09:00:00Z",
        "reason": "the artifact never finished downloading"
      },
      "open_deployments": [
        { "name": "All devices - retina-node-v0.4.9.0", "artifact": "retina-node-v0.4.9.0", "status": "pending" }
      ]
    }
  ]
}
```

- `generated_at`: when the sender read Mender, ISO 8601 with a timezone, no
  more than 300 s ahead of the server's clock.
- `source`: 1 to 128 characters naming the sender.
- `devices`: at most 500, and the whole body at most 1 MiB, whichever is
  reached first. A larger fleet is sent as more batches; a device with its
  deployments can run past 2 kB, so 250 to a batch is a safe size.
- Only `mender_device_id` is required of a device. Every other key may be
  absent or null. Times are ISO 8601 with a timezone; the two poll intervals
  are whole seconds.
- Text longer than its column is cut, not refused. At most eight open
  deployments are kept.
- Keys the server does not know are passed over, on the batch and on a
  device, so a sender may send more than this server stores.

## What the server does with it

- **Only the devices named are changed.** A batch is not the whole fleet, and
  a device left out is left as it is. A sender may post a page at a time, or
  only what changed.
- **A device entry is the device as it stands.** A value it leaves out is
  cleared. The deployments are the exception: an entry with none of
  `deployments_total`, `deployments_failed`, `last_deployment`,
  `last_failure` and `open_deployments` says nothing of them, and the ones on
  file stand. A sender that could not finish reading the deployments sends the
  inventory that way.
- **An older reading does not replace a later one.** Each row keeps the
  `generated_at` it was stored from; a batch dated before it leaves the row
  alone and counts it as `unchanged`.
- **One bad device does not cost the batch.** It is named under `rejected`
  with its index and the reason, and the rest are stored. A device repeated in
  a batch is stored once.
- **A batch that is not one is refused whole** with 422 and nothing stored:
  not an object, no `generated_at` or `source`, `devices` not a list or over
  500, or dated ahead of the server's clock.

The reply:

```json
{ "stored": 31, "unchanged": 0, "rejected": [{ "index": 4, "mender_device_id": null, "reason": "mender_device_id: Field required" }] }
```

How fresh a row is, is its own `reported_at`: when the server stored it. The
Fleet Data page takes Mender's word for a device for 36 hours after that, so a
sender should post every device once a day, changed or not.

## Reading

`GET /api/admin/fleet-mender?sort=&order=&limit=&offset=` returns
`{"total", "reported_at", "devices": [...]}`: one page of at most 500 rows,
each row every column of the table, times as ISO 8601 UTC. `sort` is one of
`node_id` (the default), `status`, `os_version`, `retina_node`,
`last_checkin_at`, `inventory_updated_at`, `created_at`, `deployments_failed`,
`last_deployment_at`, `last_failure_at` and `reported_at`; `order` is `asc` or
`desc`. The sort runs in the database, so the first page of a large fleet is
its true highest or lowest, and a device with no value for the column comes
last either way.
