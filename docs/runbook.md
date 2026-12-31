# RETINA Operations Runbook

> Living document. Add notes after every real incident.initial draft — **operators must validate and annotate these steps against real events.**

---

## Environments

Three droplets. Each holds a gitignored `./.env` in `/opt/retina-server` carrying
`COMPOSE_FILE`, which selects that host's overlay, so a bare `docker compose up -d
--build` / `logs` / `ps` resolves correctly on all three and every command below is
identical everywhere.

On prod and staging the deploy writes that file itself each run, so it cannot be
missing, stale or wrong — if you find one naming the wrong environment, the deploy
stops before touching anything rather than deploying one environment onto
another's hostnames. The same is now true of test on a `deploy-test.yml` run;
after a `just deploy-test` rsync, which excludes `.env`, whatever is on the box
stays, so place it by hand once on a fresh droplet:
`cp deploy/env.test.example .env`.

On prod and staging, the deploy takes a rollback point before it moves anything
(`deploy/pre-deploy.sh`: the running images retagged `:rollback`, the commit tagged
`deploy-<timestamp>`) and marks the box mid-deploy with `.deploy-in-progress` until the
new container answers `/api/health`. A deploy that fails in a pre-flight touches nothing
and rolls nothing back; one that fails after the marker is written is rolled back by the
workflow itself (`rollback-production-on-deploy-failure` in
`production-deploy-verify.yml`, `rollback` in `staging-deploy-verify.yml`) through
`deploy/rollback.sh`. A marker left behind blocks
the next deploy until someone recovers the box and deletes it. Production also rolls back
when its smoke tests or E2E fail. Staging does not: a build that boots healthy and then
fails its suites stays there, blocking production, until the next merge.

| | prod | staging | test |
|---|---|---|---|
| **Overlay** | `docker-compose.prod.yml` | `docker-compose.staging.yml` | `docker-compose.test.yml` |
| **Deployed by** | CI, on push to `main` | CI, on push to `main` | `just deploy-test` (rsync, pre-review) or `deploy-test.yml` (CI, dispatch-only, git) |
| **Hostnames** | `*.retina.fm` | `staging-*.retina.fm` | `test-*.retina.fm` |
| **RAM / swap** | 7941 MB / 4 GB | 7941 MB / none | 7941 MB / 2 GB |
| **Fleet** | none (see below) | 50 @ 1.0s (50 fps) | 50 @ 1.0s (50 fps) |
| **TCP 3012** | published (real nodes) | closed | closed |
| **Docker image store** | containerd | containerd | containerd |

`deploy/setup-server.sh` keeps the store a box's daemon is already on and gives a
fresh box containerd. Switching a running box to the other store hides every image
it holds, `:rollback` included, until they are loaded into the new one.

Every box needs Docker Compose 2.39 or later. Older releases reject the
`provenance` key in `docker-compose.yml`'s build sections, so every compose
command there fails. With buildx they also build through Bake but look the result
up under the wrong name, so `up --build` keeps the old container and the deploy
passes on stale code: the deploy log reads ` server  Built` then
`Container ... Running`. Ubuntu's newer Compose is in `noble-updates`, which
unattended-upgrades does not take, so check `docker compose version` on a box
before deploying to it. CI's parity check renders the compose files with the
droplets' release, pinned as `COMPOSE_VERSION` in `ci.yml`, so move that pin
when the droplets' Compose moves.

A deploy whose image and compose config match what is running leaves the server
container running (the build keeps its image ID; see `docker-compose.yml`). Files
the server reads only at boot, such as the origin certificate under
`/etc/ssl/cloudflare`, are therefore not reloaded by every deploy: after replacing
one, `docker compose restart server`.

### The test droplet has two deploy paths

`just deploy-test` rsyncs your working tree, including uncommitted edits, so a
branch can be run under load before it is reviewed. That remains its primary
purpose and is unchanged.

`.github/workflows/deploy-test.yml` is a dispatch-only CI path that deploys a
pushed ref by git, and exists so the production auto-rollback machinery can be
exercised end to end without breaking production to do it. `pre-deploy.sh` and
`rollback.sh` are both git-based, so it requires `/opt/retina-server` there to be
a **git clone** — which is a change from this droplet's original rsync-only
design, and worth understanding before you re-provision it.

The two coexist rather than compete. `just deploy-test`'s rsync rules carry
`--exclude '.git'` and there is no `--delete-excluded`, so a clone survives every
sync untouched. What an rsync does do is leave the git tree dirty relative to
`HEAD`, so after one, git's view of "what is deployed" is a label rather than a
guarantee — the same caveat `just deploy-test-status` already prints. The next
`deploy-test.yml` run resets the tree, which clears it.

prod is the reference environment: `deploy/check-env-parity.py` compares the other
two against it in CI and fails on any difference not listed in its
`ALLOWED_DIVERGENCE`. staging and test differ from prod deliberately on the
simulator (prod runs none at all), hostnames, container names, resource limits,
published ports, and staging's E2E force-retire prefixes. All three join the
`retina-edge` network, where nginx reaches each droplet's own
tower-finder-service stack for `GET /api/towers`; test's instance deploys by
workflow_dispatch from that repo rather than on its merges, and
`deploy-test.yml` warns at pre-flight if nothing is on the network to answer.
Anything else is drift, and fails the check.

staging and test run the fleet 4x faster than production on the same four cores,
so per core it is 4x. The frame path copes (41 of
50 fps sustained, nothing dropped, frame queue at zero); the solver does not.
Expect per-solve times of 45-52s against production's 17s, a solver queue
oscillating to ~28% where production sits at 0%, and a much lower solve success
rate. Nothing drops, so it is a usable environment, but a solver measurement taken
there does not transfer to production.

Those per-solve figures predate the solver's re-solve suppression
(`SOLVER_RESOLVE_INTERVAL_S`, see `solver_latency_high` below), which was measured
to halve the candidates reaching the LM at this fleet shape. Re-measure before
quoting them.

Do not raise the fleet without measuring on the test droplet first: at 200 nodes / 0.5s
the solver never reached steady state at all. And read `solver_avg_latency_s` over
minutes rather than seconds — it is a cumulative mean that starts low after a boot
and takes several minutes to converge. `solver_last_latency_s` is the honest
per-solve figure.

Note when reading alerts from any environment: production currently reports
`degraded` with `geolocated_tracks` at 0, so seeing that on staging or test is not
evidence of a problem with the fleet size or with a branch under test.


### Real node detections on the test droplet and staging

Production forwards each accepted v1 detection frame to the
`/api/radar/detections/bulk` of every environment listed in its
`DETECTION_MIRROR_URL`, currently the test droplet and staging, so real nodes
appear there beside the synthetic fleet. It is one-way: nodes talk only to
production, and nothing a receiver returns reaches a board.

`DETECTION_MIRROR_URL` and `DETECTION_MIRROR_KEY` are comma-separated lists in
the same order, one key per URL, and each receiver holds its key as its own
`RADAR_API_KEY`. Every receiver has one, since a server without
`RADAR_API_KEY` refuses to start anywhere but a laptop, so no entry is left
empty. Add a receiver by appending to both lists on
production and redeploying; turn the mirror off by unsetting
`DETECTION_MIRROR_URL`. Lists of different lengths, an empty URL entry, or a
URL that is not https, leave the mirror unarmed with an error line in
production's log rather than arming the receivers that were fine.

One batch is built per second and posted to every receiver at once, so a slow or
unreachable receiver costs its own mirrored frames and nothing else; the mirror
drops rather than retrying. Each receiver has its own counters and health. The
mirror logs `detection mirror to <host> failing` on that receiver's transition
and once a minute after that, and raises a `detection_mirror` admin event naming
the host on each transition, so a failing staging beside a healthy test droplet
is distinguishable. Silence in the admin event log with frames still arriving on
production means every receiver is working; confirm it positively, one receiver
at a time, by checking that the real nodes appear in that receiver's
`/api/radar/analytics`, which names them by `node_ref` rather than by node id.

A mirrored node that appears there with `total_frames` stuck at 0 while the
others rise is almost certainly **blocked** in its reputation, not missing from
the mirror: check `cross_node.blocked_nodes`, and see "Node reputation penalties"
below for the switch and the unblock procedure.

### The node registry on the test droplet and staging

Production also pushes its node registry to every `DETECTION_MIRROR_URL`
receiver, with the same keys (`services/registry_mirror.py`): nodes, their
configs, claims, latest reports and events. Owners travel as addresses and are
bound to the receiver's account at that address, made if missing, so an owner
who signs in on test or staging finds their nodes there. Sign-in sessions go
too (`user_sessions`: the token's hash, never the token, owner as address), so
a person signed in on production is signed in on a receiver by the same
cookie, once production sets it on the parent domain
(`SESSION_COOKIE_DOMAIN=retina.fm` in `docker-compose.prod.yml`) and a push has
gone, which is within a minute of the sign-in. Signing out on production ends
it everywhere with the next push; signing out on a receiver ends only the
receiver's copy, which production's next diff restores. A receiver's own
sign-ins are its own and are never touched. Not pushed: node tokens, claim
challenges, polled radars, node contacts and the pre-session JWT cookies'
retirements (those cookies are signed with production's key and never sign in
elsewhere; a person who still holds one signs in on production once more).
Nor are desktops, their link requests or probation evidence, so a mirrored
desktop stays on probation on the receiver.

A diff goes once a minute; a full push goes at production's start and every six
hours, and removes rows production no longer has. An edit made on a receiver
stands until production changes that row or the next full push; nothing flows
back. `REGISTRY_MIRROR=off` on production stops the push alone.

The receiving route, `POST /api/internal/registry/sync`, is mounted only where
`RETINA_ENV` is `test`, `staging` or `dev`, and answers only the receiver's own
`RADAR_API_KEY`, on a laptop too. Production logs `registry mirror to <host>
failing` on a receiver's transition and once a minute after. Check a receiver
from its
droplet:

```bash
docker compose exec -w /app/backend server python3 -c \
  "import sqlite3; c=sqlite3.connect('data/users.db'); print([c.execute(f'select count(*) from {t}').fetchone()[0] for t in ('nodes','node_configs','node_claims')])"
```

---

## Server basics

Production unless stated otherwise. Every command in this document runs **on the
droplet**, from `/opt/retina-server`, unless it says otherwise. Connection details
(addresses, key names, SSH aliases) are deliberately not recorded here: this repo
is public, and the origin addresses sit behind Cloudflare precisely so they are not
advertised. Get them from the DigitalOcean console or your own `~/.ssh/config`.

| | |
|---|---|
| **Working dir** | `/opt/retina-server` |
| **Logs** | `docker compose logs -f --tail=200` |
| **Restart (no rebuild)** | `docker compose restart` |
| **Rebuild and restart** | `docker compose up -d --build` (wait ~5 s before testing) |
| **Health endpoint** | `curl -sk https://localhost/api/health` |
| **Metrics endpoint** | `adm /api/admin/metrics` (defined below) |
| **Dashboard** | `tst /api/test/dashboard` (defined below) |

Deployed boxes log at INFO, so the log holds each node TCP connection's peer
address (`services/tcp_handler.py`). Compose rotates it at 50 MB × 5 files
(`docker-compose.yml`).

`/api/admin/*` requires an administrator, and a request to localhost arrives
below Cloudflare with no assertion for the origin to verify, so a bare `curl`
answers 401. Define `adm` once per shell from a browser session on the console:

```bash
# Sign in at the admin console, then copy the CF_Authorization cookie
# (devtools, Application, Cookies). It holds the same signed assertion that
# Cloudflare injects on a proxied request, so the origin verifies it identically.
export CF_ASSERTION='<the cookie value>'
adm() { curl -sk -H "Cf-Access-Jwt-Assertion: ${CF_ASSERTION}" "https://localhost$1"; }
```

It expires with the Access session and carries the email of whoever signed in, so
anything you reach with it is attributed to that person in `/api/admin/events`.
Every `adm` below assumes it.

`/api/test/*` reads answer an administrator or the radar key, and the droplet holds
the key, so `tst` reads it there without it passing through your shell history. It goes
through the public hostname, because nginx refuses a request to localhost, which
carries no Cloudflare client certificate:

```bash
API_HOST=api.retina.fm  # staging-api.retina.fm on staging, test-api.retina.fm on retina-test
tst() { curl -s -H "X-API-Key: $(sed -n 's/^RADAR_API_KEY=//p' /opt/retina-server/backend/.env | tail -1)" "https://${API_HOST}$1"; }
```

All state is **in-memory**. A container restart loses all connected nodes, active tracks, and in-flight frame data. State is snapshotted to disk every 60 s and restored on next startup (trust scores, reputations, accuracy samples, node identities).

### Graceful shutdown and privacy readiness

The application closes radar TCP connections, cancels and awaits its background
tasks, and stops solver workers before final snapshot and archive writes. A
synchronous job gets a bounded shutdown wait; if it is still running, the log
names the unfinished executor or solver workers. Final mutable-state writes are
skipped in that case, and another lifespan in the same process refuses to start
until the old work finishes. The ADS-B snapshot buffer is the exception: it is
written either way, unless its own flush is still writing, which the shutdown
does not wait for and logs as rows that may not be written. Python cannot force
a running native computation to stop, so process termination can still require
the container supervisor's stop timeout. Final snapshot and archive writes are
synchronous I/O and are not covered by the background-work wait budget. Pending
frame and solver queues are not drained during shutdown. The last periodic
snapshot remains the recovery point.

Publication policy is loaded after the database is ready. If the first privacy
query fails, public aircraft feeds are empty and policy-dependent analytics or
archive requests return `503` with `Retry-After: 5`. The authenticated owner
aircraft feed still uses its owner-filtered data. A later refresh failure uses
the last successfully loaded policy. This is separate from a healthy database
reporting that no nodes are private, which permits normal publication.

### Database migrations

Applied automatically by `deploy/start.sh` on every container start, before
uvicorn. A failed migration aborts the boot and the deploy health gate reports
it; the container will not serve against a half-applied schema.

To see where a droplet stands:

```bash
ssh retina-prod 'cd /opt/retina-server && docker compose exec server \
    sh -c "cd /app/backend && python3 -m alembic current"'
```

Redeploying an older image does not undo a migration. `upgrade head` does not
stop gracefully at the newest revision the older image recognises: it fails
with `Can't locate revision identified by '<rev>'`, because that revision's
file is not in this image's `migrations/versions/`. `start.sh` treats
specifically that failure as tolerable and continues the boot rather than
crash-looping the container, which would defeat the point of rolling back. Any
other migration failure still aborts the boot as before.

That tolerance is not a judgement that the gap is harmless, and `start.sh`
cannot make that judgement: the revisions the database is ahead by are
precisely the ones missing from that image's `migrations/versions/`, so all it
holds is a revision id it cannot resolve. The grading happens at rollback time
instead, on the host, where both trees are reachable.

`deploy/rollback.sh` prints a `── Database` block once it reaches the health
check, on both of that check's outcomes. An abort before then (a failed `git
fetch`, checkout, submodule update or `docker compose` step) exits without one.
Where the gap can be computed the block names the revision the database is left
at and grades each revision in it:

- All additive: the restored code never reads what they added, so it is safe to
  serve, and the rollback exits `0`.
- Any destructive or undeclared revision: the rollback still completes, because
  restoring service comes first, then exits `2` naming the revision to
  downgrade to, or, if the tree being restored predates the migration history,
  saying that no safe target can be named.
- The gap could not be graded at all, either because no `deploy-*` tag records
  the commit the restored image was built from or because git failed: the
  rollback completes and exits `2` saying so, with no revision to name.
  Ungradable is treated as unsafe throughout.

Exit `1` keeps its existing meaning of a failed health check and says nothing
about the database.

To roll back past a destructive revision, downgrade and then redeploy:

```bash
ssh retina-prod 'cd /opt/retina-server && docker compose exec server \
    sh -c "cd /app/backend && python3 -m alembic downgrade <revision>"'
