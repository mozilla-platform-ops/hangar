# CLAUDE.md

Hangar is the RelOps fleet dashboard — a FastAPI backend + React/TypeScript frontend aggregating data from Taskcluster, SimpleMDM, Puppet (GitHub), and Google Sheets to give visibility into the Mozilla macOS CI worker fleet (~400 Mac minis across MDC1).

Production URL: **https://hangar.relops.mozilla.com** (GCP Cloud Run, IAP-protected)

## Stack

- **Backend**: FastAPI, SQLAlchemy, PostgreSQL 16, Python 3.11+
- **Frontend**: React 19, TypeScript, Vite, Tailwind CSS
- **Infra**: GCP Cloud Run + Cloud SQL, provisioned via Terraform in `terraform/`
- **CI/CD**: Cloud Build (`cloudbuild.yaml`) — pushes to `main` trigger a build and deploy

## Local dev

```bash
cp .env.example .env          # fill in API keys
docker compose up -d db       # start postgres
cd frontend && npm install && npm run dev   # frontend on :5173, proxies API to :8000
# in another terminal:
docker compose up backend     # backend on :8000 with --reload
```

Frontend dev server proxies `/api/*` to `:8000` via `vite.config.ts`. No need to rebuild the frontend to iterate on the backend.

To run the full built app locally (mirrors prod):

```bash
cd frontend && npm run build
docker compose up
```

## Key file locations

| Area | Path |
|---|---|
| FastAPI app | `backend/app/main.py` |
| API routes | `backend/app/api/{workers,fleet,alerts,prs,reprovision}.py` |
| Sync schedulers | `backend/app/sync/{taskcluster,simplemdm,puppet,google_sheets,scheduler}.py` |
| DB models | `backend/app/models.py` |
| Config/env | `backend/app/config.py` |
| Reprovision allowlist | `backend/app/reprovision_access.py` (CODEOWNERS-gated) |
| Frontend pages | `frontend/src/pages/` |
| Frontend components | `frontend/src/components/` |
| API client | `frontend/src/api.ts` |
| Terraform | `terraform/` |

## Infrastructure (GCP)

Hangar runs in its own project, **`relops-dashboard`** (distinct from `relops-bootstrap`), `us-central1`.

| Resource | Value |
|---|---|
| Cloud Run service | `hangar` |
| Cloud Run direct URL | blocked — ingress is `INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER`, so the direct URL 404s; all traffic goes through the LB |
| Load balancer IP | `34.54.129.77` (`hangar.relops.mozilla.com`) |
| Cloud SQL | `hangar-db` (Postgres 16, private IP via VPC connector, `ENCRYPTED_ONLY` SSL) |
| Artifact Registry | `us-central1-docker.pkg.dev/relops-dashboard/hangar` |
| IAP OAuth client id | `488152629256-83ivupuuj3gtrbl9s1minapsv9bq0td5.apps.googleusercontent.com` (client *secret* is not committed — see Secrets) |
| IAP service account | `service-488152629256@gcp-sa-iap.iam.gserviceaccount.com` |

**Auth**: Cloud IAP at the load balancer restricts access to `@mozilla.com` Google accounts (`iap_authorized_members` defaults to `["domain:mozilla.com"]`). All human auth happens upstream at the IAP LB before traffic reaches Cloud Run; no GCP access is required to use the app. The OAuth consent screen is **External** (the project isn't in Mozilla's Workspace org; the `domain:mozilla.com` restriction still enforces @mozilla.com-only).

**Invoker IAM**: `roles/run.invoker` is Terraform-managed via an authoritative `google_cloud_run_v2_service_iam_binding.hangar_invoker` (`iam.tf`) with the IAP service account as the only member (the previous stray `allUsers` grant was removed 2026-06-30).

## Terraform

State is **local** (`terraform/terraform.tfstate`); `terraform.tfvars` is gitignored. Both hold secrets (DB DSN, IAP secret) — handle with care. Moving state to a GCS backend is a known security follow-up.

```bash
gcloud auth application-default login
cd terraform
terraform plan     # uses terraform.tfvars automatically
terraform apply    # IAP OAuth creds must be passed at apply time (below)
```

- `iap_oauth2_client_id` / `iap_oauth2_client_secret` and `db_password` are passed via `-var` / `TF_VAR_*` at apply time (or in the gitignored tfvars), never committed.
- `run.tf` has `lifecycle { ignore_changes = [template[0].containers[0].image, ...] }` — **Terraform manages config, Cloud Build manages the running image**; they don't step on each other.
- Cloud SQL gotcha: `require_ssl=true` maps to `TRUSTED_CLIENT_CERTIFICATE_REQUIRED`; the instance uses `ssl_mode = "ENCRYPTED_ONLY"` instead.

