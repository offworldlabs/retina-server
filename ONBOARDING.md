# retina-server — developer onboarding

Welcome. This repo powers RETINA, a passive-radar system: a network of receiver
nodes detect aircraft by listening to reflections of broadcast transmitters
(bistatic radar), and the backend turns those detections into tracks and live
positions shown on a web map. It started life as "Tower Finder", a tool to find
suitable broadcast illuminators near a receiver; that feature now lives entirely
in tower-finder-service, both its API and its UI.

Read this top-to-bottom once; it should get you from a fresh clone to running
the whole thing locally and understanding how the pieces fit. For deeper dives,
see [`docs/architecture.md`](docs/architecture.md) and the other docs linked at
the end.

## The big picture

One FastAPI backend serves several React front-ends. `app.retina.fm`
(`staging-app`, `test-app`) carries the public ones on one hostname, because the
session cookie is host-only and a login has to cover all of them:

| Surface | What it is |
| --- | --- |
| **map** (`/map`, where `/` opens) | Live aircraft map, the console's front page. Every deployed environment shows real radar nodes only here; the synthetic fleet, where one runs, is on the admin console at `/sim`. The `/map` default is chosen by hostname in `dashboard/src/utils/domains.ts`, and only the laptop keeps both fleets on it. |
| **console** (the rest of `/`) | Your nodes and their data, the node claim page with resend, the account page with name, sessions, address change and deletion, metrics. Auth required, bar the public pages such as the map. The detection archive browser at `/data` needs a session, and API access for the network's files. |
| **admin** (`admin.retina.fm`) | The same dashboard bundle with the admin route table, user management included, on a hostname of its own so a Cloudflare Access application can gate it. |

Illuminator search is deliberately absent from that table: **tower-finder-service**
(separate repo and container) owns the API and the UI both, and serves
`towers.retina.fm` from its own edge. Our vhosts only proxy `/api/towers`,
`/api/elevation`, `/api/config` and `/api/geocode` to it.

Receiver nodes connect over TCP and stream detection frames. The pipeline
(tracker → geolocator) turns frames into aircraft positions, broadcast to the
map over WebSocket. See [`docs/pipeline.md`](docs/pipeline.md).

## Repo layout

```
backend/      FastAPI API, TCP frame ingest, detection pipeline, background tasks
dashboard/    The console, live map included (React, Vite, Leaflet)
packages/shared/  Code the console shares, imported as @retina/shared
e2e/          Playwright suite run after each deploy; a failure on production rolls it back
libs/         Git submodules (the algorithm libraries — see below)
docs/         Architecture, pipeline, runbook, alerting, simulation, arc-display
```

### Submodules (`libs/`) — the "other repos"

These are separate GitHub repos under `offworldlabs/`, vendored as submodules so
the algorithms can be reused and versioned independently:

| Submodule | Purpose |
| --- | --- |
| `retina-geolocator` | Bistatic delay/Doppler position solver (single- and multi-node, LM least-squares). |
| `retina-tracker` | Multi-target Kalman tracker + anomaly detection. |
| `retina-simulation` | Fleet simulator that generates synthetic radar frames for the admin console's `/sim` map and CI. |
| `retina-custody` | Builds a windowed hash chain on the node, one signed entry per window of detection frames. The server verifies each entry (and its frame batch when sent) on receipt and keeps the entry with its verdict. There are no per-frame signatures. |
| `retina-analytics` | Node trust/reputation analysis. |

`retina-analytics` is pinned to a commit on its `pin/tower-finder` branch rather
than `main`. That branch carries no CI and no ruff config, so a PR against it
reports no checks at all; verify it from this repo's suite instead.

## Local setup

```bash
git clone https://github.com/offworldlabs/retina-server.git
cd retina-server
just setup
```

`just setup` checks out the submodules, installs the backend venv and
`node_modules` from their lockfiles (`just locked`), copies
`backend/.env.example` to `backend/.env` if there is none, brings the dev
database to head, and installs pre-commit and the git hook (`just hooks`).
Running it again updates the submodules to the branch's pins, resyncs the
backend venv, reinstalls `node_modules` (so stop `just up` first) and installs
the hook's tools at this checkout's versions (see "Before you push"). The
sections below cover what it sets up.

### Backend

```bash
cd backend && source .venv/bin/activate   # the lock, dev tools and all five libs, editable
RETINA_ENV=dev AUTH_ALLOW_ANONYMOUS_ADMIN=1 SYNTHETIC_FLEET_ENABLED=1 uvicorn main:app --reload
```

Fill in `backend/.env` with what you need (see below).