```

Additive is not enough for `0039`: before rolling back past it, see
[Rolling back past desktop nodes](#rolling-back-past-desktop-nodes).

#### Declaring a revision's rollback safety

Every revision carries a module global beside `revision` and `down_revision`:

```python
rollback_safety = "additive"  # or "destructive"
```

`additive` means the schema after this revision is still valid for code written
against the schema before it: a new table, column or index, a column widened to
nullable, a relaxed constraint. `destructive` is everything else: a dropped or
renamed table or column, a narrowed type, a `NOT NULL` added without a default,
a tightened constraint. The test is whether the previous revision's code can run
its queries unchanged against this schema.

`just new-migration` takes it as an argument and writes it in.
`backend/tests/test_migrations.py` fails if a revision does not declare one, and
a revision that reaches a droplet undeclared is graded destructive.

---

## Outbound mail

Sign-in and node-claim links go through a durable outbox: the table
`mail_outbox` in `backend/data/users.db`, drained by a worker inside the app. A
failed send is retried with backoff, from about 10 s doubling to 5 min, at most
8 attempts, and a link with under a minute to live is never sent. A restart
loses nothing. Settled rows are kept 7 days.

Final statuses are `sent`, `undeliverable` (hard bounce or suppressed recipient
in the send answer), `rejected`, `failed` (8 attempts, or the body unreadable),
`expired` and `cancelled` (replaced by a newer claim mail); `queued` and
`settling` are still in flight. A `settling` row was sent or refused already
and waits only on the step that records the outcome on its claim. If that step
keeps failing, the row settles anyway once its link has died and it has been
taken 17 times, with `last_error` starting "the claim handler never completed"
and an ERROR naming the row id. To see where a mail went, read the status and
`last_error`, never the body (a live body is the link itself, wiped on settle):

```bash
cd /opt/retina-server && docker compose exec -T server python3 - <<'PY'
import sqlite3
db = sqlite3.connect("file:/app/backend/data/users.db?mode=ro", uri=True)
print(db.execute("SELECT status, COUNT(*) FROM mail_outbox GROUP BY status").fetchall())
for row in db.execute(
    "SELECT id, kind, status, attempts, datetime(created_at, 'unixepoch'), last_error "
    "FROM mail_outbox WHERE status NOT IN ('sent', 'cancelled') ORDER BY id DESC LIMIT 20"
):
    print(row)
PY
```

Bodies are encrypted with a Fernet key in `backend/data/mail-outbox.key`, created
on first use beside `users.db` in the backend-data volume. The daily object store
backup copies `users.db` alone, so restoring without the key makes mail still queued
settle `failed`; nothing else is lost.

When no mail can leave (no `CLOUDFLARE_EMAIL_TOKEN`, no `HOST_APP`, an unusable
key), `/v1/nodes/claim` and its resend answer 503 `mail_unavailable` with
`Retry-After` and record nothing, so the node never shows a pending claim. Sign-in
answers 503 "Sign-in by email is unavailable". From the console, an address change
(the account's own or an administrator's) answers 503 "Changing the address by
email is unavailable", and a claim mail asked for again from the claim page or My
Nodes answers 503 "Claiming by email is unavailable". The server log names the cause.
A token, account or sending-domain refusal from Cloudflare (401, 403, 404) is
retried like any failed send, and each attempt logs an ERROR with its code.

### Bounce and complaint events

Without a queue, bounces and suppressions in the send answer still mark the claim
address undeliverable. The queue adds hard bounces and complaints reported
after the send. Soft bounces and rejected-as-suppressed events change nothing: a
suppression is not proof of a dead address.

Run these with wrangler, once per environment, each with a queue of its own (a
pulled event is gone for any other puller). Names in angle brackets are yours.

1. Create the queue and its dead-letter queue. Retention defaults to 4 days, goes
   up to 14 (1209600 s), and is fixed at 24 h on the Workers Free plan; events
   wait that long while the server is down.
   `wrangler queues create <queue> --message-retention-period-secs 1209600`
   `wrangler queues create <dlq> --message-retention-period-secs 1209600`
2. Add a pull consumer. An event the server fails to apply goes back on the queue
   and, after `--message-retries` (default 3, at most 100), to the DLQ; without
   a DLQ it is deleted. A DLQ nobody pulls keeps messages 4 days.
   `wrangler queues consumer http add <queue> --message-retries 5 --dead-letter-queue <dlq>`
3. Subscribe the sending domain (one domain per subscription). `--events` takes
   the short names, as in Cloudflare's other examples; the delivered payload
   type is the full `cf.email.sending.message.*` either way, and that is what
   the server filters on.
   `wrangler queues subscription create <queue> --source email.sending --zone-id <zone> --domain <sending domain> --events message.bounced,message.complained`
   Check it with `wrangler queues subscription list <queue>`: it should show the
   subscription with both events.
4. Make an API token with Account > Queues > Edit (read and write; the server
   writes to acknowledge).
5. Set `CLOUDFLARE_EMAIL_EVENTS_QUEUE_ID` (from `wrangler queues list`) and
   `CLOUDFLARE_EMAIL_EVENTS_TOKEN` in `backend/.env`; the account id is already
   in `docker-compose.yml`. Restart the server.
6. Check `docker compose logs server | grep "Mail events"`. `Mail events: on`
   means it is pulling; `Mail events: off, since <names> not set` says what is
   missing.

Cloudflare signs nothing here, so the pull token and account id are the only
trust. Keep the queue for this subscription alone.

---

## Sign-in codes

A sign-in mail somebody asked for, from the console or the app, has a code of 8
letters (`WDJB-MJHT`) under its link, to type where the mail was asked for. The
code works once, for 15 minutes, and only with the request that asked for it,
which has 5 tries. The code and the link spend each other. A mail an
administrator sends ("Send sign-in link") has the link alone.

One network (an IPv4 address, or an IPv6 /64) may check 5 codes a minute, then
the answer is 429. The networks of one IPv6 /48 may check 40 between them.
nginx's limit on `/api/auth/`, also 5 a minute (`deploy/nginx-security.conf`),
counts asking and checking together.

When somebody's code does not work, they can ask for a new mail and use the code
in the newest one, or open the link. Wrong codes leave the link working. Asking
again from the same place keeps the code already mailed good until a newer one is
mailed, and gives back no tries while any are left.

### Review sign-in

One address can also sign in with a fixed code of 16 letters, for app store
reviewers, who cannot read a mailbox of ours. It is off unless both
`REVIEW_SIGNIN_EMAIL` and `REVIEW_SIGNIN_CODE_HASH` are in `backend/.env`. The
account is an ordinary one: it owns no node until it is given one, and is never
an administrator.

**Switch it on.** Pick an address with `review` before the @, at a mailbox of
your own, since each request still mails it a link and a code:

```bash
cd /opt/retina-server && docker compose exec -w /app/backend server python3 -m scripts.review_code app-review@example.com
```

It prints the code, once, and two lines:

```
REVIEW_SIGNIN_EMAIL=...
REVIEW_SIGNIN_CODE_HASH=hmac-sha256:...
```

The code cannot be shown again, so copy it now for the store's review form. Put
the two lines into `backend/.env`, apply them and read the start-up line:

```bash
cd /opt/retina-server && docker compose up -d server
docker compose logs server | grep -i "review sign-in"
```

`Review sign-in is on: ...` says it is on. The reviewer asks for a mail with
that address and types the fixed code; no mail has to be read. While the sign-in
is on, the account cannot change its own address, as that would lock out the next
reviewer. An administrator still can, under Users.

**Change the code** by running the command again, replacing both lines and
running `docker compose up -d server`. The two lines belong together: after the
address alone is changed, the old code no longer works.

**Switch it off** by deleting both lines, then `docker compose up -d server`.

**Open sessions stay open** after a change or a switch off: a session lasts 7
days without use and 30 at most ([Auth model](architecture.md#auth-model)). To
end them, deactivate or delete the account in the admin console, under Users. A
deactivated account refuses the review sign-in until it is reactivated. Deleting
it releases its nodes, and while the sign-in is on, the next review sign-in
makes a new account. The same goes for a reviewer who deletes the account
themselves.

**Give the account a node.** The account exists from its first sign-in, so sign
in once with the address and the code. Then, in the admin console:

1. Open Nodes and click the node. Its card names the present owner under "Owner
   email".
2. On the node's page, under Claim, press "Assign owner", or "Reassign owner"
   when it has one.
3. In "Search accounts by email", type part of the address, pick the account and
   press "Assign" (or "Reassign").

A node has one owner, so this takes it from whoever has it now: it leaves their
account, and its claim address and verification are cleared. Giving it back the
same way restores neither, and their view of its records starts again from that
moment. The review account sees what any owner does, the node's true location
included, so give it a node of your own.

**Log lines.** At start the server logs `Review sign-in is on: the account at
REVIEW_SIGNIN_EMAIL also signs in with its fixed code.`, or `Review sign-in is
off:` and a reason. With neither setting in `backend/.env` it logs nothing.

| Reason it is off | What to do |
|---|---|
| `REVIEW_SIGNIN_EMAIL is not set.` | Add the line, or delete the other one to leave the sign-in off. |
| `REVIEW_SIGNIN_CODE_HASH is not set.` | Add the line, or delete the other one to leave the sign-in off. |
| `REVIEW_SIGNIN_EMAIL is not an email address.` | Run the command again with the right address and replace both lines. |
| `REVIEW_SIGNIN_EMAIL has no "review" before the @.` | Run the command again with an address that has it and replace both lines. |
| `REVIEW_SIGNIN_CODE_HASH is not a line printed by scripts.review_code.` | Run the command again and copy both lines whole. The value is the `hmac-sha256:` hash, not the code. |
| `REVIEW_SIGNIN_CODE_HASH is weak: its salt is shorter than what scripts.review_code uses.` | Run the command again and replace both lines. |

A sign-in that is turned away logs `Refusing a review sign-in:` and a reason,
while the reviewer is told only that the code is not right.

| Reason it is refused | What to do |
|---|---|
| `the account is flagged as an administrator's.` | Run the command again with another address and replace both lines. |
| `Cloudflare Access knows the address as an administrator's.` | Run the command again with another address and replace both lines. |
| `the address is one another account used before.` | If that is the review account itself, after an administrator changed its address, delete the account under Users: this frees the address, and the next review sign-in makes a new account with the same code. Otherwise run the command again with another address and replace both lines. |
| `the account is deactivated.` | Reactivate it under Users, if it should sign in again. |

Each review sign-in is in the admin console's event log, under Events, as
`Review sign-in to account <id>`.

---

## Mender mirror

mender-auto-accept, on the central host that holds the Mender token, pushes the
whole Mender fleet to each server every 30 s. The server keeps it in the
`mender_devices` table and, in `mirror` mode, answers registration from it
instead of calling Mender, so the Mender token no longer sits on the droplets.
The contract is in [`mender-snapshot.md`](mender-snapshot.md).

`MENDER_SOURCE` in `backend/.env` picks where registration asks:

| Value | Registration asks | Notes |
|---|---|---|
| `api` (default) | Mender, live, with `MENDER_PAT` | Unchanged from before the mirror |
| `shadow` | Mender, live; the mirror is also read and compared | Disagreements are logged, the live answer decides |
| `mirror` | `mender_devices` only | Refuses with `mender_unreachable` when the mirror is stale: no snapshot, or the last one older than `MENDER_MIRROR_MAX_AGE_S` (default 300 s); the other reasons are under `mender_unreachable` below |

Case and surrounding spaces are ignored, and blank means `api`. Any other value
refuses registration and raises `mender_unreachable`.
`MENDER_PAT`, `MENDER_SERVER` and `MENDER_TIMEOUT_S` are only read in `api` and
`shadow`, and go at step 7 below.

A device the server could not store cleanly is kept with an issue (the
`snapshot_issue` column), for example a `node_id` that two devices claim.
`GET /api/admin/fleet` carries the issue on the row, and registration
refuses that `node_id` alone, logging `mender mirror refuses <node_id> as
ambiguous: ...` at WARNING, with the ids quoted. The rest of the push is
applied. The 200 reply counts these as `rejected`. A device's issue is logged as
a WARNING only when it is new or has changed since the last push, so a standing
issue does not repeat every 30 s; the log carries at most 20 such lines per push
and then one line with the number left. Refused pushes (401) are logged as a
WARNING at once and then at most once a minute, with the count held back and the
last client address. What is checked and what is stored is in
[`mender-snapshot.md`](mender-snapshot.md).

The test environment stays on `api`. Give it a `MENDER_SYNC_TOKEN` and a third
target in `RETINA_SYNC_TARGETS` only if you want it fed.

After any change to `backend/.env`, `docker compose up -d server` applies it;
`docker compose restart` does not re-read the file.

### Cutover

Prod and staging, in order. Steps 1 to 6 are reversible.

1. Ship the release with `MENDER_SOURCE=api` (the default). Nothing changes yet.
   nginx refuses a request to localhost, so the check runs inside the server
   container, as `deploy/wait-for-health.sh` does. Define `snap_status` once per
   shell, in `/opt/retina-server`; it POSTs with no token and prints the status:
   ```bash
   snap_status() { docker compose exec -T server python3 -c "import http.client as h; c = h.HTTPConnection('localhost', 8000); c.request('POST', '/api/internal/mender/snapshot', b''); print(c.getresponse().status)"; }
   ```
   With no token set it answers 404:
   ```bash
   snap_status
   # 404
   ```
