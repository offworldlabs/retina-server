# retina-server

This repo powers RETINA, a passive-radar system: receiver nodes detect aircraft
from reflections of broadcast transmitters, and the backend turns those
detections into live tracks shown on a web map. Its surfaces are the live map
and the admin dashboard.

> **New here?** Start with [`ONBOARDING.md`](ONBOARDING.md) for the full picture
> and local setup, and [`docs/architecture.md`](docs/architecture.md) for how the
> pieces fit together.

## Illuminator search

Finding a suitable broadcast illuminator near a receiver is **tower-finder-service**,
a separate repo and container. It owns both halves: the API (`/api/towers`,
`/api/elevation`, `/api/config`, `/api/geocode`) and the UI, which it serves itself
on `towers.retina.fm` through its own edge.

What remains here is the proxy seam. `api.retina.fm/towers` forwards to the
service for callers that want a clean public API name, and the other vhosts
still forward `/api/towers`, `/api/elevation`, `/api/config` and `/api/geocode`
so that a request arriving at one of them reaches the single implementation
rather than a 404 from this backend.

## Project Structure

```
backend/          Python API (FastAPI)
dashboard/        The console, live map included (React/Vite)
packages/shared/  Code the console shares, imported as @retina/shared
e2e/              Playwright suite run after each deploy
docs/             Architecture, pipeline, runbook, simulation, arc-display
libs/             Git submodules
  retina-geolocator/   Bistatic passive radar geolocation solver
  retina-tracker/      Multi-target Kalman tracker with anomaly detection
  retina-custody/      Chain-of-custody signing for node detections
  retina-analytics/    Coverage and detection analytics
  retina-simulation/   Synthetic node fleet and world model
```

## Quick Start

### Clone (with submodules)

```bash
git clone --recursive https://github.com/offworldlabs/retina-server.git
cd retina-server

# If already cloned without --recursive:
git submodule update --init --recursive
```

### Backend

```bash
just setup
```

That is the supported path: it initialises the submodules, builds the backend venv
with `uv`, installs all five `libs/` packages editable, seeds `backend/.env` from
the example, applies the database migrations (`backend/data/users.db` does not
exist yet on a fresh clone, and `create_all` no longer builds it outside the test
suite), installs the web dependencies, one `npm ci` at the root for the
console, the shared package and the browser suite together, and installs
pre-commit and vulture as machine-wide uv tools and the clone's git hook
through that pre-commit, which every worktree of the clone shares. Install all five even if you only
care about tower search: `retina-simulation` imports the other four, so a partial
install fails at import time rather than at use.

Then either run the whole local stack:

```bash
just up      # uvicorn + synthetic fleet + Vite, with hot reload
just status  # what is alive
just down    # stop it
```

or just the API on its own:

```bash
cd backend && .venv/bin/uvicorn main:app --reload
```

The API runs at `http://localhost:8000`, with its reference at `/` (published at
`https://api.retina.fm`) and the whole schema at `/api/admin/openapi.json`. The tower
search is not part of this process: run tower-finder-service (its own repo and
container) if you need `/api/towers`, `/api/elevation`, `/api/config` or
`/api/geocode` locally.
The console, live map included, does not need it.

#### Database migrations

The schema is owned by Alembic (`backend/migrations/`). `create_all` runs only
in the test suite, which sets `RETINA_SCHEMA_SOURCE=create_all`; everywhere else
migrations are applied on every start, by `just up` locally (`just migrate` runs
it on its own) and by `deploy/start.sh` on every container boot. Pulling a branch
that adds a revision therefore needs nothing extra.

To change the schema, edit the models, then:

```bash
just new-migration "what changed" additive   # or destructive
just migrate
```

`new-migration` numbers the revision one past the highest on this tree,
`origin/main` and every other open pull request, since a number is taken once
an open pull request adds it, not when it merges: open yours early, or another
branch cannot see your number. Its own pull request is left out, so a revision
regenerated after `alembic downgrade -1` and deleting the file keeps its number
where it can. It needs `gh` signed in for the pull requests, and refuses on a
tree missing any of `origin/main`'s revisions. It then runs `just migrate` and
autogenerates the revision against the dev database, which Alembic refuses
unless it is at this tree's head. The second argument is the revision's
rollback safety (see `docs/runbook.md`, "Declaring a revision's rollback
safety"), which it writes into the file. Run by hand from `backend/` (without
`gh`, say), the same revision is
`RETINA_ENV=dev .venv/bin/python -m alembic -x rollback_safety=additive revision --autogenerate --rev-id <number> -m "what changed"`;
without `-x rollback_safety=` Alembic writes a `TODO` placeholder that
`tests/test_migrations.py` refuses. Review the generated file
before committing. Anything other than `create_table` must go through
`op.batch_alter_table`, because SQLite cannot `ALTER`. `RETINA_DB_PATH` points
Alembic at a scratch file if you want to try a migration without touching
`backend/data/users.db`.

A distinct number does not stop two open branches chaining from the same head.
Whichever lands second has to rebase, point its `down_revision` at the other's,
and renumber if its number now sorts first; `tests/test_migrations.py` fails
until it does, but only once both are in one tree.

### The console

`just setup` already installed the dependencies, and `just up` runs this alongside
the backend. To run it on its own:

```bash
npm run dev -w dashboard
```

Opens at `http://localhost:5174` on the live map; the admin console is at
`http://admin.localhost:5174`. API calls are proxied to the backend during development.

## API

### The v1 node API

The endpoints under `/v1/nodes`, which receiver nodes and desktops talk to, are a
versioned wire contract, published at [`contracts/nodes-v1.openapi.yaml`](contracts/nodes-v1.openapi.yaml).
The node client and the conformance harness are independent implementations of
it, so it is the one part of this API with consumers holding a pinned version.

That file is **generated, not written**. It comes from the routes and the
Pydantic models, and CI regenerates it and fails when it differs from what is
committed, which is what stops the file being edited to match a change instead of
the change being noticed. Change a node route, then:

```bash
just contract
```

and commit the result alongside. Behaviour a schema cannot carry (whether a
refusal may be retried, and whether retrying can ever help) is annotated onto
the routes as `x-retry` and `x-terminal`, and the vocabulary is defined in the
contract's own description. A breaking change raises `NODE_API_VERSION` in
`backend/routes/nodes.py`.

### `GET /api/towers`, `GET /api/elevation`, `GET|PUT /api/config`, `POST /api/geocode`

Answered by **tower-finder-service**, not by this backend. nginx proxies all
four to that service on every vhost that answers `/api/` (see
`deploy/nginx/snippets/towers-proxy.conf` and the `TOWER_FINDER` conditional in
`deploy/nginx/nginx.conf.template`); this repo keeps the SPA that calls them and
the routing, and no longer keeps a second implementation of the search, the
ranking engine or the Maprad/FCC clients. Parameters, response shape and the
ranking rules are documented in the tower-finder-service repo, which owns them.

The contract those routes must honour before a vhost is pointed at the service
is asserted by `deploy/tower-contract.sh`, run from CI and from the smoke tests.

## Tech Stack

- **Backend:** Python 3.11+, FastAPI, httpx
- **Frontend:** React 18, Vite, Leaflet
- **Tower search:** tower-finder-service (Maprad.io GraphQL, ACMA RRL, FCC ULS, ISED SMS)

## License

Copyright (C) 2026 Offworld Labs

This program is free software: you can redistribute it and/or modify it
under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or (at your
option) any later version.

This program is distributed in the hope that it will be useful, but
WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU Affero
General Public License for more details.

The full licence text is in [LICENSE](LICENSE).