API at `http://localhost:8000`, and its reference at `/`. That page and
`/openapi.json` list the node API, the public reads and the keyed reads; with the bypass below, the whole
schema is at `/api/admin/openapi.json`.

`AUTH_ALLOW_ANONYMOUS_ADMIN=1` grants the anonymous-admin bypass, so you need
no identity provider locally: with Cloudflare Access unconfigured, you're
treated as an admin. `SYNTHETIC_FLEET_ENABLED=1` mounts the simulation ingest routes the
fleet pushes through, without which `/api/sim/adsb/push` answers 404.
`RETINA_ENV=dev` (or `test`) separately relaxes the boot-time secret checks, so a
local run needs no real `JWT_SECRET`; a deployed environment requires one.

All three go on the command line rather than in `.env`, because `main.py` loads
the dotenv file after the modules that read them. `just up` passes them for you.

Dependencies are declared in `backend/pyproject.toml` and pinned, transitive ones
included, by `backend/uv.lock`. The images and CI install from it with the uv
the `Dockerfile` pins as `UV_VERSION`, and the lock is written with that uv too:
`uv tool run uv@<UV_VERSION>` runs it beside your own. From `backend/`, change a
dependency with `uv tool run uv@<UV_VERSION> add` (or `remove`), or edit
`pyproject.toml` and run `uv tool run uv@<UV_VERSION> lock`, and commit the two
together. A submodule bump that changes a lib's own dependencies needs the lock
as well. CI syncs with `--locked`, so a lock left behind fails the run. After a
pull that moves the lock, `uv sync` again.

### The console

The console is a workspace of one npm package at the repo root: one lockfile,
one `npm ci`, and the toolchain (Vite, Vitest, TypeScript, ESLint) declared once
in the root `package.json`. Install at the root, then address it with `-w`:

```bash
npm ci                    # once, at the repo root
npm run dev -w dashboard
```

Shared code lives in `packages/shared`, imported as `@retina/shared`; it is a
workspace with its own lint, typecheck and tests. Reach for its
`request()` rather than a raw `fetch`: it carries the timeout, the JSON
conventions and the typed errors every surface wants. `useCurrentUser()` sits on
top of it and resolves who the caller is, retries included.

The lockfile is written by npm 11, the version CI and the image run (Node 24)
and the one Dependabot's lockfiles are shaped by. npm 10 writes a longer one and
rejects npm 11's as incomplete, so after changing a dependency regenerate it
with the same npm (as your own user, so the file it writes stays yours on a
Linux host):

```bash
docker run --rm -v "$PWD":/w -w /w --user "$(id -u):$(id -g)" -e npm_config_cache=/tmp/.npm \
  node:24-alpine npm install --package-lock-only
npm ci
```

Dependabot proposes weekly updates to this lockfile, `backend/uv.lock`, the
pre-commit hooks and the pinned actions (`.github/dependabot.yml`); the Python,
Node and uv versions move by hand. Two front-end bundles are vendored outside
npm, so it never sees them:
`dashboard/vendor/edsc-timeline/` and
`dashboard/public/vendor/scalar-api-reference-<version>/`. Each `NOTICE.md` says
which release it is and how to upgrade it by hand.

The console is at `http://localhost:5174` (or `http://app.localhost:5174/`) and
opens on the live map; `/api` and `/ws` are proxied to the backend on `:8000`.
The admin console is at `http://admin.localhost:5174/`, chosen by hostname as
on every deployed environment. Chrome and Firefox resolve `*.localhost`
themselves; macOS's own resolver does not, so any other client needs
`127.0.0.1 admin.localhost` in `/etc/hosts`. A second device reaching the dev
server by address or by `.local` name gets the app console only. The hostname
also selects `/map`'s
default feed (see `dashboard/src/utils/domains.ts`); a local hostname shows
both real and synthetic nodes.

There's a backend-free map sandbox at `/test-radar` (one node, one aircraft,
one ellipse) for working on map rendering without the pipeline. Only dev builds
carry it.

### Full stack in Docker

To run the built image exactly as the droplets do (nginx rendered from the
shared template, plain HTTP), overlay the laptop compose file on the base. This
needs Docker Compose 2.39 or later, the first to accept the base file's build
keys:

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
```

Serves `http://app.localhost:8080` (the console, opening on the live map of the
synthetic fleet), `http://api.localhost:8080`, and towers/admin on the same
port — the endpoint list and the reasoning live in `docker-compose.local.yml`'s
header. Always pass `--build`: the console bundle and backend are baked into the
image, so a plain `up` silently reuses the previous build.