2. Mint one sync token per environment and set it by hand. Never reuse one
   across environments, and keep it out of tickets and chat.
   ```bash
   openssl rand -hex 32
   vi /opt/retina-server/backend/.env      # MENDER_SYNC_TOKEN=<token>
   docker compose up -d server
   snap_status
   # 401 now: configured, and this request carried no token
   ```
   To see the route as the sender does, through Cloudflare and nginx, use the
   public API host (`API_HOST` as set for `tst`) with a browser User-Agent, or
   Cloudflare answers 403 with `error code: 1010`:
   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' -A 'Mozilla/5.0' -X POST "https://${API_HOST}/api/internal/mender/snapshot"
   # 401
   ```
   A token shorter than 32 characters counts as unset: both checks keep
   answering 404 and the log has an ERROR line naming `MENDER_SYNC_TOKEN`, once
   and then at most once a minute with the count held back.
3. Ship node-infra with the targets. On the central host, add one `url=token`
   pair per environment to `RETINA_SYNC_TARGETS` in the auto-accept `.env`
   (format in node-infra's README). The timer starts the service every 30 s, so
   the next run picks it up. Check the pushes land:
   ```bash
   # On the central host
   journalctl -u mender-auto-accept.service --since '5 min ago'
   ```
   Then read the mirror's state (`adm /api/admin/fleet`, as below). `mirror`
   should show `last_snapshot_at` seconds old, `source` as
   `mender-auto-accept@<host>`, the `device_count`, and `stale` false.
4. Shadow. On prod and staging set `MENDER_SOURCE=shadow` and run
   `docker compose up -d server`. Read what it finds:
   ```bash
   docker compose logs server | grep 'mender shadow'
   docker compose logs server | grep 'mender shadow' | grep -v 'shadow agrees'
   ```
   `agrees for <node_id>` is INFO. `disagrees for <node_id>: api=... mirror=...`
   and `could not read the mirror for <node_id>: <reason>` are WARNING; find the
   cause of every one before moving on. A node the mirror refuses as ambiguous
   also has a `mender mirror refuses` line. Stay in shadow for at least three
   days and at least one real registration or reflash, which is the only case
   that exercises the comparison. A node that never re-registers proves nothing.
5. Set `MENDER_SOURCE=mirror` on staging and `docker compose up -d server`.
   Register or reflash a staging node and confirm it is accepted, and
   that no `mender_unreachable` arrives. A node that is already registered
   needs an approval first, or must have no verified owner and have been quiet
   (see "Registering a node again").
6. Same on prod.
7. Remove the Mender token from the servers. This needs the follow-up change
   that deletes the api and shadow code. After it ships, delete `MENDER_PAT`,
   `MENDER_SERVER` and `MENDER_TIMEOUT_S` from `backend/.env` on each droplet,
   run `docker compose up -d server`, and check
   `grep MENDER_PAT /opt/retina-server/backend/.env` finds nothing.
8. In the Mender UI revoke the old Personal Access Token and create a new one for
   the auto-accept host only, in that host's `MENDER_PAT`.

Rollback before step 7: set `MENDER_SOURCE=api` in `backend/.env` and run
`docker compose up -d server`. From step 7 the PAT is gone from the servers, so
the way back is a redeploy of the release that still has the api code plus a new
`MENDER_PAT`.

### Running the sender

- An empty fleet from Mender is pushed as it is. Registration then fails closed
  for every node, because no device is present, and `mender_snapshot_count_drop`
  fires. Look at the Mender account before blaming the sender.
- Targets are pushed one after another, and each one that does not answer holds
  the sweep for at least its 10 s timeout. With several dead targets a sweep can
  run past the 30 s timer, and the live targets are pushed later than usual.
- Keep chrony (or another NTP client) running on the central host. A clock more
  than 300 s fast gets every push refused with 422 (`generated_at` in the future),
  and the mirror goes stale. A clock stepped back makes every push a 409 until it
  catches up with the last stored `generated_at`.
- A 403 with `error code: 1010` in the sender's log is Cloudflare's browser
  integrity check, not the server. See "Cloudflare" in
  [`mender-snapshot.md`](mender-snapshot.md).

---

## Registering a node again

A node signs its registration with its device key. The server checks the
signature against the key Mender accepts for the node at that moment, and stores
that key's fingerprint with the node. Once a node has registered with a
signature, an unsigned registration for it is refused. With
`NODE_REGISTER_PROOF_REQUIRED` on, every unsigned registration is refused, new
ids included. A signature that does not verify is always refused, and a valid
one does not replace the approval below.

A new `node_id` registers as usual. One that is already registered, a reflashed
board for example, registers again in two cases:

- It was allowed from the node's page, by its verified owner in the dashboard or
  by an administrator in the admin console. An owner an administrator assigned is
  not a verified one.
- It has no verified owner and nothing has been heard from it (heartbeat, frame
  or registration) for `REREGISTER_QUIET_S` seconds.

Until then the register call gets the same `403` and `Retry-After` as any other
refusal. Nothing about the node changes and its current token keeps working.

An approval works once: the next successful registration uses it up and revokes
the previous token. It expires after `REREGISTER_APPROVAL_TTL_S` seconds.
Allowing again replaces it with a fresh one, and it can be cancelled. An owner's
approval stops counting if the node changes hands. Allow and cancel are logged as
events in the admin console.

An approval given while a signed attempt is held admits only the key that attempt
proved. Any other attempt is still held and the approval stays open. An approval
given beforehand, or after an unsigned attempt, admits the first attempt that may
register. If the node has tried again with another key since the page was loaded,
allowing answers with a message and shows the new attempt: look, and press again.

Held attempts count against the registration limit of 5 an hour and 20 a day per
`node_id`. Allowing a node gives it that allowance back, so a board that kept
retrying gets in at its next attempt the approval admits, within about 6
minutes. An owner who expects to reflash a node can also allow it beforehand.

The node's page and the admin console show the time of the held attempt, and
whether it proved the earlier key, a new one (as after a reflash) or none (as
with older node software). A signed attempt stays shown when an unsigned one
follows it, but only while its key is the one Mender accepts; a later signed one
replaces it.

The page also says when the open approval is for an earlier attempt than the one
shown; allowing again covers the shown one. It says too when the node has to
prove its key first, which takes updating its software to a release that signs.

A held attempt also mails the node's verified owner a link to the node's page, at
most once per node every 6 hours, but only when an approval could let that
attempt in. An unsigned attempt refused for want of a signature mails nobody.

The `registration_held` alert fires on a held attempt, and again when the node
does register, saying whether that was by owner approval, admin approval or
quiet. For an unsigned attempt refused for want of a signature its text says
`asked to register again without proving its key; held`. The alert cooldown is
per type, not per node, so not every attempt reaches the channel. An unsigned
attempt for a new id, with the requirement on, leaves only the log line, and so
does a signature that does not verify.

These settings go in `backend/.env`; `docker compose up -d server` applies a
change, `docker compose restart` does not:

| Setting | Default | Allowed |
|---|---|---|
| `REREGISTER_QUIET_S` | 7200 (2 hours) | 0 to 8640000000 (100000 days) |
| `REREGISTER_APPROVAL_TTL_S` | 86400 (24 hours) | 60 to 8640000000 (100000 days) |
| `NODE_REGISTER_PROOF_REQUIRED` | false | true or false |
| `NODE_REGISTER_PROOF_WINDOW_S` | 600 (10 minutes) | 60 to 86400 |

The last is how far a signature's time may be from the server's clock. An invalid
value logs a warning and the default is used.

### Requiring signed registrations

1. Deploy the server with `NODE_REGISTER_PROOF_REQUIRED` off. Nodes that do not
   sign register as before.
2. Release the `retina-telemetry` that signs in a `retina-node` stack release.
3. Wait until every node runs that release or a later one. The heartbeat's
   `versions.retina_node`, listed by `adm /api/admin/node-reports`, stays empty:
   a node has nowhere to read it from. Ask Mender, where a device's inventory
   has it as `data-docker.mender-docker-compose.retina-node.version`. In
   node-infra, `mender-auto-accept/rollout_report.py --retina-node <release>`
   prints it as `stack=` for each accepted node (one page, at most 100 devices).
   Go by that column: the verdict also weighs the OS, and does not compare a
   `-dev` build with the release.
4. Set `NODE_REGISTER_PROOF_REQUIRED=true` and `docker compose up -d server`.

From then on a node on older software cannot register at all, neither new nor
again, while its present token keeps working. Setting it to `false` again is the
way back, though a node that has already signed goes on needing a signature.

### Why a node's registration is refused

A refusal over the signature is logged with its reason:

```bash
docker compose logs server | grep 'registration of .* refused'
```

| Reason in the line | What it means | What to do |
|---|---|---|
| `not signed, and a signature is required` | No signature, from a node that has signed before or with the requirement on | Update the node's stack release. On a release that signs, the node could not use its device key: `errors` in its `/data/retina-telemetry/status.json` says why |
| `Retina-Node-Timestamp is more than <n> s from the server's clock` | The node's clock is off | Nothing: the node corrects it at its next attempt. If many nodes keep getting this, check the server's clock |
| `the signature does not verify with the key held for the node` | The node signed with another key than the one the server holds, or the request changed on the way | In Mender, the node's accepted key must be the one the board has now; after a reflash the new one has to be accepted. In `mirror` mode a new acceptance takes up to one push to arrive |
| `no key is held for the node`, `the key held for the node cannot be read`, `the key held for the node is of a type or size that is not supported` | The accepted key is missing or unusable | Look at the node's accepted key in Mender, and in `mirror` mode at what the mirror holds (see "Mender mirror"). Ed25519, ECDSA P-256 and RSA of 2048 to 4096 bits work |
| `... headers instead of one`, `... is empty or too long`, `... is not 1 to 12 digits`, `... is of an unknown version`, `... is not base64` | A signature header is malformed or missing its pair | Look for a fault in the node's software, or something on the way that changes headers. An unknown version can mean the node is newer than the server |

A refusal with no such line has another cause, for example a device Mender has
not accepted, the registration limit or a held attempt. Refused attempts count
against that limit, so a node whose cause is fixed can take a while to get in.

An approval does not let in a node whose signed attempt is held and that has
since gone back to software that does not sign, with the same key: the approval
is tied to that key. No line is logged for it. The node registers once it runs a
release that signs.

---

## Desktop nodes

A desktop node is a computer running the RETINA Node app, linked to its owner's
account with a code typed on the site's `/link` page. Its id starts with `dsk`.
The server mints it, and Mender plays no part. Its operations are under
`/v1/nodes/link` in the
[node API contract](../contracts/nodes-v1.openapi.yaml).

### Switching linking on

Linking is off unless `DESKTOP_LINKING_ENABLED` is exactly `1`.
`docker-compose.yml` passes it to the server from the repo-root `.env`, so change
`DESKTOP_LINKING_ENABLED=0` to `1` in that environment's
`deploy/env.<environment>.example`, which the deploy installs as `.env`. A value
put in `.env` by hand lasts until the next deploy, and a line in `backend/.env`
changes nothing. `HOST_APP` must be set too, as the overlays set it: the address
of the code's page is built from it, and without it asking for a code answers
503.

Once deployed, computers can ask for codes, signed-in owners have the `/link`
page, and `/api/auth/me` says `"desktop_linking_enabled": true`. From outside,
with `API_HOST` as for `tst`:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -A 'Mozilla/5.0' -X POST "https://${API_HOST}/v1/nodes/link"
# 404 while linking is off, 400 once it is on
```

### While it is on

- A code is good for 15 minutes. Once the owner confirms it, the computer has 24
  hours to finish its setup and register.
- An account can have 10 desktops, counting confirmed ones that have not
  registered yet.
- One source (an IPv4 address, or an IPv6 /64) may ask for 20 codes an hour and
  have 5 waiting. An IPv6 /48 has four times a single source's calls (80 codes
  an hour) and can have 20 waiting. With 10,000 waiting on the whole server, the
  answer asks to come back in 30 seconds.
  Wrong codes on the site are limited to 10 per account and 30 per source in 15
  minutes.
- A new desktop is on probation: its data reaches its own analytics and tracker,
  not the solve, the archive or the public map. An administrator approves it in
  the Desktops card on the admin Nodes page, once it has sent both its receiver
  and its transmitter position.
- It goes back to probation when it is linked again, to the same computer or
  another, when two computers ran as this node (see "What the computer is told"),
  and when the receiver or transmitter moves more than 150 m
  (`NODE_FUZZ_SITE_KM`) from where that probation began, the transmitter's
  callsign changes, or a position is taken away. A retune or a small correction
  does none of this.

### Switching linking off

Put the line in `deploy/env.<environment>.example` back to
`DESKTOP_LINKING_ENABLED=0` and deploy. No new computer can be linked, no
unlinked one can be linked back, and one confirmed but not yet registered cannot
finish. Desktops already linked go on sending, their owners can unlink them, and
administrators can still approve them or return them to probation.

`DESKTOP_PROBATION_ENABLED=0` in `backend/.env` is a different switch: it lifts
probation from every desktop, approved or not. Don't set it in production.

### Blocking a desktop

The console has no button for it, so change the node's status in the registry.
Define `node_status` once per shell, in `/opt/retina-server`:

```bash
node_status() { docker compose exec -T server python3 - "$@" <<'PY'
import sqlite3, sys
db = sqlite3.connect("/app/backend/data/users.db")
with db:
    for node_id in sys.argv[2:]:
        done = db.execute("UPDATE nodes SET status = ? WHERE node_id = ?", (sys.argv[1], node_id)).rowcount
        print(node_id, sys.argv[1] if done else "not found")
PY
}
node_status blocked <node_id>
```

A blocked node's frames are dropped from the next one on, and the node is told to
pause. `docker compose restart server` also takes it off the map. It stays
blocked if its owner unlinks it, it cannot be linked back, and the same account
cannot link its computer again. `node_status active <node_id>` lifts the block;
use `retired` instead if its owner has unlinked it.

### Rolling back past desktop nodes

An image from before migration `0039` does not know `dsk` ids and has no
probation for them, so what a desktop sends would reach the solve, the archive
and the public map. The migration is additive, so `rollback.sh` reports the
database as safe. Before rolling back to such an image, or reverting to it on
`main`, block every desktop that has not been approved, with `node_status` from
above:

```bash
ids=$(docker compose exec -T server python3 -c "import sqlite3; print(*(r[0] for r in sqlite3.connect('/app/backend/data/users.db').execute(\"SELECT n.node_id FROM nodes n JOIN desktops d USING (node_id) WHERE n.status = 'active' AND d.trust_state != 'graduated'\")))")
echo $ids          # keep this list
node_status blocked $ids
```

The older image drops a blocked node's frames too. After an automatic rollback,
run this straight away and then `docker compose restart server`. Once rolled
forward again, `node_status active` with the list undoes it. Approved desktops
go on as before, except that on the older image a move no longer sends one back
to probation.

### What the computer is told

| Answer | What it means |
|---|---|
| 403 `wrong_machine` | The node's files are on another computer than the one they were linked on: a copy, a clone or a reinstalled system. Nothing is sent from there, and the original is not affected. The owner links this computer, as a new node or in place of the old one. |
| 403 `link_invalid` | The confirmation no longer holds: it is over 24 hours old or already used, or the account or the chosen node has changed or been blocked since. The owner gets a new code. |
| 403 `desktop_limit` | The account has 10 desktops already. The owner unlinks one, and the computer gets in by itself: it tries again every five minutes. |

A computer copied after it was linked, such as a cloned virtual machine, runs as
the same node as the original. Once both have been running for a few minutes, the
server stops them both: each gets a 401 and has to be linked again, and the node's
history says "Two computers ran as this node, both were stopped". The node
stays its owner's, with its name and history. On the `/link` page the owner links
one of the computers as this node and, if the other should run too, that one as a
new node.

---

## Alert reference

Alerts fire via webhook (`ALERT_WEBHOOK_URL`) with a per-alert-type cooldown of
`ALERT_COOLDOWN_S`, which every deployed environment currently holds at an hour.
`docs/alerting.md` has the full settings table and says which of them come from
the compose overlay and which from the host. All alert types are listed here with
their trigger condition and response steps.

### Restoring the alert destination

`ALERT_WEBHOOK_URL` and `ALERT_WEBHOOK_AUTH` are the only alerting settings not
in the compose overlays: one names a chat channel, the other is a credential, and
this repo is public. They live in the host's `backend/.env`, which is gitignored,
so a fresh box or a restored one starts without them. A `RETINA_ENV=production`
stack refuses to boot in that state (`deploy/start.sh`); staging and test come up
with a warning in the logs and alert nobody.

To restore, on the host:

```bash
# ALERT_WEBHOOK_URL takes the ClickUp chat message endpoint:
#   https://api.clickup.com/api/v3/workspaces/<workspace_id>/chat/channels/<channel_id>/messages
# Read both ids out of the channel's own URL in the ClickUp UI, which reads
#   https://app.clickup.com/<workspace_id>/chat/r/<channel_id>
# One channel per environment, by name: `Alerts` for production,
# `Server Alerts (Staging)` for staging, `Server Alerts (Test)` for test.
#
# ALERT_WEBHOOK_AUTH is a ClickUp personal token (`pk_…`), sent verbatim with no
# "Bearer " prefix; adding one produces a 401.
vi /opt/retina-server/backend/.env
docker compose up -d server
```

Confirm it took. On production the boot is itself the proof, since the guard
refuses to start without both. Anywhere, ask the container what it holds without
printing either value:

```bash
docker exec retina-<prod|staging|test>-server sh -c 'echo "url=${ALERT_WEBHOOK_URL:+set} auth=${ALERT_WEBHOOK_AUTH:+set}"'
```

Two warnings are the other signal. `deploy/start.sh` logs `ALERT_WEBHOOK_URL is
not set` on a staging or test box with no destination, and `services/alerting.py`
warns when the format is `clickup_chat` and the token is absent, which is the
case where the URL took and every alert 401s regardless.

`log_destination()` also logs an `Alerting enabled` line at INFO. It shows in
`docker compose logs server` as a second signal that a destination is set.

---

### `mender_unreachable`

**Trigger:** Registration could not get an answer about a device from its
Mender source, so the node is refused. The message carries the reason. Nodes
already registered keep streaming.

| Reason in the message | Cause |
|---|---|
| `mirror stale (no snapshot yet)` | `mirror` mode and no snapshot has ever arrived |
| `mirror stale (last snapshot 412 s ago, limit 300 s)` | Pushes stopped; the age is the time since the last accepted push |
| `mirror stale (last snapshot is 95 s in the future, the server clock went back)` | The last push is stamped more than 30 s ahead of this server's clock, which stepped back since. Fix the clock; the next accepted push clears it |
| `mirror stale (MENDER_MIRROR_MAX_AGE_S='five minutes' is not a number)` | `MENDER_MIRROR_MAX_AGE_S` is not a positive number of seconds. Registration refuses rather than fall back to 300 s. Fix it in `backend/.env` |
| `mirror unreadable: <driver message>` | The mirror table could not be read, for example the migration has not run. The message is the database driver's |
| `unknown MENDER_SOURCE 'x'` | The value is not `api`, `shadow` or `mirror` |
| a Mender HTTP error or timeout | `api` or `shadow`: Mender is down, or `MENDER_PAT` is wrong, expired or revoked |

**Check, mirror stale:** the sender runs on the central host, not on a droplet.
On that host:
```bash
systemctl list-timers mender-auto-accept.timer
systemctl status mender-auto-accept.service
journalctl -u mender-auto-accept.service --since '10 min ago'
```
No recent runs means the timer is stopped: `systemctl enable --now
mender-auto-accept.timer`. Runs with a failing push show the status: 401 is a
token that does not match the server's `MENDER_SYNC_TOKEN`, 404 a server with
no usable token, 413 a fleet over 2 MiB, 422 a body whose envelope the server
refused (the central host's clock more than 300 s ahead of the server gives this
too), 403 with error 1010 Cloudflare's browser integrity check, a connection
error a route or network problem. A bad single device does not give 422: it is
counted as `rejected` in the 200 reply. If Mender itself cannot be read, the
sender pushes nothing and the mirror goes stale. If the host is fine, check the server end:
```bash
docker compose logs server | grep -i mender | tail -20
```
Registration recovers on the next accepted push, within 30 s. `GET
/api/admin/fleet` gives the same reason, as `mirror.stale_reason`.

**Check, unknown value:** fix `MENDER_SOURCE` in `backend/.env` and run
`docker compose up -d server`.

---

### `mender_token_rejected`

**Trigger:** The scheduled token check
(`services/tasks/mender_token_check.py`, every
`MENDER_TOKEN_CHECK_INTERVAL_S`, default 900 s) got a 401 or 403 from Mender
for `MENDER_PAT`. Only runs on production (staging and test set the interval
to 0) and in `api` and `shadow` mode. Every registration is
refused with `mender_unreachable` until it is fixed; nodes already registered
keep streaming.

A token that has not expired is refused when it was deleted, or when the Mender
user who made it was removed from the tenant, which revokes every token that
user made. Mender's user list shows whether the user named by the token's `sub`
claim still exists. To fix it, make a new token in hosted Mender (Settings,
Personal access tokens) as a user who will stay, put it in `backend/.env` as
`MENDER_PAT`, keep the file at mode 0600, and recreate the server:
```bash
docker compose up -d server
# 200 means Mender accepts the new token
docker compose exec -w /app/backend server python -c "import asyncio; from services import mender; print(asyncio.run(mender.token_status()))"
```
The restart forgets the alert, so no `resolved:` follows a fix; the alert just
stops.

---

### `mender_token_expiring`

**Trigger:** The same check found `MENDER_PAT`'s own `exp` claim less than 14
days away, or past. The message gives the date. Replace the token as for
`mender_token_rejected` before then.

---

### `mender_snapshot_source_changed`

**Trigger:** An accepted push carried a `source` different from the stored one.
Sent after the snapshot was applied.

Normally the sender is the same host every time, so this is either a
deliberate change (a new central host, a renamed sender) or someone else holding
the sync token. Treat it as a leak until shown otherwise:
```bash
# Compare the mirror with hosted Mender (devices, statuses, node ids)
adm /api/admin/fleet | head -c 2000
```
If the change was not yours, rotate `MENDER_SYNC_TOKEN` on the server and on the
auto-accept host (steps in [`mender-snapshot.md`](mender-snapshot.md)). The next
real push replaces a forged snapshot, unless the forged one was stamped up to
300 s ahead, in which case real pushes answer 409 until their clock passes it.

---

### `mender_snapshot_count_drop`

**Trigger:** An accepted push lists more than 20% fewer devices than the
previous one. Sent after the snapshot was applied.

A bulk decommission in Mender does this once, and the new count becomes the
baseline. Otherwise treat it as a leak, and do the same as for
`mender_snapshot_source_changed`: compare with hosted Mender, then rotate the
token on both ends. While the mirror holds a forged short list, the missing
devices are `present=false` and cannot register; the next real push restores
them.

---

### `server_start`

**Trigger:** Server process started (fires every restart/rebuild).  
**Meta:** `{"restored": true/false}`

`restored: false` means the snapshot was missing or corrupt — the server came up with empty trust scores and no prior node history. Nodes will reconnect and trust will rebuild over the next few hours. Not an emergency unless it happens repeatedly (indicates snapshot save is broken).

**Check:** Was this restart expected (deploy) or spontaneous (crash)?
```bash
docker compose logs --tail=50 | grep -E "ERROR|CRITICAL|Traceback"
```
If spontaneous and no crash in logs, check the host OOM killer:
```bash
dmesg | grep -i "killed process" | tail -5
```

---

### Health alerts (per-condition)

The `health_monitor` task evaluates the health checks every ~30s and fires a
**separate alert per failing condition** (the sub-checks listed below), each with
its own dedup/cooldown and a `severity` (`critical`/`warning`) in the alert meta.
When a condition clears, a one-off `resolved:<type>` alert is sent. This runs on
the server's own schedule, independent of who polls `/api/health` — see
[`alerting.md`](alerting.md).

`/api/health` itself stays **200** (liveness, used by the Docker healthcheck);
`/api/health?strict=1` returns **503** when degraded (readiness; the outside-in
probes use the plain form, see `claude-shared/docs/runbooks/uptime-monitoring.md`).
Details are never exposed on the endpoint — read them from logs:

```bash
docker compose logs --tail=200 | grep "Health check degraded"
adm /api/admin/metrics | python3 -m json.tool
```

---

### `config_degraded` — retired

This alert no longer exists. It fired when the monolith's `tower_config.json`
could not be read, parsed or validated, so the process was running on something
other than the file on disk. The monolith's tower stack (the ranking engine, the
config file and both endpoints that wrote it) was deleted once nginx began
proxying the whole tower stack to **tower-finder-service**, so there is nothing
left here to degrade.

Tower ranking config now lives in tower-finder-service — its own repo, its own
container, its own volume — and is read and written through that service:

```bash
# read (any vhost that answers /api/, all of which proxy this route)
curl -s https://towers.retina.fm/api/config