Key files: `main.tf` (providers, VPC, VPC Access Connector), `run.tf` (Cloud Run + secret volume mounts), `sql.tf` (Cloud SQL), `lb.tf` (LB, IAP, Cloud Armor OWASP + rate limit, SSL cert), `iam.tf` (SAs + IAM), `secrets.tf` (Secret Manager), `variables.tf`.

## Secrets

`.env.example` lists all variables. In production, secrets are injected from **GCP Secret Manager** (project `relops-dashboard`) as volume mounts (not env vars); Google creds mount at `/run/secrets/google/`. See `terraform/secrets.tf`.

| Secret | Status |
|---|---|
| `hangar-db-url` | real (full Postgres DSN; password rotated off `placeholder` 2026-06-30, version 2) |
| `hangar-simplemdm-api-key` | real |
| `hangar-tc-client-id` / `hangar-tc-access-token` | placeholder (TC public GraphQL needs no auth) |
| `hangar-google-sheets-id` / `-export-sheet-id` / `-credentials-json` | placeholder (Sheets not yet configured) |

The **IAP OAuth client secret** and **db_password** are *not* in Secret Manager — they're Terraform `-var` inputs, and their values live in **1Password** (search "hangar IAP").

## CI/CD

`cloudbuild.yaml` at repo root builds the frontend → builds/pushes the Docker image to Artifact Registry → deploys to Cloud Run, on push to `main`.

```bash
# manual trigger
gcloud builds triggers run 534ffaaf-fd52-48fa-be26-fcb52b1bb905 --branch=main
# deploy a specific image directly (bypasses Cloud Build)
gcloud run services update hangar --region=us-central1 \
  --image=us-central1-docker.pkg.dev/relops-dashboard/hangar/backend:<sha>
```

## Backend dependencies

`backend/requirements.in` is the **source of truth** (loose `>=` constraints, human-edited). `backend/requirements.txt` is **generated** from it — fully pinned with hashes — and the Dockerfile installs it with `--require-hashes`, so builds are reproducible and a tampered artifact fails rather than installs.

**Never hand-edit `requirements.txt`.** To change a dependency, edit `requirements.in` and regenerate from `backend/`:

```bash
uv pip compile requirements.in -o requirements.txt --generate-hashes \
  --python-version 3.11 --python-platform x86_64-unknown-linux-gnu
```

The `--python-version` / `--python-platform` flags target the runtime image (`python:3.11-slim`, linux/amd64), not your laptop — omit them on macOS and you resolve the wrong platform wheels for `psycopg2-binary` and `uvloop`.

CI's `image (docker build)` job installs this set on every PR, so a bad regeneration fails there rather than at deploy time.

> Dependabot's `pip` ecosystem may propose edits directly to the generated `requirements.txt`. If one lands that strips or mismatches hashes, the `image` job catches it — treat such a PR as "bump `requirements.in` and regenerate" instead of merging as-is.

## Backend tests

`backend/tests/` (pytest), run by CI's `backend (pytest)` job. Dependencies are
`backend/requirements-dev.in` → `requirements-dev.txt`, which pulls in the **pinned**
`requirements.txt` verbatim so tests run against prod's exact versions, then adds pytest.
Regenerate the same way as the runtime set:

```bash
uv pip compile requirements-dev.in -o requirements-dev.txt --generate-hashes \
  --python-version 3.11 --python-platform x86_64-unknown-linux-gnu
```

Run them from `backend/` (`pytest.ini` puts it on `sys.path`, so tests import `app.*`):

```bash
uv venv .venv && uv pip install --require-hashes -r requirements-dev.txt && pytest -q
```

Keep them dependency-light — pure functions and in-memory SQLite, no Postgres and no
network — so the gate stays fast and can't fail for environmental reasons.

## Sync system

Background threads run on configurable intervals (env vars `SYNC_INTERVAL_*`); `scheduler.py` coordinates them and individual sync modules pull from external APIs and upsert into Postgres. Manual trigger: `POST /api/sync/run`. Cloud Run runs `min-instances=1` so the scheduler stays alive for continuous syncs.

Cloud Run can scale to 3 instances, each with its own scheduler, so the DB-writing syncs are coordinated through Postgres advisory locks (`sync/leader.py`). One instance holds the **leader** lock and only it runs scheduled and startup syncs; if it dies, its session closes and the next tick on another instance takes over. A manual sync runs on whichever instance it lands on, but takes a **per-source** lock, so it skips a source already running elsewhere. The cache warmer (`_run_pool_sources_warm`) is deliberately not gated: each instance has its own in-process cache. Add a new sync to `SOURCES` in `scheduler.py`, not as a bare `add_job`, or it runs once per instance.