### See real data without running the pipeline

The simulation fleet (`retina-simulation`) feeds the admin console's `/sim`
map. Production and staging run no fleet, so `test-admin.retina.fm/sim`, behind
Cloudflare Access, is the deployed surface that shows one. To drive a local
backend with synthetic frames, see [`docs/simulation.md`](docs/simulation.md).

### Working in a git worktree

A fresh worktree has empty `libs/` directories, no `node_modules` and no venv of
its own, so pytest fails at conftest import on a missing `sqlalchemy` until
`just setup` has run in it. Never point one at another checkout's venv: its
libs are editable installs of that checkout's submodules.

## Running tests

```bash
# backend: in parallel without coverage, then as CI runs it, threshold included
just test                   # or one file: just test tests/test_health_routes.py
just test-ci

# every workspace's lint, typecheck, unit tests and build, from the repo root
npm run check
# the unit tests alone, each workspace's under its own config
npm test
# one workspace's own script, as CI runs it
npm run typecheck -w e2e

# the browser suite, against staging (local and prod are the other two targets).
# It drives the installed Google Chrome, as CI drives its runner's; where there
# is none, `npx playwright install chrome` adds one.
npm run test:e2e:staging -w e2e
```

`just test` passes its arguments to pytest, and takes paths relative to
`backend/` or, from the repo root, starting `backend/`; `-n0` runs serially,
which `-x` wants (`--pdb` gets it anyway). It measures no coverage, and neither
does a bare `pytest`, so a run of one file exits on its tests alone. The 55%
gate is `fail_under` in `backend/pyproject.toml` and applies only to a run that
measures, which `just test-ci` does. That makes `just test-ci` a whole-suite
run: `-k`, or a path relative to `backend/`, narrows it as it would any pytest
run, and the narrowed run then fails the threshold, so narrow with `just test`
instead.
`just test-ci --cov-report=html` writes the report to `backend/htmlcov/` instead
of the terminal. Async tests need `pytest-asyncio`, which `uv sync` installs
with the `dev` group.

Trust pytest's **exit status**, not its summary line. A run that misses the
coverage threshold prints its failure above a summary that still reads
`N passed`, and exits 1.

Two suites can now run at once, from two worktrees, without interfering. They
could not before: `backend/main.py` binds `RADAR_TCP_PORT` (default `3012`) in
the app lifespan, and `tests/test_storage.py` wrote into the shared
`backend/coverage_data/archive` and deleted its contents afterwards, so a second
run got bogus route and health errors from the port and the occasional
`FileNotFoundError` from the archive. `tests/conftest.py` now asks the kernel
for an ephemeral port, and those tests use `tmp_path`. The database path has
been per-pid for longer, for the same reason.

This is also what lets CI run the suite under `pytest-xdist`; see the comment on
the pytest step in `.github/workflows/ci.yml` for why it passes
`--dist worksteal` and why the flags are not in `addopts`.

CI splits the suite across three runners on top of that, with `pytest-split`
cutting the collected tests into contiguous chunks of equal recorded duration.
A shard measures only its own third, so each overrides the 55% gate away and
uploads its coverage data; the `backend-coverage` job combines the three and
applies the threshold once. `just test-ci` runs the shards' command over the
whole suite and applies the threshold itself.

`backend/.test_durations` only decides where the two boundaries fall, so a stale
one costs balance and never correctness. Regenerate it when the shards drift
apart, from a serial run:

```bash
cd backend && pytest tests/ --store-durations
```

Not under `-n`: each xdist worker records only the tests that landed on it, and
the file it writes covers a fraction of the suite.

`just test-ci` sets `COVERAGE_CORE=sysmon`, as CI does, and it is not
decoration. Without it, coverage measures through `sys.settrace`, which is per
execution context, so every line after an `await session.…` in a
greenlet-backed path counts as unrun:
`[tool.coverage.run]` in `backend/pyproject.toml` sets no `concurrency` to
compensate. The async route modules are what this hits. sysmon measures through
the PEP 669 interpreter-wide hooks instead, has no such blind spot, and is more
than twice as fast (in CI, 225s to 95s). Drop the variable and you get a slower
run and a lower figure than CI reports for the same commit.

`concurrency = ["thread", "greenlet"]` is the other way to close the gap, and on
the module it was checked against it recovers the same lines, but it is more than
ten times slower than sysmon and there is no longer a reason to reach for it.

### Before you push

Run `just check`. It runs what the PR's lint (with the node API contract), type
check, backend and front-end jobs run, in this order, and stops at the first
that fails, where CI's separate jobs report every failure at once:

- `just locked` installs the backend venv and `node_modules` exactly from
  `uv.lock` and `package-lock.json`, with the uv CI uses and `npm ci`, and is
  what `just setup` installs with too. It fails when either lock has fallen
  behind its manifest, removes anything installed by hand, and warns when a
  submodule differs from what the branch pins. `npm ci` replaces
  `node_modules` wholesale, so stop `just up` first. `just web` on its own runs
  against whatever `node_modules` holds.
- `just lint`, `just contract --check`, `just typecheck`, `just test-ci` and
  `just web`. `just typecheck` runs pyright over the server's packages (not
  `tests/` or `scripts/`), failing on those `backend/scripts/typecheck.py` holds
  clean and counting errors in the rest; a package joins that list once it
  reads 0.

The Docker build and the compose parity check are left to CI.

The lint gate is pre-commit, not the two ruff commands. `just hooks` (part of
`just setup`) installs it as the clone's git hook, in the shared `.git/hooks`,
and it then runs on the staged files at every commit, in every worktree. The
hook runs through a pre-commit installed as a uv tool, outside every checkout,
so removing or moving a worktree leaves it working in the others. The dead-code
check calls vulture, which `just hooks` installs beside it, by name, so
`uv tool dir --bin` must be on PATH; the ruff-config check needs a `python3` of
3.11 or later. The tools are machine-wide, so they sit at the versions in the
venv of whichever checkout ran `just hooks` last, which are `uv.lock`'s once
`just locked` has run there. The contract check alone runs in the committing
checkout's `backend/.venv`, because it imports the app. CI runs the hooks over
every file, as `just lint` does, since a commit made with `--no-verify` or from
somewhere without the hook skipped it.

It runs `ruff-check`, `ruff-format`, actionlint over the workflows, shellcheck
over the shell scripts (warnings and errors), a dead-code check (vulture),
`ruff-config` twice, once per copy of the shared standard in this repo, and the
node API contract check below. A change can pass `ruff check` and `ruff format`
by hand and still fail CI on dead code.

Touching a node route or one of its models also moves the node API's wire
contract, which is generated rather than written. So does changing a
configuration bound: the schema published for `config` is built from the
validator's own tables, so `backend/services/node_config.py` moves the contract
with no route touched. Regenerate it in the same commit: the hook refuses the
commit otherwise, and CI fails on a file you never edited if it got past:

```bash
just contract
```

That gate is what makes the generated contract trustworthy: the committed file
cannot be edited by hand to match a change, because the next run regenerates it
and notices.

Two traps in the lint run:

- **`--all-files` does not mean all files.** pre-commit enumerates through
  `git ls-files`, so untracked files are skipped silently. `git add` new modules
  and tests first, or a clean run tells you nothing about them.
- **Vulture flags module-level singletons** nothing imports yet, so a module built
  ahead of its callers fails on the instance rather than the class.
  `backend/vulture_whitelist.py` is for names referenced dynamically, not for
  future wiring: omit the instance until something uses it.

## How code ships

CI runs on every PR, on push to `main`, and on demand through
`workflow_dispatch` (`.github/workflows/ci.yml`):

1. Any PR, whatever its base: `backend-tests` (three shards) and
   `backend-coverage` behind them, `lint` (with the node API contract),
   `typecheck`, `web-build` (once per workspace, with the dashboard's tests
   in two shards apart from its other checks), `docker-build`, `env-parity`,
   plus an automated review.
2. Merge to `main` → deploy to **staging** → staging smoke + Playwright E2E → deploy to **production** → prod smoke + Playwright E2E.
   A merge that changes nothing the droplets serve skips that chain, which means
   markdown, and Python whose syntax tree has not moved: a reworded comment or a
   `ruff format` pass ships nothing. `deploy/deploy-scope.py` holds the rules and
   the exceptions, and its tests hold the verdicts.
   Each environment's part of it is a called workflow,
   `.github/workflows/staging-deploy-verify.yml` and
   `.github/workflows/production-deploy-verify.yml`, invoked from one `Staging`
   or `Production` job so that job's concurrency group is held across the
   deploy, both suites and the rollbacks. Adding a deploy or verification step
   means editing those files, not `ci.yml`.
   Both deploys take a rollback point first and roll themselves back when
   they fail after it; the runbook's Environments section has the shape.

So merging to `main` deploys to production automatically. Work on a feature
branch, open a PR, get it green, then merge. Once the deploy has run,
`just verify-deploy <env>` asks that environment whether it worked.

## Things that will bite you