# write — bearer token, not an admin session
curl -s -X PUT https://towers.retina.fm/api/config \
     -H "Authorization: Bearer $TOWER_FINDER_ADMIN_TOKEN" \
     -H 'Content-Type: application/json' --data @tower_config.json
```

If a bad config reaches that service, it is that service's health surface and
runbook that report it, not retina's. `api.retina.fm` has no `/api/config`
location and no longer falls through to an app handler, so `/api/config` there
is a **404** by design — use a tower vhost.

`GET /api/admin/config/towers` still exists and is unrelated to the ranking
config: it is a live view, built from what the connected nodes report, of the
transmitters actually being used as illuminators. Its file-overlay branch and its
`PUT` went with the tower stack.

---

### `frame_queue_saturated` (sub-check of `health_degraded`)

**Trigger:** `frame_queue` depth > 90% of max (default max: 10 000).  
**What it means:** Frame processor workers can't keep up with incoming frames from TCP nodes. New frames will start being dropped.

**Check load:**
```bash
top -bn1 | head -8
```

**Common causes:**
1. Too many nodes sending frames too fast — check `FRAME_WORKERS` env var (default 4, production uses 8)
2. Scipy/numpy solver is blocking frame workers — check `solver_queue_depth` in metrics; if solver queue is also backed up, the bottleneck is there
3. Host CPU pinned — look at load average in metrics

**Mitigation:**
- Short-term: `docker compose restart` to drain queues and reconnect nodes at staggered intervals
- If persistent: increase `FRAME_WORKERS` in `.env` and rebuild

---

### `stale_task` (sub-check of `health_degraded`)

**Trigger:** A background task hasn't reported success within its expected interval.

The health check only monitors these three tasks (defined in `_CRITICAL_TASKS` in `services/health.py`):

| Task | Expected interval | Stale after |
|---|---|---|
| `frame_processor` | ~10 s | 20 s |
| `aircraft_flush` | ~5 s | 15 s |
| `analytics_refresh` | 30 s | 120 s |

`solver` updates `task_last_success` but is **not** checked by `/api/health`: its alerts fire via separate mechanisms (`solver_latency_high`, `solver_queue_drops`).

**Check logs for exceptions in the named task:**
```bash
docker compose logs --tail=500 | grep -i "error\|exception\|traceback" | tail -20
```

`frame_processor` stale is the most serious — it means detection frames are piling up unprocessed or the loop crashed. If the loop crashed, the container needs a restart; an exited background task does not restart itself.

`analytics_refresh` reports its cycle's cost on success only, so a steady stream of these means the work is running rather than merely being attempted:

```bash
docker compose logs --tail=500 server | grep "Analytics refresh completed"
```

It paces fixed-rate against `ANALYTICS_REFRESH_INTERVAL_S`, so durations should sit well below it. A duration at or over the interval means the cycle has become the period, and the node cache stops keeping up with registrations; `e2e/specs/nodes.spec.ts` starts failing its cache wait shortly after.

### Checking a node's configured geometry

After a node's geometry changes, confirm it registered and is solving sensibly:

```bash
tst /api/radar/nodes | jq '.nodes | keys'
```

```bash
NODE_REF=nde0123abcdef; tst "/api/test/node/$NODE_REF/verification" | jq '{n_tracks, n_matched, position}'
```

Public routes address a node by its `node_ref`, which is the key the first command prints; the private `node_id` does not resolve on them.

A node missing from the first list has not registered, or has no active configuration. An invalid one is refused at the config PUT with a 4xx naming the offending field (`services/node_config.py`), so it never reaches this list to be missing from.

Bad geometry passes validation, and `position.median_km` will *not* reliably catch it: that figure is dominated by the single-node solver's own ~25–35 km uncertainty. A deliberate 20 km TX error moved it by about 5 km, inside the run-to-run spread.

What does catch it is the delay residual: compare the node's published `adsb[].expected_delay` with the bistatic delay computed from the configured geometry, which agrees to tens of metres when the config is right and to tens of kilometres under a 20 km TX error. This needs a node that publishes that array. A v1 node sends `adsb_hex` alone, so it has no equivalent check yet (86cb7fdhg).

---

### `coverage_rebuild_backlog` (sub-check of `health_degraded`)

**Trigger:** An overlap-grid rebuild has waited in the `coverage_constraints`
queue longer than `COVERAGE_BACKLOG_MAX_WAIT_S` (default 1200 s). The message
carries both the queue depth and the oldest wait.

**What it means:** The rebuild is budgeted at 3 nodes per 30 s cycle
(`_COVERAGE_MAX_NODES_PER_CYCLE` / `COVERAGE_REFRESH_INTERVAL_S` in
`services/tasks/analytics_refresh.py`) and drained FIFO, so this is the budget
being too small for the rate at which the fleet's coverage moves: the front of
the queue is waiting longer and longer, and the association constraints the
grids encode are drifting away from the coverage they follow.

The depth on its own is **not** the signal. With moving aircraft every node
re-trips regularly, so a 60-node fleet holds a steady `coverage_rebuild_backlog`
of ~15 in `/api/admin/metrics` with `coverage_rebuild_oldest_wait_s` of a few
cycles — that is the budget working. Judge it by the wait.

**Expected after a deploy:** a fresh process has no digests, so its first scan
queues every node with a polygon and works them off at the budget rate:
`ceil(nodes / 3)` cycles of 30 s, ~10 min for 60 nodes, during which the depth
reads as the whole fleet and the oldest wait climbs to about that. The default
ceiling covers a fleet of ~120 before the warm-up alone would trip it; raise
`COVERAGE_BACKLOG_MAX_WAIT_S` for a larger one.

**Check:**
```bash
adm /api/admin/metrics | python3 -c \
  "import sys,json; s=json.load(sys.stdin); print('backlog:', s['coverage_rebuild_backlog'], 'oldest_wait_s:', s['coverage_rebuild_oldest_wait_s'], 'rebuild_nodes:', s['coverage_rebuild_nodes'])"
```

A wait that keeps climbing cycle over cycle with `rebuild_nodes` still moving is
the budget shortfall this is for: raise `_COVERAGE_MAX_NODES_PER_CYCLE` (each
node is a full neighbour-set rebuild, ~0.6 s on the 52-node test fleet). A wait
climbing with `rebuild_nodes` frozen is the task itself stuck — check
`task_health.error_counts.coverage_constraints` and the logs for
"Coverage constraint refresh failed".

---

### `solver_queue_drops`

**Trigger:** The stdlib Queue between frame workers and solver threads is full (max 200) and a candidate was dropped within the last `SOLVER_QUEUE_DROP_WINDOW_S` (default 300 s). The message names the drops inside the window and the lifetime total, e.g. `Solver dropped 1 job(s) in the last 5 min (lifetime 1)`.

**What it means:** Solver threads are slower than frame workers produce multinode candidates. Drops mean some legitimate aircraft positions will never be computed for those frames.

The check is about *now*: it clears on its own once the window has passed without another drop, so a short stall costs one fire-and-resolve pair rather than a "degraded" that lasts until the next deploy. `solver_queue_drops` in `/api/admin/metrics` stays cumulative for the process lifetime; a lifetime count with the check clear is history, not a live problem. Sustained pressure shows up as `solver_queue_high` and `solver_latency_high` below.

**Check:**
```bash
adm /api/admin/metrics | python3 -c \
  "import sys,json; m=json.load(sys.stdin); print('queue_pct:', m['solver_queue_pct'], 'drops:', m['solver_queue_drops'], 'avg_latency:', m['solver_avg_latency_s'])"
```

**Common causes and fixes:**
1. Node count too high for 2 solver workers — try `SOLVER_WORKERS=4` in `.env`
2. Solver itself slow (bad aircraft geometry, many 3+ node candidates) — check `solver_avg_latency_s` in metrics; if >5 s something is wrong with solver inputs
3. `grid_step_km` misconfiguration producing excessive candidates — check `InterNodeAssociator` config in `state.py` (must be `3.0`, not `30.0`)

> **Known issue from past**: `grid_step_km=30.0` (default was wrong) caused zero multinode associations. Fixed to `3.0`. If multinode_tracks suddenly drops to 0, check this first.

---

### `solver_latency_high`

**Trigger:** End-to-end time from frame enqueue to solver completion > 30 s.  
**What it means:** The solver pipeline is severely backed up. The 30 s threshold means the queue is likely saturated and candidates are waiting minutes before being solved.

Same diagnosis as `solver_queue_drops` above, plus one check of its own. Read
`solver_resolve_skips` next to `solver_stale_drops` in `/api/admin/metrics`.
Association is rate-limited per *node*, so every node that can see an aircraft
emits its own candidate for it and most arrivals are copies of a solve already
done; `solver_resolve_skips` counts the copies recognised as such and dropped
without solving.

- Skips high, `solver_stale_drops` near zero — the suppression is doing its job
  and the latency is transient.
- Both high — the *distinct* candidates still outrun the workers. That is a real
  capacity shortfall, not duplication; go back to the causes above.
- Skips at zero with a deep queue — the candidates carry no track provenance
  (`track_ids`), so there is nothing to suppress on. Check that the track-level
  association path is the one running.

`SOLVER_RESOLVE_INTERVAL_S` (default 12 s) is the window an aircraft is not
re-solved in. Raising it trades map refresh rate for solver headroom — do not go
past the `multinode_tracks` expiry (`MN_DARK_EXPIRY_S`, 30 s, for `mn-dark-*`
entries; 60 s for `mn-adsb-*` ones), or tracks will lapse between solves. `0`
turns the suppression off.

---

### `solver_queue_high` (sub-check of `health_degraded`)

**Trigger:** Solver queue > 50% full (>100 of 200 slots). Early warning before drops start.

No immediate action required. Watch `solver_queue_pct` over the next few minutes in metrics. If it keeps climbing, treat as `solver_queue_drops`.

---

### `node_dropout`

**Trigger:** Active connected nodes < 80% of peak since startup (and peak > 10).  
**What it means:** A significant fraction of the fleet went offline unexpectedly.

**Check which nodes are gone:** the payload is `{"nodes": {node_ref: {…}}, …}`,
so the identity is the key and a disconnected node is named by its ref.
```bash
tst /api/radar/nodes | python3 -c \
  "import sys,json; nodes=json.load(sys.stdin)['nodes']; [print(r, n['status']) for r, n in nodes.items() if n['status']=='disconnected']"
```

**Common causes:**
1. Server restart — nodes will reconnect within their retry interval. If `restored: false` in the `server_start` alert, expect a full reconnect cycle.
2. Network issue at node site — check if a geographic cluster of nodes dropped (all from one ISP/location)
3. Port 3012 unreachable — check firewall: `ufw status` on server, or DigitalOcean firewall rules
4. Node-side crash — contact node operator

**After a docker rebuild:** the fleet loses its connections and reconnects by itself within a minute (retina-simulation's reconnect loop). If it does not, bounce it as in the fleet simulator section below.

---

### `no_active_tracks`

**Trigger:** `frames_processed > 500` AND `len(adsb_aircraft) == 0` AND `len(multinode_tracks) == 0`.  
**What it means:** Pipeline is running (frames processed) but producing nothing. Either ADS-B feed is down or the tracker is broken.

**Check ADS-B feed:**
```bash
tst /api/radar/data/aircraft.json | python3 -c \
  "import sys,json; d=json.load(sys.stdin); print(len(d.get('aircraft',[])), 'aircraft')"