## Database

Schema is managed by **Alembic** (`backend/migrations/`). On startup `init_db()` runs `app/migrate.py`, under an advisory lock so concurrently starting instances migrate one at a time:

1. A pre-Alembic database (has `workers`, no `alembic_version`) gets the old add-missing-columns pass once and is **stamped** at baseline `0001`.
2. `alembic upgrade head`.
3. The live schema is compared with the models and every difference is logged as `Schema drift` (a warning; startup continues). Columns the old `ALTER` path added can lack `NOT NULL`, indexes, or the right type (`LargeBinary` became `TEXT`); fix drift with a migration.

**Changing a model requires a migration**; `tests/test_migrations.py::test_migrations_match_models` fails CI otherwise. From `backend/`, against a local Postgres (`docker compose up -d db`):

```bash
alembic upgrade head                                  # bring the local DB to head first
alembic revision --autogenerate -m "add worker_events table"
```

Read the generated file before committing: autogenerate misses renames (it emits drop + add, losing data) and data backfills. Keep migrations portable (no Postgres-only types) so the SQLite test suite can run them.

## Worker pools

The pools monitored live in `backend/app/sync/taskcluster.py`: `HW_WORKER_POOLS` (`releng-hardware`) plus `SCRIPTWORKER_POOLS` (`scriptworker-prov-v1`), joined as `ALL_WORKER_POOLS`.

The list is **hardcoded**, so a pool that exists in TC but is missing here is invisible to the sync. Cross-check against `/api/queue/v1/provisioners/releng-hardware/worker-types`; listing a pool that does not exist is harmless (TC returns an empty worker list).

Two things to know when a host moves pools: TC leaves its old registration behind, parked with a far-future `quarantineUntil` and a frozen `lastDateActive`, so the host is returned by **both** pools; and a pool can return a **partial listing with no error at all** (observed record totals swing by ~25 per cycle). The sync therefore picks one winning record per host up front (`_record_rank`) and never regresses `tc_last_active` to an older value, because writing the parked record makes a busy worker flap `missing_from_tc` on and off.

### `worker_pool` is sticky — a label is not membership

`sync/puppet.py` clears only `puppet_role` when a host leaves `inventory.d`; the TC, MDM and
sheets syncs only ever *backfill* `worker_pool`. So a host pulled from a pool keeps that
pool's name **forever** (the `macmini-m2` builders dropped from `gecko-3-b-osx-arm64` in 2025
still carry it). Any count that claims pool membership must go through
`Worker.counts_toward_pool` — or `models.exclude_non_pool_members()` for a query — which
drops hosts in a non-production SimpleMDM group (`EXCLUDED_MDM_GROUPS`) and retired pools
(`DECOMMISSIONED_POOLS`). Skipping it reports phantom workers: the pinned-pool card read 9
for `gecko-3-b-osx-arm64` against a real 6. Pinned by `tests/test_pool_membership.py`.

Hosts with no label at all stay counted, bucketed as `"unknown"`, so fleet-wide totals still
sum to the fleet size. The one deliberate exception is `consolidation_analysis`, whose job is
to surface defective/spare hosts under the pool they were pulled from.

## Reprovision action

`backend/app/api/reprovision.py` is the IAP-gated control surface for reprovisioning a worker (the destructive steps run in the on-VPN `reprovision` CLI / on-network runner — Hangar can't reach MDC1). Access is limited to the emails in `reprovision_access.py`, which is **CODEOWNERS-gated** (`.github/CODEOWNERS`) so the allowlist can't be widened without review.

## Key architectural decisions

- **IAP at the LB**: all auth happens at the load balancer before traffic reaches Cloud Run.
- **VPC Access Connector**: Cloud Run reaches Cloud SQL over private IP (no public IP on the DB).
- **Secrets as volume mounts**, not env vars.
- **`lifecycle { ignore_changes }` on the Cloud Run image**: Terraform owns config, Cloud Build owns the image.
- **Multi-stage Dockerfile**: Node builds the React SPA, Python serves it via FastAPI `StaticFiles`.
- **Responsive layout**: sidebar collapses to a hamburger drawer < 768px (logic in `Layout.tsx`).

## Branding

Brand kit in `hangar-brand-kit.html`. Tailwind uses `brand-*` tokens: `brand-900` #042C53 (Midnight), `brand-600` #185FA5 (Primary), `brand-500` #378ADD (Sky), `brand-300` #85B7EB (Lift), `brand-100` #B5D4F4 (Haze), `brand-50` #E6F1FB (Cloud). Fonts: **DM Sans** (UI) + **DM Mono** (pool names, hostnames, code).