- **A cancelled `Staging` or `Production` job on a burst of merges is expected,
  not a fault.** Only one run may sit pending on each of the `staging-deploy`
  and `production-deploy` groups, so when a third merge arrives while one run
  holds an environment and another is queued for it, the queued one is
  cancelled. `main` is linear, so the run that replaces it deploys a
  superset of what was dropped. What it does mean is that the cancelled
  commit's own run never reaches production: the following run carries it.
  The last merge in a burst has no successor, so check it landed.

- **The CARTO basemap key lives on the droplet, not in this repo.** Every
  deploy appends `/root/.secrets/carto.env` to `./.env` after copying
  `deploy/env.<env>.example`, and `docker-compose.yml` interpolates it into the
  console's `VITE_CARTO_API_KEY` build arg. The file is one line,
  `CARTO_API_KEY=<key>`; create it on a new droplet with
  `install -d -m 700 /root/.secrets` and a `printf` into
  `/root/.secrets/carto.env` (`chmod 600`). It is deliberately not in
  `backend/.env` — Compose reads build args from `./.env` alone, never from an
  `env_file` — and deliberately not committed, because this repo is public and
  a key in its history outlives every rotation. A host without the file still
  deploys; its maps just come back stamped "API KEY REQUIRED".
- **All backend state is in-memory.** A restart loses connected nodes and live
  tracks; state is snapshotted to disk every 60s and restored on boot. Don't
  assume persistence.
- **Submodules.** After pulling, run `git submodule update --init --recursive`
  if `libs/` looks stale or imports fail.
- **The map opens on localhost too.** Each environment has two consoles, and
  the hostname chooses between them. The app (`app`, `staging-app`,
  `test-app`) is the public view of the network, with the real nodes at
  `/map`. The admin console (`admin`, `staging-admin`, `test-admin`, behind
  Cloudflare Access) holds the simulated fleet at `/sim` and the page that
  tunes it at `/sim/physics`, whose save needs an administrator. Both routes
  exist only where the server sets `SYNTHETIC_FLEET_ENABLED` (the test droplet
  and the laptop; staging and production run no simulator), as `/api/auth/me`
  reports. On the dev server that is `admin.localhost:5174/sim`. `map`,
  `staging-map` and the other retired names are Cloudflare redirects into the
  app consoles; `testmap` and `test-testmap` are retired outright, with no
  redirect. `/map` still takes its feed from the hostname: every deployed
  environment (`app`, `staging-app`, `test-app`) is real-only there, and a
  local hostname retains both kinds of node. Tower search has its own SPA in
  tower-finder-service; the laptop overlay sets `TOWER_FINDER_ENABLED=false`,
  and this backend no longer implements `/api/towers`.
- **Config vs runtime config.** `backend/config/` is image-only (baked into the
  Docker image); runtime-editable overrides live under `data/runtime/`. See the
  runbook for the volume-shadowing gotcha.
- **A branch opened before #187 runs no CI at all.** The workflow used to trigger
  on `branches: [main]`, which matches a PR's *base*, so a PR stacked on a feature
  branch got no tests, no lint and no build while the lone green automated-review
  tick made the page read as passing. Stacked PRs opened since run the full matrix,
  but an older branch keeps the old workflow until it is rebased.
- **The compose service is `server`, not `tower-finder`.** Naming a service that
  does not exist fails with `no such service` on *stderr*, so a `grep` over the output
  matches nothing and reads as a clean "no errors in the logs". Run `docker compose ps
  --services` first and trust it over a remembered name.
- **A new per-environment key needs an `env-parity` entry** or CI fails.
- **Actions are pinned by commit, not tag.** Write a new `uses:` as
  `owner/repo@<40-character SHA> # vX.Y.Z`, or `backend/tests/test_workflow_pins.py`
  fails. Dependabot moves the pins weekly. A PR that edits
  `.github/workflows/claude-code-review.yml` gets no automated review, because
  the action refuses to run on a copy that differs from `main`'s.

## Where to go next

- [`docs/architecture.md`](docs/architecture.md) — system overview, data flow, surfaces, storage.
- [`docs/pipeline.md`](docs/pipeline.md) — detection → tracker → geolocator → aircraft JSON.
- [`docs/arc-display.md`](docs/arc-display.md) — how bistatic uncertainty arcs are drawn.
- [`docs/runbook.md`](docs/runbook.md) — production operations, server access, incident response.
- [`docs/alerting.md`](docs/alerting.md) — monitoring, alerts and the outside-in probes.
- [`docs/simulation.md`](docs/simulation.md) — running the fleet simulator.