```

If 0 aircraft: check `adsb_truth_fetcher` task in metrics (`task_last_success.adsb_truth_fetcher`). The external ADS-B source (`adsb.lol` or similar) may be down.

If the logs carry `ADS-B region cap`: the fleet is spread across more query regions than `ADSB_MAX_REGIONS_PER_CYCLE` allows, and the named regions went unqueried, so their nodes have no external truth this cycle. The line lists what was dropped and how many nodes each held. The remedy is raising the cap (and checking the providers tolerate the extra requests), not removing nodes: the cap bounds request count, so shedding a node only helps if it happened to be the last one in its region.

If the logs carry `configure a detection range past the ... query margin`: a node's `max_range_km` reaches further than the padding every query region carries (`ADSB_NODE_RANGE_MARGIN_KM`), so aircraft in the outer part of that node's coverage are never asked for and its detections there cross-validate against nothing. The line names the largest configured range and the margin. Either correct the node's config, if the range is not real, or raise the margin, which widens every box and so raises the OpenSky credits each cycle costs.

An outage empties `external_adsb_cache` rather than freezing it: entries are dropped once they pass `EXTERNAL_ADSB_MAX_AGE_S` from their own capture time, so an empty cache means the feed has been unreachable for longer than that, not that a poll happened to fail. `external_adsb_cached` in `/api/radar/*` reports the current count.

A rising `adsb_capture_ts_fallback` (in `server_health`, `/api/test/dashboard`) is a node-clock problem, not a feed problem: some node's frames carry no timestamp, or one more than `ADSB_CAPTURE_MAX_SKEW_S` from server time, so its ADS-B positions are being aged against our clock instead of its own.

If aircraft exist but `multinode_tracks == 0`: check node count — multinode tracks require at least 2 active nodes with overlapping coverage.

---

### `anomaly_flood`

**Trigger:** More than 50% of tracked aircraft have active anomalies.  
**What it means:** The tracker (retina-tracker) is misfiring — likely a GNN misassociation cascade where track swaps create spurious altitude/speed anomalies. Real anomalies are buried in noise.

**Past incident:** This was the first bug we investigated. Root cause was dense simulation causing single-frame hex mismatches. Fix was in retina-tracker: debouncing `identity_swap` to 2 consecutive frames and adding hex guards on `altitude_jump`.

**Check current anomaly state:**
```bash
tst /api/test/dashboard | python3 -c \
  "import sys,json; d=json.load(sys.stdin); p=d['pipeline']; print('aircraft:', p['aircraft_on_map'], 'anomalies:', p.get('anomaly_count', '?'))"
```

**Immediate mitigation:** None without code change. If tracker library was recently updated, rollback:
```bash
# On server: the image builds the tracker from the submodule checkout, so the
# pointer is the deployed version.
cd /opt/retina-server && git submodule status libs/retina-tracker
git log -3 --format='%h %ad %s' --date=short -- libs/retina-tracker  # when it last moved
```

---

### `frame_starvation:<node_id>`

**Trigger:** A real node that is online (heard from within the offline threshold) has filed fewer than a frame a minute across `FRAME_STARVATION_S`, capped at 15 (15 frames in the default 15 min). A node is judged only once the server has seen it online for a whole window, so a deploy, a new registration or a return from offline never fires it at once. A working node files one or two a second; a board that cannot reach its own radar still slips out the odd frame, which is why the line is not zero. One alert per node.  
**What it means:** The node's heartbeat is arriving but its radar is not producing, so every other surface shows it as healthy. A quiet sky is not the cause: blah2 emits a frame per CPI with or without aircraft.

**Read what the node says about itself:** the alert quotes its last reported `state` and how long it has held it. For its health and recent errors, open `/api/admin/node-reports` at `admin.retina.fm` in a signed-in browser (there is no shell route to `/api/admin/*`).

**Common causes, from the node's own report:**
1. `starting` for a long time: blah2 never came up, or setup was never finished on the board.
2. `stalled` or `error`: blah2 was running and stopped. A board left in retina-gui's spectrum mode reads this way.
3. `streaming` while its errors say `detection poll failed` against `127.0.0.1:3000`: the node cannot reach its own blah2 API, so it has next to nothing to send. The state is wrong and the errors are right; read both.
4. `streaming` with clean errors and still no frames: the node believes it is sending. Suspect the network path, then the server's refusals (`frames_dropped`).

The fix is on the board, so the owner is usually the one to act. `resolved:frame_starvation:<node_id>` follows once frames arrive at the rate again.

---

### `solver_accuracy_degraded`

**Trigger:** Mean haversine error between solver output and ADS-B ground truth > 10 km (requires >20 samples).  
**What it means:** The LM solver is producing positions that don't match ADS-B. Either the geometry is bad (node configs wrong) or there's a systematic solver issue.

Check `/api/radar/analytics` for per-node data. If specific nodes have bad calibration points it'll skew the solver inputs.

> **Known cause:** `grid_step_km=30.0` produced zero valid associations (multinode_tracks=0) so no accuracy samples accumulated. If accuracy is 0 samples, that's the issue.

> **Known cause:** Kalman filter `dt` mismatch — if simulated nodes use 40 s frame intervals but the tracker was built with dt=0.5, the prediction barely moves state and Mahalanobis gate rejects all associations. Check retina-tracker version.

---

### `high_miss_rate`

**Trigger:** Average per-node miss rate above `HIGH_MISS_RATE_THRESHOLD` (default 0.98) across nodes that have aircraft in range.  
**What it means:** The network is seeing almost nothing. This is a tripwire, not a measure of how well the fleet is doing.

**Read the number correctly before acting on it.** The miss rate counts ADS-B
aircraft inside a node's *theoretical* beam wedge that its tracker did not
detect, and for passive bistatic radar that wedge is a much larger set than
what is physically detectable: low RCS, poor bistatic geometry, terrain and
receiver sensitivity all put aircraft in the wedge no node could see. A high
reading is the normal operating point. Production reports 72-94% when it is
working, so this alert means a reading well outside even that.

**Check per-node miss rates:**
```bash
adm /api/radar/leaderboard | python3 -c \
  "import sys,json; rows=json.load(sys.stdin)['leaderboard']; [print(r['node_ref'], r.get('miss_rate','?')) for r in rows]"
```

**Common causes:**
1. Ingest has stopped — check `stale_task:*` and `no_active_tracks`, which will
   usually be firing alongside if the pipeline is the problem
2. Nodes are connected but not detecting — compare the per-node rates above; a
   fleet-wide 98% is a pipeline or ADS-B problem, one node at 100% is that node
3. Beam config wrong after a config push — a node aimed at empty sky has every
   aircraft in its claimed wedge and none in reality

A reading that sits just above the threshold, rather than near 100%, is more
likely the threshold being wrong than the network being blind: the floor moves
with traffic, time of day and which nodes are up. See `docs/alerting.md`, and
ClickUp 86cb81gkn for replacing the measure with one that tracks a node against
its own history.

---

### `snapshot_corrupt`

**Trigger:** SHA-256 of the on-disk snapshot doesn't match the saved checksum.

**Immediate action:**
```bash
# On server — check if the object store has a snapshot:
cd /opt/retina-server && docker compose exec -w /app/backend server python3 -c "from services import object_store; print(object_store.describe(), object_store.list_keys('snapshots/'))"
```

When the local snapshot is missing or corrupt and a store is configured, the server loads that copy itself on start. With no usable copy it starts with empty state. Trust scores and reputation data need to rebuild from scratch — this takes hours under normal node load. Not a functional outage.

**Investigation:** Check disk health (`df -h`, `dmesg | grep -i error`) and whether a partial write happened during a previous crash.

---

### `object_store_replication_failed`

**Trigger:** Upload of the state snapshot to the object store failed.  
**What it means:** Local snapshot is being saved, but off-server backup is stale. If the droplet is lost, recovery falls back to an older snapshot in the object store.

**Check the object store config** (prints variable names only, never the values):
```bash
grep -oE '^(OBJECT_STORE|R2)_[A-Z_]+=' /opt/retina-server/backend/.env
```
Once any `OBJECT_STORE_*` name is set, the `R2_*` names are ignored. Then run the check script, which prints the provider, region and bucket it resolved and writes, reads, lists, multipart-uploads and deletes test objects under `healthcheck/object-store-check/`:
```bash
cd /opt/retina-server && docker compose exec -w /app/backend server python3 -m scripts.object_store_check
```
It exits 0 only when every step prints PASS; a FAIL line names the step that broke.

Not an emergency. The local snapshot still runs every 60 s. Urgent only if combined with `snapshot_corrupt` (no local backup AND object store backup stale).

---

### `disk_low`

**Trigger:** Free disk space on `coverage_data` partition < 500 MB.  
**What it means:** Archive flush or snapshot save is about to fail. If the disk fills completely, the frame processor will crash on the next archive write and the state snapshot won't save.

**Check current usage:**
```bash
df -h /opt/retina-server/backend/coverage_data && du -sh /opt/retina-server/backend/coverage_data/*
```

**What to clean first:**
1. Old archive files — these are the biggest consumers. The `archive_lifecycle_task` background task should be rotating them, but it may not be running or its retention window may be too long.
2. Log files: container logs are json-file, capped at 50 MB × 5 per service under `/var/lib/docker/containers`; also check `/var/log` on the host.
3. `coverage_data/` subdirectories — each node accumulates coverage map data here.

**If you need space immediately:**
```bash
# Check archive files (oldest first)
find /opt/retina-server/backend/coverage_data -name "*.json.gz" | sort | head -20
```

> **Do not delete the `state_snapshot.json` or `state_snapshot.json.sha256` files** — those are the restore point. Delete archive `.json.gz` files instead.

---

### `memory_high`

**Trigger:** Process RSS > 3 GB, against production's 4G container cap (`docker-compose.prod.yml`). Staging's server is capped at 1600M, so it is OOM-killed before this fires.  
**What it means:** Memory pressure. The OS will start swapping and the OOM killer may fire, which would crash the container without warning.

**Check current memory:**
```bash
cat /proc/$(docker compose -f /opt/retina-server/docker-compose.yml top | grep uvicorn | awk "{print \$1}" | head -1)/status | grep VmRSS
# Simpler:
free -h && top -bn1 | head -10
```

**Common causes:**
1. `track_histories` or `ground_truth_trails` deques not bounded — check constants in `config/constants.py` for `TRACK_HISTORY_MAX` and `GROUND_TRUTH_MAX`.
2. `accuracy_samples` deque — bounded at 5000 entries, shouldn't be a problem.
3. `multinode_tracks` dict — grows unbounded if old entries aren't purged. Check if the analytics refresh task is evicting stale tracks.
4. Memory leak in a dependency (e.g. retina-tracker, scipy) after many thousands of solve calls.

**Immediate mitigation:** `docker compose restart` — restarts the process with fresh memory, state is restored from snapshot within a few seconds.

If memory climbs back over 3 GB within an hour, there is a leak. File an issue with the output of `docker stats` sampled over time.

---

## Common operational tasks

### Deploy a code change
```bash
# Local
git add -A && git commit -m "..." && git push

# Server
cd /opt/retina-server && git pull && docker compose up -d --build

# After ~5 s, verify
curl -sk https://localhost/api/health
```

> **Always `git push` before deploying.** `git pull` on the server does nothing if the commit isn't pushed.

### Compacting days that live only in the object store
The hourly archive lifecycle compacts each complete tracks day, and each ADS-B
snapshot day, into one `compact.parquet` and uploads it (see the tracks and
ADS-B archives in [`architecture.md`](architecture.md)). Days whose raw parts
were already uploaded and deleted locally before that shipped have no compact.
The command below builds one from the object store's copy of each such day. It
works on the tracks store unless given `--store adsb`; run it once for each.

Run it once after deploying compaction on a host whose object store holds
tracks or ADS-B days that are gone from local disk. After that the hourly sweep keeps
up. That includes a raw part flushed late into a day whose compact is kept
only in the object store: the sweep fetches the store's compact and compacts
the part into it. On a fresh host with an empty `coverage_data`, run it with
`--sidecars-only` to restore the missing local `compact.json` files; it
compacts nothing, but like any run it settles a day's upload record first,
which can upload `compact.json`. A day
shows in availability as cold from its local `compact.json`.

From `/opt/retina-server`, dry run first:

```bash
docker compose exec -w /app/backend server python3 -m scripts.compact_offloaded_days --dry-run
docker compose exec -w /app/backend server python3 -m scripts.compact_offloaded_days [--from YYYY-MM-DD] [--to YYYY-MM-DD]
docker compose exec -w /app/backend server python3 -m scripts.compact_offloaded_days --sidecars-only
docker compose exec -w /app/backend server python3 -m scripts.compact_offloaded_days --store adsb --dry-run
```

Each day prints one line: the outcome, then the compact's parts, rows and
bytes. A dry run says `would compact`, `would restore` or `would settle` where
a real run changes something. The last line counts the outcomes.

| Outcome | Meaning |
|---|---|
| `done` | The day's compact already lists every raw part in the store. Nothing is downloaded or uploaded. A local `compact.parquet` is checked first, in a dry run too: a damaged one makes the day `failed`. |
| `restored` | Only the local `compact.json` was missing; it was copied from the store. |
| `compacted` | The compact was built. With no local compact, it was built from the store's raw parts (and its compact, if it has one), uploaded with its `compact.json`, and the local `compact.json` was written; the upload is recorded first, see below. With a local compact that lacked some of the store's raw parts, that compact was checked as for `done`, they were merged in and the local compact replaced; the lifecycle uploads it on its next cycle. |
| `skipped` | The day was left alone, and the line says why: the day is not complete, local raw parts are waiting for the hourly sweep, the store holds no raw part of it, or `--sidecars-only` was given and the day needs compacting. |
| `would settle` | Dry run only. The day has a `compact.pending.json`, the record of an upload that was cut short. A real run settles it first (see below) and then carries on with the day. |
| `failed` | The day was left as it was, and the line says why, for example a download or upload that did not go through, or `changed while compacting, run again`. The other days still run. The lines about a `compact.pending.json`, an unreadable `compact.json` or a damaged local compact are explained below. |

Exit status is 0 when no day failed, 1 when one did or when the store lists
no day under the prefix (an empty store, or a listing that failed), and 2 when
no object store is configured. Run again after a failure: a `done` day costs
nothing, and a run cut short is finished by the next one.

The command never deletes a raw part or any other object in the store, never
deletes a raw part locally, and never uploads a local compact. Locally it
removes only its own temp files and its own upload record. It is safe while the
server runs.
Raw parts are downloaded one day at a time into a temp directory under the
system temp dir (`--work-dir` moves it, but not inside the store's local root), which is
removed afterwards. `--jobs` sets the parallel downloads per day (8).

Before it uploads a compact, the command writes `compact.pending.json` in the
day's local directory (`year=…/month=…/day=…` under `coverage_data/tracks/`,
or `coverage_data/adsb/`). It is the record of an upload: the compact's
manifest with its size and sha256. Only this command writes it, and it is
never uploaded. The command holds the compaction lock from writing the record
to removing it. In between it uploads `compact.parquet`, then `compact.json`,
and writes the local `compact.json`. The hourly sweep and the lifecycle's
deletions wait for the lock meanwhile.

A run that dies, or an upload reported as failed (which may have landed
anyway), leaves the record, and the day prints:

```
failed: could not upload <key>; compact.pending.json stays until the hourly sweep or the next run settles it
```

That needs no action. Reads of the day stay exact while the record stands: the
server reads the compact the store holds if it is the record's or the day's
`compact.json`'s, and the raw parts beside it are those that compact's own
manifest does not list. The next hourly cycle settles the record from what the
store holds:

- the upload landed: the store's `compact.json` is made the record (uploaded
  unless the store already has it), then the local `compact.json` is written
  from it, and the record is removed;
- the upload never landed (the store holds another compact, or none): the
  record is removed and `compact.json` stays as it was;
- the store cannot say (a download or listing failed), or it holds the
  record's compact but refuses that `compact.json`: the record stays until a
  later cycle. A store that keeps refusing writes keeps the record, and the
  log says `... whose compact.json it did not take`; reads stay exact.

Until it is settled the sweep compacts nothing of the day, and availability
does not change. The cycle after it settles compacts the day's late raw parts
into the compact the store holds. On a host whose object store is unconfigured
after a record was left, the record never settles, and the day's late raw parts
stay uncompacted until the store is configured again. A rerun of the command
settles the record before anything else on the day. When the store cannot say
or refuses the `compact.json`, the run prints:

```
failed: compact.pending.json records an upload the store can neither confirm nor rule out (a download or listing failed), or whose compact landed but whose compact.json the store would not take; run again once the store answers
```

The cycle logs each settle as a line starting `compaction:`, and its counts line
(`compaction tracks: {...}`) shows `settled`, `dropped` and `unsettled`. A
`compact.json` restored from the store's copy counts as `repaired`, and so does
one rewritten from a local compact after a crash, once that compact passes the
read-back check a build does (one an earlier release built is checked in its own
schema).

Three cases need the operator. A record that cannot be read ends the day with:

```
failed: <path> <why>; delete it and run this command again for the day
```

Until then the day answers 503 and the sweep leaves it alone. Delete that
`compact.pending.json`, then run the command again for the day (`--from` and
`--to` set to it). A `compact.json` that cannot be read, on a day with no local
compact, ends the day with:

```
failed: <path> <why>; the hourly sweep restores it from the store's copy, then run again
```

The day answers 503 until the hourly sweep restores the file from the store's
copy; run the command again after that. The sweep restores it only if the
store's `compact.json` is a usable manifest of that day. If it is not, the
sweep logs `there is no local compact and the object store has no usable
compact.json; leaving the day alone` and the day stays at 503.

The third is a damaged local compact: its footer reads, but its size is not
the one its `compact.json` gives for the same manifest, and it does not hash to
that sha256. The sweep logs `compaction: <path>/compact.parquet is <n> bytes,
not the <m> of the compact <path>/compact.json describes with the same
manifest: it is damaged; leaving the day alone until it is deleted (the object
store's copy is then read) or restored`, keeps `compact.json`, and counts the
day as an error each sweep. Reads skip what they cannot decode and answer short,
and the lifecycle never uploads it. If `compact.parquet.uploaded` beside it
holds the `sha256` in `compact.json`, delete `compact.parquet` and the day is
read from the store's copy; otherwise restore the file from a backup.

The command finds such a day too. A day whose local compact lists every raw
part is `done`, and one whose local compact lacks some of the store's raw
parts gets them merged in, only after that compact passes: its size and sha256
match its `compact.json` (when that describes the same build) and every page
decodes. Otherwise the day prints
`failed: the local compact.parquet does not match its compact.json (size/sha256); delete it if compact.parquet.uploaded holds the sha256 in compact.json (the store's copy is then read), else restore it from a backup`,
or `... is damaged: <reason>; ...` when a page does not decode, and the run
exits 1. A dry run checks too, so it prints the same `failed` line instead of
`done` or `would compact`. On a day that needs merging, the run after that
delete builds on the store's copy instead and uploads the merged compact.

Two bodies come with a 503 from `/api/data/tracks` and `/api/data/adsb`:

- `The archived day YYYY-MM-DD could not be loaded from cold storage.` The
  day has no local compact and its `compact.json` or record cannot be read; or
  the store lists its compact, or its `compact.json` promises one, and the
  download fails or the file fails its check (remembered for 30 seconds); or a
  record stands on a day with a `compact.json` and the store's compact is
  neither the record's nor the `compact.json`'s. A compact the store lists but
  cannot download is this 503, not an empty answer.
- `The archived day YYYY-MM-DD changed while it was read; try again.` A raw
  part of the day kept vanishing during the read, through 2 re-plans. Repeat
  the request.

Availability counts nothing for a day whose `compact.json` or record cannot be
read.

Three settings in `backend/.env` govern what compaction keeps and caches;
`docker compose up -d server` applies a change:

- `TRACKS_COMPACT_RETENTION_DAYS` (365): how long a compacted day stays on
  local disk after its UTC day ends. It is deleted only once uploaded and when
  the day has no raw part left on disk; its `.uploaded` sentinel stays. 0 keeps
  it forever.
- `TRACKS_COLD_CACHE_MAX_BYTES` (2 GiB): the disk the cache of days fetched
  back from the object store may use. 0 keeps nothing between requests.
- `TRACKS_COLD_MISS_TTL_S` (600): how long a day the object store does not
  have is remembered before it is asked for again. 0 remembers nothing. A
  compact the store lists but cannot download is not a miss; it fails for 30
  seconds.

The ADS-B store has its own three, `ADSB_COMPACT_RETENTION_DAYS` (365),
`ADSB_COLD_CACHE_MAX_BYTES` (1 GiB) and `ADSB_COLD_MISS_TTL_S` (600), with the
same meanings.

### Which connected nodes have no public handle
Every public surface names a node by its `node_ref`, and a node whose registry
row is missing or carries no ref is dropped from all of them rather than
published under its `node_id`. This asks, for each connected non-synthetic
node, whether such a row exists. It is a database question, not an API one:
`/api/radar/nodes` serves only what already resolves, so it can never report
what is missing.

Run it before a deploy that moves a surface into ref space, where the answer
must be "none" or those nodes vanish from the map:
```bash
cd /opt/retina-server && docker compose exec -T server python3 - <<'PY'
import json, os, sqlite3, urllib.request

req = urllib.request.Request(
    "http://localhost:8000/api/radar/nodes",
    headers={"X-API-Key": os.environ.get("RADAR_API_KEY", "")},
)
fleet = json.load(urllib.request.urlopen(req))["nodes"]
# Keyed on node_id on a server that predates the migration and on node_ref
# after it, so `have` holds both columns of every row that carries a ref and a
# listing in either key space is answered against the same set.
ids = {k for k, v in fleet.items() if not v.get("is_synthetic")}
db = sqlite3.connect("file:/app/backend/data/users.db?mode=ro", uri=True)
rows = db.execute("SELECT node_id, node_ref FROM nodes WHERE node_ref IS NOT NULL AND node_ref != ''")
have = {col for row in rows for col in row}
print(f"{len(ids & have)} of {len(ids)} connected real nodes have a node_ref")
print("no handle:", sorted(ids - have) or "none")
PY
```

Anything listed needs a `nodes` row with a ref minted for it before the deploy.

### Restart without deploying
```bash
cd /opt/retina-server && docker compose restart
```

### Recover a dark box
A box that answers nothing after a failed deploy usually still holds a working image.
`docker compose up -d` in `/opt/retina-server` starts the stack on whatever
`retina-server:latest` names, and `bash deploy/rollback.sh` goes back to the saved
`:rollback` image if that build is the broken one. A build that fails with
`failed to prepare extraction snapshot ... parent snapshot ... does not exist` is
containerd build-cache corruption, not disk: `docker builder prune -af` clears it and
touches nothing but the build cache. Delete `.deploy-in-progress` once the box is
healthy, or the next deploy refuses.

### Tail live logs
```bash
cd /opt/retina-server && docker compose logs -f --tail=100
```

### Check resource usage
```bash
top -bn1 | head -20
df -h /opt/retina-server/backend/coverage_data
```

### Start / bounce the fleet simulator
The fleet is a Compose service (`fleet` in `/opt/retina-server/docker-compose.yml`,
`restart: unless-stopped`). On staging and test it starts automatically on deploy
(CI `docker compose up -d --build`) and on reboot (docker is enabled) — you
normally do NOT start it by hand. To manually bounce just the fleet (it loses its
TCP connections and regenerates its nodes, taking up to a minute):
```bash
cd /opt/retina-server && docker compose up -d --build --force-recreate --no-deps fleet
```

⚠️ **Not on production.** Production runs no simulator: `docker-compose.prod.yml`
puts the service behind a `sim` profile that nothing enables, because 25 synthetic
nodes cost the solver about as much as the real fleet does and the box was already
at 107% CPU reporting `solver_latency_high` at rest. Naming `fleet` on the command
line *auto-enables its profile*, so the bounce command above is not inert on the
prod droplet — it would silently put all 25 back. Do not run it there unless you
intend exactly that, and if you do, undo it with `docker compose stop fleet`
followed by `docker compose restart server` (stopping the container does not
deregister the geometry it already registered).
`--no-deps` is the important flag: `fleet` declares `depends_on: server`, so
without it Compose would also rebuild and recreate the running app, turning a fleet
bounce into a full redeploy and an outage. The host's `./.env` sets `COMPOSE_FILE`,
so the bare `docker compose` above resolves to base + the production overlay.

Params (nodes/interval/mode/aircraft) live in the `fleet` service block in
`docker-compose.yml` — edit them there, not on the command line.

**Staging runs no fleet either.** Its `fleet` service sits behind the same
unenabled `sim` profile as production's, and its server leaves
`SYNTHETIC_FLEET_ENABLED` unset, so the ingest path is not mounted and the
admin console has no `/sim`. Its `/map` is the real network, like every
environment's. The bounce command above is therefore not inert on staging any
more than on prod: naming `fleet` auto-enables the profile, and the server
would then also need the flag before it accepted a frame. The deploy removes a
leftover `retina-staging-fleet` container on every run.

**The test droplet is where the simulator lives.** `test-admin.retina.fm/sim`
(behind Cloudflare Access) is fed by its fleet, so bouncing that one blanks the
sim map for a minute or so.
The tuning there is deliberate: 50 nodes @ 1.0s, which saturates the solver
(45–52 s per solve), so that map is denser but laggier than production.

⚠️ Do NOT start the fleet as a host process (`systemd-run`, a systemd unit, or a
bare `python3 -m retina_simulation.orchestrator`) while the Compose `fleet` service
is running — two fleets both push synthetic traffic and double-count nodes and
aircraft. Compose is the only supported way to run it.

### Quick fleet health snapshot
```bash
tst /api/test/dashboard | python3 -c \
  "import sys,json; d=json.load(sys.stdin); n=d['nodes']; h=d['server_health']; p=d['pipeline']; \
  print(f\"nodes={n['active']}/200  queue={h['frame_queue_utilization_pct']}%  drops={h['frames_dropped']}  on_map={p['aircraft_on_map']}\")"
```

### Feature-gate flips (consensus / claiming / FOV / smoother)

The multi-node stages are env-gated in the gitignored `backend/.env` — see
the Feature gates table in [`architecture.md`](architecture.md). To flip one:
edit `backend/.env`, then `docker compose up -d` (env-only, no `--build`).
Standard rollout is `shadow` first: shadow counters accumulate in
`/api/test/solver-stats` (`fov`, `claiming`, `consensus` blocks) without the
stage binding; flip to `active` only after the shadow soak looks sane.
`SOLVER_CROSSCHECK_MODE` has only `off` and `shadow`: its `crosscheck` block
is read to set its gates, not to bind it. Read it
on the admin host, where Cloudflare Access signs you in
(`admin.retina.fm/api/test/solver-stats`), or on the droplet with
`tst /api/test/solver-stats`.
Instant rollbacks: any mode flag back to `shadow`/`off`, and
`TRACK_SMOOTHER=ewma` for display smoothing.
`SOLVER_PERFORMANCE_WEIGHTS=1` weights each node's measurements by its measured performance file (nodes without one keep the SNR weight); set it back to 0 to roll back, env-only, no rebuild.

### Node reputation penalties (`REPUTATION_PENALTY_SCALE`)

Every node carries a reputation, and a node whose reputation falls below 0.2 is
**blocked**: `record_detection_frame` drops every frame it sends, `apply_reward`
is a no-op so it cannot climb back, and the block is written to the state
snapshot, so a restart restores it. There is no admin unblock route.

`REPUTATION_PENALTY_SCALE` multiplies every penalty that can get a node there —
trust (0.15/0.05 per 60 s evaluator pass), stale heartbeat (0.1), high detection
rate (0.05), neighbour inconsistency (0.08), ADS-B cross-validation (0.1).
Rewards are not scaled.

| Value | Effect |
|---|---|
| `0` (default) | no penalty is recorded at all — no node can be blocked by any of these paths |
| `1` | the historical behaviour |

**The 0 is temporary** (set 2026-09-18). The only trust input today is a single
claim residual from the identity-first lane, and one out-of-threshold residual
scores a node 0.0 — 0.15 a pass then crosses the block threshold in six minutes.
That is how a real mirrored node on the test droplet was blocked permanently off
one sample. Put it back to `1` once trust is computed from enough evidence to
act on; the evaluator's min-sample bar is `TRUST_MIN_SAMPLES` in retina-analytics.

To flip it: edit `backend/.env` (or the environment's compose overlay), then
`docker compose up -d` — env-only, no `--build`. The startup log says which way
it went (`Node reputation penalty scale: …`).

Read it back from `/api/radar/analytics`: each node's `reputation` block carries
`penalty_scale` (0 here explains a reputation that never moves), `reputation`,
`blocked` and `n_penalties`; the fleet-wide list of blocked nodes is
`cross_node.blocked_nodes`.

#### Unblocking a node

The switch stops *new* penalties. It does not clear a block the snapshot already
carries — that is deliberate, so the operator sees which nodes were blocked and
why. Use `backend/scripts/unblock_nodes.py`.

The snapshot keys reputations by **node_id**, while the analytics API names
nodes by `node_ref`. For a node registered on this environment, resolve the ref
from the registry while the server is still up:

```bash
docker compose exec -w /app/backend server \
    python3 -c "from services import node_refs as n; print(n.id_for_ref('<node_ref>'))"
```

A **mirrored** real node has no registry row here; its ref lives only in the
running process (`state.connected_nodes`), which an `exec` cannot see, so that
prints `None`. Pick its key by hand instead: it is a `ret*` id among the
`synth-*` ones, and its `trust_scores` entry in the snapshot reproduces the
ref's `rms_delay_error_us` from `/api/radar/analytics`. Or use `--all-blocked`.

Then stop the server before editing — the save loop rewrites the snapshot every
60 s, and the block that actually gates frames lives in memory, so the file only
takes effect on the restart:

```bash
docker compose stop server
docker run --rm -v retina-server_backend-data:/data -v $PWD/backend/scripts:/s \
    python:3.12-slim python /s/unblock_nodes.py --path /data/state_snapshot.json --all-blocked
docker compose up -d server
```

`--node <node_id>` (repeatable) instead of `--all-blocked` to pick individual
nodes, and `--dry-run` first to see what would change. The script is stdlib-only,
so it also runs straight on the host against the volume's mountpoint
(`/var/lib/docker/volumes/<project>_backend-data/_data/state_snapshot.json`). It
verifies the snapshot's checksum before touching it, rewrites it atomically with
a fresh one, and resets each selected entry to reputation 1.0, unblocked, with an
empty penalty ledger. Confirm afterwards that `cross_node.blocked_nodes` in
`/api/radar/analytics` no longer names the node and that its `total_frames`
starts rising.

### Empirical coverage / learned FOV health

Per-node learned FOV state persists on the `coverage_data` volume and is
summarized per node in `/api/radar/analytics` (`empirical_coverage.fov`:
`n_pos`, `bins_observed/prior/closed`, `max_limit_km`). Sanity rule for
**synthetic** nodes: open bins must fit the 42° wedge — `bins_observed`
persistently above ~12 means a calibration leak, not real coverage (the
simulator only generates detections in-wedge). Real nodes legitimately learn
near-omni.
`FOV_DISAPPEARANCE_PD=1` (the default) counts a disappearance event (`fov.neg_events` in `/api/test/solver-stats`) only inside the learned range cut, and there only where the node's measured Pd for the aircraft's class at that range and altitude is at least 0.5 on a bearing in view, the range cut alone deciding where the Pd can't be read; nothing is ever recorded beyond the cut. Set it to 0 for the range cut alone, env-only, no rebuild.

Where the points come from depends on `KNOWN_LANE_MODE`. Off: the emit loop's
ADS-B-tagged detections. Anything else (binding is the default): the CLAIM lane
only, under five rules — see `docs/pipeline.md` §7. The funnel is
`known_claims.calibration_recorded` and `known_claims.calibration_rejected.*`
in `/api/test/solver-stats`; the five reject reasons are charged in order, so
they sum with `recorded` to the claim count. `recorded` flat at zero with a
large `immature` is a fleet whose links are too short-lived; flat with a large
`contested` is traffic too dense to attribute exclusively; flat with a large
`hold` means the claims are holds with no LIVE transponder behind them (a
refreshed hold — one the consistency rule checked against a live fix — is
judged as the path-2 claim it is and does record), so look at whether the
transponders are reaching the cache at all before blaming the lane.
`KNOWN_HOLD_MAX_GAP_S=0` disables path H entirely and is the lever that
separates path 2's own yield from the holds'.

To force a fleet-wide relearn (e.g. after a calibration-semantics change):
bump `CALIBRATION_SCHEMA` in
`libs/retina-analytics/src/retina_analytics/empirical_coverage.py` with a
ledger entry (the pin test in `tests/test_coverage_binning.py` forces the
rationale to be written down). Persisted state with an older schema is
discarded at node registration on the next deploy — staging and prod both,
no manual volume surgery. Do NOT hand-delete files on the volume; the
running server re-persists its in-memory copy over them.

### Moving object storage to B2

The server keeps three things in the object store: `archive/` and `tracks/`
(detection and track archives, uploaded after 1 day), `backups/users-db/`
(daily, kept 30 days) and `snapshots/state_snapshot.json` (rewritten on every
state snapshot). To move them from R2 to Backblaze B2, do each step on staging,
then on prod. Run the commands on the box in `/opt/retina-server`
(`ssh retina-prod` for prod).

**1. Bucket and key**, in the Backblaze web console:
- Create a private bucket, `<b2-bucket>`, for each environment that has one today.
- Note its Endpoint. The console shows `s3.<region>.backblazeb2.com`; write it as
  `https://s3.<region>.backblazeb2.com`.
- Under Lifecycle Settings pick "Keep only the last version". B2 keeps every
  version by default: an S3 delete only adds a delete marker and an overwrite
  adds a new version, and both stay stored and billed. The app rewrites the
  snapshot on every snapshot and prunes `backups/users-db/` daily, so with the
  default the bucket only grows.
  ([lifecycle rules](https://www.backblaze.com/docs/cloud-storage-lifecycle-rules),
  [S3 DeleteObject](https://www.backblaze.com/apidocs/s3-delete-object))
- Under Caps & Alerts, raise the daily caps before step 2. With the free-tier
  caps an upload past the storage cap fails with 403 `storage_cap_exceeded`, and
  a read past the Class B cap with 403 `download_cap_exceeded`, until the
  counters reset at 00:00 GMT. The storage cap must clear the R2 bucket's size.
  The app mostly uploads and lists, but every read (GET or HEAD) is Class B,
  including the state snapshot recovery when the local copy is missing, so a
  Class B cap that a copy or a check script has used up fails exactly then.
  ([caps](https://www.backblaze.com/docs/cloud-storage-data-caps-and-alerts))
- Create an application key restricted to that bucket, with "Read and Write"
  access. That key cannot list other buckets (no `listAllBucketNames`), which
  neither the app nor rclone with `no_check_bucket` needs.
- `keyID` goes to `OBJECT_STORE_ACCESS_KEY_ID` and `applicationKey` to
  `OBJECT_STORE_SECRET_ACCESS_KEY`. The `applicationKey` is shown only once, and
  the master application key does not work with the S3 API.
  ([app keys](https://www.backblaze.com/docs/cloud-storage-s3-compatible-app-keys))
- Create a second, temporary key for that bucket, also read and write, for rclone
  in step 2. The app's own key is then never typed into a shell. Step 6 deletes it.

**2. Copy the existing objects**, with rclone from any machine. Define both
remotes in environment variables, so nothing lands in a config file or the shell
history. Use a read-only R2 API token and the B2 migration key. B2 goes through
its S3 API, like the app, so both sides expose MD5 and `rclone check` compares
content. Set the non-secret values first:
```bash
export RCLONE_CONFIG_R2_TYPE=s3
export RCLONE_CONFIG_R2_PROVIDER=Cloudflare
export RCLONE_CONFIG_R2_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com
export RCLONE_CONFIG_R2_REGION=auto
export RCLONE_CONFIG_R2_NO_CHECK_BUCKET=true
export RCLONE_CONFIG_B2_TYPE=s3
export RCLONE_CONFIG_B2_PROVIDER=Other
export RCLONE_CONFIG_B2_ENDPOINT=https://s3.<region>.backblazeb2.com
export RCLONE_CONFIG_B2_REGION=<region>
export RCLONE_CONFIG_B2_NO_CHECK_BUCKET=true
```
Then read the four credentials. Each `read` waits for one line and echoes
nothing: the R2 token's access key id and secret, then the migration key's keyID
and applicationKey. Keep this shell open through step 5.
```bash
read -rs RCLONE_CONFIG_R2_ACCESS_KEY_ID && export RCLONE_CONFIG_R2_ACCESS_KEY_ID
read -rs RCLONE_CONFIG_R2_SECRET_ACCESS_KEY && export RCLONE_CONFIG_R2_SECRET_ACCESS_KEY
read -rs RCLONE_CONFIG_B2_ACCESS_KEY_ID && export RCLONE_CONFIG_B2_ACCESS_KEY_ID
read -rs RCLONE_CONFIG_B2_SECRET_ACCESS_KEY && export RCLONE_CONFIG_B2_SECRET_ACCESS_KEY
```
Copy and compare:
```bash
rclone copy r2:<r2-bucket> b2:<b2-bucket> --fast-list --transfers 192 --checkers 64 \
  --s3-no-head --update --use-server-modtime --progress
rclone check r2:<r2-bucket> b2:<b2-bucket> --one-way --fast-list
```
The archive is many small files, so the copy is bound by round trips, not
bandwidth, and wants many transfers. `--s3-no-head` and `--use-server-modtime`
stop rclone from reading every object back from B2 (one Class B call each);
`check` then compares MD5 from listings, where R2 has one, and sizes for objects
the app uploaded in parts. A live server keeps rewriting
`snapshots/state_snapshot.json` in R2, so `check` may report it as different
until step 4.

**3. Set the env**, staging first, then prod:
- With an editor (not `echo ... >>`, which puts the secret in the shell history),
  add `OBJECT_STORE_ENDPOINT_URL` (`https://s3.<region>.backblazeb2.com`),
  `OBJECT_STORE_ACCESS_KEY_ID`, `OBJECT_STORE_SECRET_ACCESS_KEY` and
  `OBJECT_STORE_BUCKET` to `/opt/retina-server/backend/.env`. Add
  `OBJECT_STORE_REGION` only if it differs from the endpoint's.
- Leave the `R2_*` lines for now. They are ignored once any `OBJECT_STORE_*`
  name is set, and deleting the `OBJECT_STORE_*` lines is the rollback until step 6.
  R2 does not have what the app wrote to B2 after the switch, so before deleting
  them copy it back, with an R2 token that can write:
  `rclone copy --update --use-server-modtime b2:<b2-bucket> r2:<r2-bucket>`.
- Recreate the server so it rereads `backend/.env`:
  ```bash
  cd /opt/retina-server && docker compose up -d
  ```
- Run the check script. It must show provider `b2` and PASS on every step:
  ```bash
  cd /opt/retina-server && docker compose exec -w /app/backend server python3 -m scripts.object_store_check
  ```

**4. Final copy**, right after the switch:
```bash
rclone copy --update --use-server-modtime --s3-no-head --fast-list r2:<r2-bucket> b2:<b2-bucket>
```
Not `rclone sync`: it deletes from B2 everything that is not in R2, and that
now includes what the app has written to B2 since the switch. `--update` skips
files that are newer on B2, so R2's last state snapshot or today's `users.db`
backup does not overwrite the newer copy. `--use-server-modtime` compares upload
times from the listing instead of fetching each object's metadata, and still
copies what R2 received or rewrote after step 2.

**5. Verify:**
- The check script passes in each environment.
- `rclone check r2:<r2-bucket> b2:<b2-bucket> --one-way --fast-list` reports
  nothing missing. It may report `snapshots/state_snapshot.json`, and the current
  day's `backups/users-db/` key, as different: B2 holds the newer copy, so leave
  it alone.
- The next day, the day's `backups/users-db/` key is on B2:
  `rclone lsf b2:<b2-bucket>/backups/users-db/ | tail -1`.
- New `archive/` keys appear after the lifecycle's next cycles.
- No `object_store_replication_failed` alert.

Then drop the credentials from the shell:
```bash
unset RCLONE_CONFIG_R2_ACCESS_KEY_ID RCLONE_CONFIG_R2_SECRET_ACCESS_KEY RCLONE_CONFIG_B2_ACCESS_KEY_ID RCLONE_CONFIG_B2_SECRET_ACCESS_KEY
```

**6. Revoke R2:**
- Delete the R2 API tokens in Cloudflare, the app's and the migration one, and
  the B2 migration key in Backblaze.
- Remove the `R2_*` lines from each `backend/.env`, recreate the server with
  `docker compose up -d`, and rerun the check script.
- Deleting the R2 bucket is a separate decision.

---

## Aircraft database

`coverage_data/aircraft_db/aircraft_db.npz` maps ICAO hex to ICAO type. Mictronics
types an airframe first. The FAA model code fills the rest, through a map learned
from the airframes both sources know.

**When it runs.** Weekly, in a child process. The first fetch comes
`AIRCRAFT_DB_START_DELAY_S` after a boot with no file, a stale one or one that
won't load. A failed run retries six hours later.

**When it fails.** The last good file stays and the reason is in the server log
(`docker compose logs server | grep -i "aircraft database"`). With no file, types
stay null and nothing else stops. `AIRCRAFT_DB_ENABLED=0` turns it off. A source
past the caps in `backend/services/aircraft_db.py` fails the run with a reason in
the log, and the fix is to raise the cap.

**Force a refresh.** The URLs and user agent are the `AIRCRAFT_DB_*` values in
`backend/config/constants.py`, or your overrides in `backend/.env`:
```bash
docker compose exec -w /app/backend server python3 -m services.aircraft_db \
  --mictronics-url <url> --faa-url <url> --faa-user-agent <string> \
  --out coverage_data/aircraft_db/aircraft_db.npz
```

**If the FAA starts answering 403.** Its CDN refuses anything but a browser
string. Update `AIRCRAFT_DB_FAA_USER_AGENT`. It goes to `registry.faa.gov` only:
any other host, a mirror or a redirect target, gets the server's own agent, so
this setting can't cure a 403 from one.

**Licences.**
- The Mictronics aircraft database is under the Open Data Commons Attribution
  License (ODC-By), https://github.com/Mictronics/aircraft-database . Conveying
  the database itself must carry the licence text, so the file stays out of this
  public repo and out of the image. Output that is publicly used carries a
  notice: "Contains information from the Mictronics aircraft database, made
  available under the ODC Attribution License".
- The FAA registry is a US government work, public domain (17 USC 105).
  `MASTER.txt` holds owner names and addresses: the build reads only the hex and
  the model code, and the download is deleted after every run. A killed run's
  download is removed as soon as the child stops, or at the next boot if the
  server died with it.

---

## Node performance

Once a day a job reads each real node's detections and the aggregator's ADS-B
and fits the node's system constant, its Pd by aircraft class, range and
altitude, and its place on the leaderboard.

**When it runs.** Daily at `PERFORMANCE_JOB_TIME_UTC` (02:30 UTC), in a child
process under `nice`, killed past `PERFORMANCE_JOB_TIMEOUT_S` (30 min). The first
check comes `PERFORMANCE_JOB_START_DELAY_S` after a boot, so a server that missed
its slot catches up. A failed run retries six hours later. Its health is
`task_last_success["performance_refresh"]`, expected every 86,400 s and read as
stale after twice that, two days. `PERFORMANCE_JOB_ENABLED=0` turns it off; the
files already on disk are still served.

**What it writes.** Under `coverage_data/`:
- `performance/days/<date>/<node>.json`, one count table per node and day, kept
  35 days. A table with opportunities is never read again; a table with none is
  read again while the day's detection files are local, and only a table with
  opportunities replaces it.
- `performance_<node>.json`, the node's fit over the last 7 days, and
  `performance_<node>.owner.json` where the owner's tenure starts inside that
  window. It carries `snr_median_db` (median SNR of the detections the match rate
  counts), `verified_range_p85_km` (85th percentile of their receiver-to-aircraft
  ground range) and `hours_observed` (the window's 10 s buckets holding at least one
  archived detection, in hours, so a node that hears nothing reads low), each null
  when the window has no data for it. Days tabled before these keys existed add
  nothing to them. `config_version` is the config version the window ended on.
- `performance/class_table.json`, the fleet's per-class offsets, refitted every
  30 days.
- `tower_match.json`, the stored tower match.
- `performance/system_constant.json`, the fleet's system-constant model, refitted
  by every run after the node files and the sweep and written atomically. `status`
  is `fitted` (4 or more fitted nodes), `too_few_nodes`, or `tau_at_bound`: tau sits
  at an end of its 0.1-40 dB range, as when a few nodes' descriptors seem to explain
  every node, and the file then holds no calibration: the validation is there when 5
  or more nodes were fitted, none under 5 (`too_few_nodes` never has it). The
  calibration document holds the intercept, the active terms with their shrunk
  coefficients (and a number's spread over its carriers), covariance, tau, dropped
  terms and why, the fitted nodes' median threshold and processing gain and the
  class table. A node missing an active term is predicted the fleet average for it,
  with a sigma widened by what that term varies across the fleet, and a category
  value the fleet never held adds the term's prior too; what two missing terms share
  is left out. From 5 nodes the file also has the leave-one-node-out table with the
  intercept-only model beside it. Fitted nodes have a measured (not "at least") S_n,
  a matched tower, at least 5,000 opportunities, and are not config-suspect.
  Internal: no route serves it. The leave-one-out table names node ids; the
  calibration document has none and no positions. A failed fit is logged and leaves
  the last file.
- `performance/last_run.json`, written last.

Nothing is mirrored and no table holds it: each environment computes its own. A
killed run loses nothing, since every write is atomic and the next run fills the
missing days while their detection files are still local (3 days).

**Force a run.** On the droplet:
```bash
cd /opt/retina-server && docker compose exec -w /app/backend server python3 -m scripts.node_performance --daily
```
The app loads the files again only after its own run or a restart.

**Fleet model.** Same form, from the droplet:
```bash
cd /opt/retina-server && docker compose exec -w /app/backend server python3 -m scripts.node_performance --system-constant
cd /opt/retina-server && docker compose exec -w /app/backend server python3 -m scripts.node_performance --system-constant --calibration > fleet_calibration.json
cd /opt/retina-server && docker compose exec -w /app/backend server python3 -m scripts.node_performance --predict --band UHF --tower-eirp-dbm 80 --baseline-km 30
```
The first prints the stored model: terms, tau, the leave-one-out table. The second
prints the calibration document alone, which goes in tower-finder's runtime dir as
`fleet_calibration.json`. The third predicts S for a node that doesn't exist from the
flags it is given (`--help` lists one per term): S ± sigma, tau, and per class
S + σ_k - T. `--band` is upper-cased, as the job reads a config row's band. A flag
the model has no term for, a value it can't read, or a category value no fitted node
held gets a line on stderr naming it, and the exit stays 0. All three read the stored
file. `--system-constant` alone prints what the file holds, whatever its status: when
no calibration is published (`too_few_nodes` or `tau_at_bound`) that is the status, the
reason, the node count and the leave-one-out table when 5 or more nodes were fitted;
`--json` prints the file as stored. It exits 1 only when there is no file or it
doesn't parse as a JSON object. `--calibration` and `--predict` exit 1, with a line
saying why, unless the status is `fitted`.

**After rollout.** A window reads claims only when every day with opportunities in it holds the claim columns. Where aggregator rows start at rollout that is the first run; where they already exist, windows read tags for up to seven days. The leaderboard keeps today's order and numbers until a node that can take a place reads claims, because a tag rate isn't a score: a low-tag node would rank on how seldom it tags. While one does, every rankable node ranks on S_n, a window that still holds an older day reading tags until that day leaves it. If none does any more, the board goes back to today's order.

**Low-tag nodes can't be scored yet.** Pd counts claims that pass the quality gate, and a node that tags few aircraft has few of those however good its hardware is. On a 2 h real replay two such nodes read 0.03 and 0.12, where two tagging nodes read 0.80 and 0.65. Waiting doesn't change this: on claims these nodes read lower than on tags. Read their Pd and S_n as not scored, not as weak.

**Unranked nodes.** A node with no rank shows why:
- `no_opportunities`: no aircraft the node could have seen in the window.
- `low_evidence`: fewer than 1,000 opportunities, no located curve or SNR floor to
  fit from, or neither tags nor claims to read a delay residual from.
- `low_ceiling`: the fit's ceiling is under 0.5, so the node misses more than half of even its easiest aircraft and S_n can't rank it. A located fit whose 50 % point sits past its strongest cell with evidence reads the same: it never reached half its aircraft, and its ceiling was never seen. S_n is still published.
- `tower_unknown`: no matched tower, or the matched tower's licence lists no power, so the system constant is null.
- `config_suspect`: the delay residual MAD is over 1.5 µs, which reads as a node sited away from its configured position. A node with fewer than 30 tag residuals is read from its refreshed holds, each measured against the live fix, which is a weaker check: on real frames it flagged nodes 5 km off, some at 2-3 km and none at 1 km.
- `synthetic`: a simulated node. The job writes no file for it.

**At least.** A node whose Pd stays on its plateau down to its weakest cells has no 50 % point to fit. It publishes S_n at the weakest 3 dB of cells reading 0.5, which has passed the 50 % point under any ceiling, with `system_constant_bound` set to `at_least` and no sigma, and ranks on that figure. A slow rise can still read a few dB over. A located fit whose 50 % point sits past the weakest cell reads `at_least` too. Its ceiling is what the strong half of its evidence detected.

A rankable file with no row on the board takes no place on any reader and has no
status: it reads as not ranked until the node is listed.

**Tower match.** The match lives on the node's active config row:
`tower_callsign`, `tower_eirp_dbm`, `tower_antenna_height_m`, `tower_band`,
`tower_polarisation`, `tower_match_status` (`matched`, `frequency_mismatch`,
`not_found` or `unsupported_region`) and `tower_matched_at`. The app's
`tower_match_refresh` task fills it, on unless `TOWER_MATCH_ENABLED=0`. 120 s
after boot and then every 600 s it takes each active row of a real node that has
a callsign, a frequency and a tower position and no match yet, or a match older
than 7 days, and asks `TOWER_FINDER_URL`'s `GET /api/towers/lookup` with the
tower's callsign, frequency and position. The receiver's position is never sent.
A row is rewritten only when the answer differs; an unchanged answer only moves
`tower_matched_at`. A new config version keeps the match when its callsign,
frequency and tower position are unchanged.

A tower-finder without the lookup (HTTP 404) gets the older radius search
instead: `/api/towers` within 30 km of the tower, matched the same way, with the
polarisation unknown. A failed lookup writes nothing and is retried on the next
pass; three failures in a row end the pass. The rows are asked in a random order
each pass, so a few that keep failing can't hold the others back. A `not_found`
answer for a row that already has a match keeps a stored match or frequency
mismatch, since tower-finder answers without a state the FCC didn't answer. EIRP is the licensed figure or null, never a placeholder.
The daily performance job and `scripts/node_performance.py` use the row's match
first and fall back to `tower_match.json`, which the job still refreshes daily as
before, within `PERFORMANCE_JOB_TOWER_BUDGET_S` (15 min) of the run's
`PERFORMANCE_JOB_TIMEOUT_S`; a stored file the job can't read stops the run
before any node file is written. Archive rows carry `tx_eirp_dbm` (the row's EIRP
when matched, else null) and the node's hardware columns; public reads never
return them.

**Weekly post to tower-finder.** Off until `TOWER_FINDER_FEEDBACK_TOKEN` is set,
to the same value tower-finder is configured with; it posts to `TOWER_FINDER_URL`.
Unset or blank, nothing is sent and no connection is made. Once a week, from
Monday 04:00 UTC, one row per node goes to `POST /api/feedback/tower-outcome` with
`Authorization: Bearer <token>`, in batches of 100. A row carries the tower
position, `fc_hz` and callsign of the config version the window ended on (the
file's `config_version`), `snr_median_db`, `verified_range_p85_km`,
`hours_observed`, `adsb_match_rate` and the day after the window's last day as
`observed_at`. `adsb_match_rate` is detections over opportunities, the node's
detection probability on the ADS-B aircraft in its window. `hours_observed` counts
the 10 s buckets holding at least one archived detection, so a node that hears
nothing reads low. The receiver position is the active version's published one,
the point the map and the archive carry, never the registry's. `system_constant_db`
and `range_50pct_km` go only where their bound is `measured`. A tower-finder that
predates those two answers 422 naming them, and the run sends again without them.
Never posted: synthetic nodes, private nodes (the same test public reads use), nodes
without an active configuration holding the receiver and tower positions and
`fc_hz`, and nodes whose window ended more than 7 days before the post day. These
are left out too, each with a `tower outcome: <node> not posted, <reason>` log line:
a file with no `config_version` (written before the job recorded it, until the next
daily run) or naming a version the registry doesn't hold, so a tower changed after
the window never takes that window's figures; a window measured with the receiver
more than 1 km from the active one's, in the version it ended on or in any version
in force during it, since a move under one tower doesn't split a window and the row
carries the active site's published position, so the figures posted were measured
within 1 km of that site (a survey nudge of metres still posts); a fit whose
`rank_status` is `config_suspect`, as its configured site is in doubt; and a window
that doesn't end after the one last posted for that node, so a quiet node's last
window counts once. tower-finder refuses a whole batch for one value outside its
bounds, so a figure outside them (say `snr_median_db` over 200) is left out of its
row with a warning and the rest goes as built; a position or `fc_hz` outside them
leaves the node out. The `run_id` is `archive-<ISO year>-W<week>`
(`archive-2026-W46`), and tower-finder keeps one row per node, run id and tower, so
a week posted twice is stored once.
A server that was down at the slot posts when it is back within the same ISO week;
a whole missed week is not posted late. A failed run retries every hour. A run with
no node to post records nothing and checks again in an hour. The last week posted
is in `coverage_data/tower_outcome_posted.json` (`week`, `at`, and `windows`, each
node's `observed_at` as last posted, written after a run's every batch was taken).
Delete it to post the current week again; that forgets the windows too, so a window
already posted last week and still within 7 days goes again. Look for `tower outcome: posted N node(s) for <week>` on
success and `tower outcome post failed` with the traceback on failure. Health is
`task_last_success["tower_outcome_post"]`, expected every 604,800 s; a loop that is
running reports at least hourly, and switched off it never reports.

**Local stacks.** They fetch the aircraft files 600 s after boot unless
`AIRCRAFT_DB_ENABLED=0`. The job reads aggregator rows, which only
`ADSB_FALLBACK_ENABLED=1` produces. Without it the node files read
`no_opportunities`, or `config_suspect` for a node over the residual line, and
the leaderboard shows no status: no node is ranked, so it keeps today's order
and numbers with every new field null.

---

## Published node sites

`data/runtime/node_sites.json` remembers how each node is published: the site it
belongs to, the position its public point is worked out from and the key of its
offset, for the places it has stood at (`backend/services/node_sites.py`). A key
is a node id, or an id with a number (`ret0a1b2c3d#1`) once that node has moved
to another place. The file lives in the backend-data volume beside
`node_fuzz_salt` and holds true positions, so treat it like `users.db`. The
server writes it when a node registers, moves or is claimed, and reads it once,
at start. Don't edit or delete it: without it the next start forms the sites
again from where the nodes stand, and published points can move. When it cannot
be read or written the log says so (`node_sites:`), and the server tries again
every five seconds.

---

## Fleet history

**What it is.** One entry per node per UTC day in `data/runtime/fleet_history.json`,
which the admin console's Fleet Visualization page draws its uptime grid and its
graphs from. `fleet_history_task` (`backend/services/tasks/fleet_history.py`)
writes the day in progress again every hour, and the day that just ended for the
last time a minute past each midnight UTC, from the fleet rows, the nodes' last reports, the published analytics and the open fleet issues.
It reads what the admin routes read and writes that one file: no node, registry
or database row is changed.

**What a day says.** `state` is `down` for a node the server did not hear from in
those 24 hours and `ok` for one it did, whether or not it sent any data;
`availability24h` is how much of the day its data arrived. The running totals
are kept with what they grew by that day (`tracks_day`, `detections_day`).
`errors_day` is the errors the node reported that day, added up from one hourly
write to the next, because the server holds only each node's last 64
(`ERRORS_KEPT`); where a write found all 64 to be new, more may have come and
gone unseen, and `errors_day_floor` marks the count as a least.

**When it misses a day.** A boot within six hours after midnight records the day
that ended if it has no record. Later than that the day is left out, since the
rolling 24 hours no longer stand for it, and the page shows it as having no data.
An hour that fails is made up by the next. A failed write of the day that ended
is retried three times, fifteen minutes apart, with the reason in
the server log (`docker compose logs server | grep -i "fleet history"`).

**By hand.** `POST /api/admin/fleet-history/record` (the Refresh button on the
page) writes the day in progress now, as the hourly run does. Each day carries
`recorded_at`, when it was last written.

**What it costs.** One run reads the fleet rows and the node reports once, as a
load of the admin Fleet Data page does, and rewrites the one file: a few hundred
bytes per node per day.

**Bringing in an older record.** `POST /api/admin/fleet-history/import` lays a
history kept elsewhere under the file's: days the server has no record of are
added, and on a day it has, its own figures stay and the upload only fills in
what the day lacks. `POST /api/admin/fleet-issues/import` adds issues by id
and leaves one already on file as it is, edits and all. Both take a JSON body
in the shape their GET gives, can be sent again without harm, and refuse one
that is not in that shape. Neither has a button: they were for the first load.

**The fleet check.** The weekly check run outside the server, against Mender
and Cloudflare, finds what the server cannot. `POST
/api/admin/fleet-issues/sync` (the Sync fleet check button on Fleet Issues)
takes one run of it, `{"date": "YYYY-MM-DD", "issues": [...]}` with every
issue the run has open, and brings the file in line: an issue the run has is
opened or kept going, and one open on file that the run no longer has is
closed on the run's date. The kinds the daily check judges (Offline, Check-in
overdue, the two Tracker kinds) on nodes the server hears from are left to it,
both ways. An issue someone has edited on the page keeps its severity and
known mark, and a `Lab` node's are held to Low as the daily check holds its
own. A run with no issues is refused, since it would close everything.

A run may also bring what it read from Mender about each device, under
`mender`: a batch as "Mender fleet data" below describes. It is stored with
the issues or, if either is refused, not at all.

**The issue check.** When a day is closed its issues are checked first
(`backend/services/fleet_issue_rules.py`), and the result written to
`data/runtime/fleet_issues.json`, which the Fleet Issues page shows:

- *Offline* (the server has not heard from the node for 48 hours) and *Check-in
  overdue* (26 to 48 hours).
- *OS version differs from fleet*, *retina-node version differs* and *Dev build*,
  from the versions the nodes report. Not judged while fewer than three nodes
  report a version.
- *Tracker: no data*, for a node that checked in during the day and whose
  detections did not grow, and *Tracker: no tracks*, for one whose data arrived
  for at least half the day with detections and no new tracks.

A finding with an open issue keeps that issue going; one without opens a new
one; an open issue judged clear is closed that day. An issue of any other kind
(a failed deployment, a tunnel down), and one that could not be judged that
day, is left as it is. Severity: Medium, Info for a version behind while the
node is offline and for a node under 14 days old, Low at most for a `Lab`
node, then whatever the file's `rules` say for the node (`nodes` with
`severity` or `max_severity`, `known`, and `issues` to keep it to some kinds).
A severity set by hand on the page is not rated again, and the follow-up and
the known mark are never touched. A check that fails is logged and the day is
recorded without it.

**Needs Followup.** A third status beside Open and Closed, set on the page. It
is open wherever that is asked: on the uptime grid, in the counts, and to the
check and the sync, which keep it going. Neither of them closes it or sets it
back to Open: only an operator moves it on.

**A node's type and its issues.** Saving a node's type on Fleet Data
(`PUT /api/admin/fleet-data/{node_id}`) rates its issues again there and then,
the closed ones too, so the days they ran read as the type now has them. Made
a `Lab`, they are held to Low and what each was is kept beside it
(`uncapped_severity`); made anything else, they are given that back. The
counts a severity in `fleet_history.json` are moved to match on the days the
issues on file still add up to the day's total. A severity set by hand is left
alone both ways, and a node made `Retired` keeps the ratings it went out with.
An issue that was only ever rated under the cap (one the fleet check's
workbook had already held to Low) has nothing to be given back.

**Off.** `FLEET_HISTORY_ENABLED=0`; the issue check alone with
`FLEET_ISSUES_ENABLED=0`.

## Mender fleet data

What Mender knows about each device, for the Fleet Data page: versions, last
check-in, poll intervals, last update, failed updates, open deployments. Kept
in the `fleet_mender_devices` table. The contract is in
[`fleet-mender.md`](fleet-mender.md).

This is not the Mender mirror. The mirror answers registration, from
`mender_devices`, with `MENDER_SYNC_TOKEN`. This table is read by the admin
console only, has its own token, and nothing decides whether a node may
register, stream or be heard from it. Empty or stale, it costs the Fleet Data
page some columns.

**How it arrives.** A sender outside the server reads Mender and posts devices
in batches of up to 500:

- `fleet_report.py` in node-infra, on the central host, once a day at 23:30
  UTC, to `POST /api/internal/fleet/mender` with `FLEET_MENDER_TOKEN`.
- A run of the fleet check, synced on the Fleet Issues page, under its
  `mender` key.
- By hand, `POST /api/admin/fleet-mender` as an administrator.

A batch changes only the devices it names, and a device is not replaced by an
older reading of it. One bad device is named in the reply and the rest land.

**Turning the token route on.** Unset, or shorter than 32 characters, and the
route answers 404.

```bash
openssl rand -hex 32
vi /opt/retina-server/backend/.env      # FLEET_MENDER_TOKEN=<token>
cd /opt/retina-server && docker compose up -d server
```

Give the same token to the sender (node-infra README, "Daily fleet report to
retina-server"). To rotate it, change both and restart the server; the sender
reads its `.env` on every run.

**What the page does with it.** Versions come from two places, and both are
the node speaking: its Mender inventory, copied here once a day, and its
heartbeat (`versions`), every minute. The page shows whichever the node gave
last, by Mender's `inventory_updated_at` against the heartbeat's
`received_at`, so an update shows as soon as the node reports it. The dot says
which: green for Mender, yellow for the node itself. Where the other source
says something else, the dot's hover text gives that too. That is not an
alarm; whether the two really disagree is for the nightly check to judge over
two nights.

Once Mender's details for a node are more than 36 hours old the dot is orange,
the colour of a Medium, whichever value is shown. A device Mender has and the
registry does not is listed as Not registered, until Mender's details for it
are that old: rows are never deleted, so a device removed from Mender would
otherwise stay listed.

**Reading it.** `GET /api/admin/fleet-mender?sort=<column>&order=asc|desc&limit=&offset=`
gives a page of at most 500, sorted in the database, with `total` and the
latest `reported_at`.

```bash
docker compose exec -w /app/backend server python3 -c \
  "import sqlite3; c=sqlite3.connect('file:data/users.db?mode=ro', uri=True); print(c.execute('select source, count(*), max(reported_at) from fleet_mender_devices group by source').fetchall())"
```

**Off.** Remove `FLEET_MENDER_TOKEN` and restart; stop the sender's timer. The
rows stay and age out of use after 36 hours. Emptying the table has no other
effect.

## API access

Who may use the keyed data API, and what each caller is allowed.

**Who is entitled.**
- A contributor: an account that owns a node which delivered accepted
  detections on at least `CONTRIBUTOR_MIN_ACTIVE_FRACTION` (0.5) of the last
  `CONTRIBUTOR_WINDOW_DAYS` (30) complete UTC days. Below that, access holds for
  `CONTRIBUTOR_GRACE_DAYS` (7, fractions of a day allowed) and then lapses. The
  job `entitlement_refresh` evaluates this every `ENTITLEMENT_REFRESH_INTERVAL_S`
  (3600) seconds. An invalid value falls back to its default with a warning.
- A customer: an account with a grant (below).
- Administrators always.

Keys of an account that is not entitled are kept and refused, never deleted.
They work again once the account is entitled.

**Tier limits.** Two tiers, `contributor` and `customer`, in the `tiers` table.
Defaults: contributor 60 requests a minute, 2 streams, 86,400 s of history;
customer 600, 10, 604,800. Read and change them on `/app/backend/data/users.db`.
No restart is needed.

A tier's requests and streams are counted per account, not per key: all of an
account's keys spend one allowance between them, and its signed-in sessions
(the dashboard) another of the same size. An account holds at most 20 keys
that are not revoked (`MAX_LIVE_KEYS`, `backend/services/api_keys.py`); one
more is refused with a 409 until one is revoked.

```bash
cd /opt/retina-server && docker compose exec -T server python3 - <<'PY'
import sqlite3
db = sqlite3.connect("file:/app/backend/data/users.db?mode=ro", uri=True)
print(db.execute("SELECT name, requests_per_minute, max_concurrent_streams, max_history_span_s FROM tiers").fetchall())
PY
```

A change needs a writable connection (`sqlite3.connect("/app/backend/data/users.db")`,
then `db.commit()`):

```sql
UPDATE tiers SET requests_per_minute = 120 WHERE name = 'contributor';
```

**Grants.** A grant is an `entitlements` row of kind `customer`, source
`manual`, with an optional `ends_at`. Past `ends_at` access ends at once, and
`entitlement_refresh` stamps `lapsed_at` on its next run. A revoke stamps
`lapsed_at` at once. To list an account's rows by e-mail:

```bash
cd /opt/retina-server && docker compose exec -T server python3 - <<'PY'
import sqlite3
db = sqlite3.connect("file:/app/backend/data/users.db?mode=ro", uri=True)
for row in db.execute(
    "SELECT e.kind, e.source, e.starts_at, e.ends_at, e.lapsed_at "
    'FROM entitlements e JOIN "user" u ON u.id = e.user_id WHERE u.email = ? ORDER BY e.starts_at',
    ("someone@example.com",),
):
    print(row)
PY
```

**Activity record.** `node_activity_days` holds one row per real node per UTC
day with accepted detections, flushed every 60 s by the `activity_flush` task
and once more on shutdown. The contributor rule counts these rows.

The archive backfill of the window runs once by itself, a minute after the first
start with an empty window. To run it by hand (safe to repeat; it prints the
number of new rows):

```bash
cd /opt/retina-server && docker compose exec -w /app/backend server python3 -m scripts.backfill_activity_days
```

Partition days are the hourly flush time, so a day near midnight may shift by up
to an hour. Without object storage only the ~3 days of local raw parts can be
filled.

**Stale tasks.** `activity_flush` and `probation_evidence_flush` (stale after
6 min) and `entitlement_refresh` (stale after 4 h) show in `stale_tasks` of
`/api/admin/metrics` like the other background tasks. A longer
`ENTITLEMENT_REFRESH_INTERVAL_S` needs `entitlement_refresh` raised in
`backend/core/task_registry.py`.

---
