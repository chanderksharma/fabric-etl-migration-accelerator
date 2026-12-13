---
title: Scale-Out Deployment
description: Run stateless API replicas and independently scaled worker replicas over PostgreSQL and Azure Blob Storage
ms.date: 2026-12-13
ms.topic: how-to
---

## When to scale out

The default deployment is one process (`ACCELERATOR_ROLE=all`): it serves HTTP, runs the
queue worker in-process, keeps run state in SQLite, and keeps snapshots and publications
under `ACCELERATOR_STATE_DIR`. Local, desktop, and single-server installs need nothing from
this guide and behave exactly as before.

Scale out when one host is not enough: several **API** replicas behind a load balancer
answer HTTP, and several **worker** replicas claim queued assessment runs and generation
jobs. Every replica is stateless and disposable:

| Concern | Single host | Scaled out |
| --- | --- | --- |
| Runs, queue, caches, audit | SQLite in the state directory | PostgreSQL (`ACCELERATOR_STATE_BACKEND=postgres`) |
| Snapshots and publications | Files in the state directory | Azure Blob Storage (`ACCELERATOR_OBJECT_BACKEND=azure-blob`) |
| State directory | Durable | Per-replica scratch and a bounded object cache |
| Process role | `all` | `api` (HTTP only) and `worker` (queue only) from one image |
| Browser session tokens | Per process | Shared `ACCELERATOR_SESSION_SECRET` |

`ACCELERATOR_ROLE=api|worker` is refused unless PostgreSQL, Blob Storage, and
`ACCELERATOR_SESSION_SECRET` are all configured, so a replica can never silently keep files
or state to itself.

## Configuration

Install the optional clients with `pip install "fabric-etl-migration-accelerator[scale-out]"`.
The container image already includes them (`requirements/scale-out.txt`).

| Variable | Purpose |
| --- | --- |
| `ACCELERATOR_ROLE` | `all` (default), `api`, or `worker`. The image entrypoint also accepts `api`, `worker`, or `migrate` as its argument. |
| `ACCELERATOR_STATE_BACKEND`, `ACCELERATOR_DATABASE_URL` | `postgres` and a `postgresql://` URL (use `?sslmode=require` against Azure). |
| `ACCELERATOR_DB_AUTO_MIGRATE` | Default `false`: replicas refuse to start on an older schema; apply migrations with `tool db migrate` (the image's `migrate` role). |
| `ACCELERATOR_OBJECT_BACKEND` | `azure-blob` to keep snapshots and publications in Blob Storage. |
| `ACCELERATOR_BLOB_ACCOUNT_URL` | `https://<account>.blob.core.windows.net`, authenticated with `DefaultAzureCredential` (managed identity in Azure; set `AZURE_CLIENT_ID` for a user-assigned identity). Preferred. |
| `ACCELERATOR_BLOB_CONNECTION_STRING` | Development and Azurite only. Never logged. |
| `ACCELERATOR_BLOB_CONTAINER` | Container name, default `accelerator`. Created on first use when the identity may create it. |
| `ACCELERATOR_SESSION_SECRET` | 32+ random bytes shared by every replica. |

## Storage layout

All object keys are relative, `/`-separated, and validated before use: empty, `.`, and
`..` segments, backslashes, control characters, absolute names, and segments ending in a
dot or space are rejected, and blob names returned by a listing are validated again.

```text
snapshots/<snapshot_id>/<index><ext>             one staged workflow file
snapshots/<snapshot_id>/<index><ext>/<path>      each file of a staged IDMC export directory
snapshots/<snapshot_id>/<index><ext>.tree.json   that directory's file list and tree digest (written last)
publications/<run_id>/<digest>/<path>            each file of a content-addressed publication
publications/<run_id>/<digest>/publication-manifest.json   the manifest (written last)
```

The same keys map one-to-one onto the single-host state directory
(`<state_dir>/snapshots/...`, `<state_dir>/publications/...`).

Integrity is end to end:

* Every upload records the content SHA-256 as blob metadata, sends a transactional MD5
  per request, and stores the whole-blob `Content-MD5` property. A staged file that no
  longer matches the digest discovery recorded is refused before upload.
* Every download streams into a temporary sibling, is hashed, and is renamed into place
  only when it matches the snapshot's (or manifest's) SHA-256. A worker additionally
  re-hashes each workflow file before a run starts, discards a damaged cache copy, and
  fetches it once more before failing the run with "Confirmed snapshot changed".
* A publication is materialized file by file against its manifest, then checked with the
  same `check_tree` and deterministic ZIP code as a local publication, so archives and
  digests are byte-identical to single-host ones.
* Retries (exponential, 5 attempts) and connection and read timeouts come from the Azure SDK
  pipeline. Large objects are never held in memory.

## Request flow

1. An **API** replica receives an upload or SharePoint folder, stages it in a private
   temporary directory, discovers workflows, copies them into its object cache, verifies
   their digests, uploads them, and records the snapshot with object keys (not local
   paths) in PostgreSQL.
2. `POST /api/runs` queues the run in PostgreSQL.
3. A **worker** replica claims it, resolves each key to its own cache directory, downloads
   and verifies missing files, and assesses them.
4. Publishing uploads every artifact and then the manifest. Any replica can verify,
   download, or dispatch a publication; it materializes and re-verifies it first.

Per-request scratch (candidate packages, previews, deployment plans) stays in the replica's
state directory, as does `ACCELERATOR_ARTIFACT_DIR` output of the synchronous
`POST /api/runs/{id}/generate`; treat that as ephemeral and use publications for anything
that must survive a replica.

## Retention

The retention pass (`tool gc`, or the scheduled pass that exactly one worker runs per
interval under a PostgreSQL advisory lock) first deletes aged runs and snapshots from
PostgreSQL, then sweeps Blob Storage:

* `snapshots/<id>/` groups whose snapshot row no longer exists;
* `publications/<run_id>/` groups whose run no longer exists, and publications whose upload
  never completed (no manifest).

Only groups whose newest object is more than 24 hours old are swept, so a preview or
publication still being uploaded by another replica is never deleted. The report includes
`objects_deleted` and `object_cache_entries_deleted`.

Each replica's object cache (`<state_dir>/object-cache`) is bounded to 2 GiB: entries not
used for 30 minutes are evicted least-recently-used first while the cache is over the
bound, entries idle for 7 days are always evicted, and abandoned staging directories are
removed after a day. Every replica prunes its own cache at most every 5 minutes after it
stages or downloads something, and again during retention passes.

## Run locally with Docker Compose

`docker-compose.scale.yml` runs PostgreSQL 16, Azurite, a one-shot `migrate` job, two API
replicas, and two workers from one locally built image. It requires secrets from the
environment and contains none:

```powershell
docker build -t fabric-etl-migration-accelerator:local .
$env:POSTGRES_PASSWORD = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(24))
$env:ACCELERATOR_SESSION_SECRET = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
$env:ACCELERATOR_API_TOKEN = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
$env:AZURITE_ACCOUNT_KEY = [Convert]::ToBase64String([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
docker compose -f docker-compose.scale.yml up -d
docker compose -f docker-compose.scale.yml ps   # api and worker report healthy
```

The API replicas listen on `127.0.0.1:8050` and `127.0.0.1:8051`. API health checks call
`/readyz`, which fails while PostgreSQL or the blob container is unreachable; worker
health checks run `tool worker --healthcheck` against the heartbeat file the queue loop
touches.

## Deploy to Azure Container Apps

[`deploy/azure/main.bicep`](../../deploy/azure/main.bicep) creates:

| Resource | Configuration |
| --- | --- |
| User-assigned managed identity | Storage Blob Data Contributor on the container only, Key Vault Secrets User on the vault, optional AcrPull on the registry |
| Virtual network | Delegated subnets for the Container Apps environment (with a `Microsoft.Storage` service endpoint) and PostgreSQL |
| Azure Database for PostgreSQL Flexible Server 16 | Delegated subnet and private DNS zone, no public access, zone-redundant HA, Microsoft Entra administrators enabled |
| Storage account | `allowSharedKeyAccess: false`, no public blob access, TLS 1.2, network rules allowing only the apps subnet, soft delete, private `accelerator` container |
| Key Vault | RBAC authorization, purge protection; holds the session secret and the database URL |
| Container Apps `api` | `args: [api]`, external HTTPS ingress, HTTP-concurrency scale rule, `/livez` and `/readyz` probes |
| Container Apps `worker` | `args: [worker]`, no ingress, KEDA `postgresql` scale rule on queued and running runs plus generation jobs, 120 s termination grace |
| Container Apps job `migrate` | Manual trigger, `args: [migrate]` |

No secret value is in the template or the parameters file. The bootstrap PostgreSQL
administrator password is a `@secure()` parameter supplied at deployment time.

```powershell
az group create -n rg-etl-accelerator -l westeurope
Copy-Item deploy/azure/main.parameters.example.json main.parameters.json   # edit values
az deployment group create -g rg-etl-accelerator -f deploy/azure/main.bicep `
  -p main.parameters.json -p postgresAdminPassword=$(Read-Host -AsSecureString | ConvertFrom-SecureString -AsPlainText)

# Create a least-privilege application role in PostgreSQL, then store the secrets:
az keyvault secret set --vault-name <keyVaultName> -n accelerator-session-secret `
  --value ([Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)))
az keyvault secret set --vault-name <keyVaultName> -n accelerator-database-url `
  --value "postgresql://<app-role>:<password>@<postgresHost>:5432/accelerator?sslmode=require"

az containerapp job start -g rg-etl-accelerator -n <namePrefix>-migrate

# Container Apps resolves Key Vault references when a revision starts. Revisions created
# before the secrets existed fail to provision; restart them once the secrets are set.
foreach ($app in '<namePrefix>-api', '<namePrefix>-worker') {
  $revision = az containerapp show -g rg-etl-accelerator -n $app --query properties.latestRevisionName -o tsv
  az containerapp revision restart -g rg-etl-accelerator -n $app --revision $revision
}
```

Before the first deployment, push the image to the registry and register the API's
Microsoft Entra application (see
[Server identity and authorization](installation.md#server-identity-and-authorization)).
Set `oidcIssuer` and `oidcAudience`; the static API token is disabled.

## Operations and limits

* `/metrics` (with `ACCELERATOR_METRICS=1`) exposes `accelerator_queue_depth`; the worker
  KEDA rule reads the same counts directly from PostgreSQL.
* Scaling workers in stops them gracefully: a worker stops claiming and finishes or hands
  back its lease within `tool worker --drain-seconds` (default 25, inside the 120-second
  termination grace). A run interrupted mid-flight is reclaimed after its lease expires.
* API and worker replicas fail fast while the schema is behind; run the `migrate` job (or
  `tool db migrate`) on upgrade, and check with `tool db status` (exit 1 when a migration
  is pending).
* The application connects to PostgreSQL with a password role; Microsoft Entra token
  authentication for the application is not implemented yet. Key Vault and Storage use
  the managed identity.
* Key Vault and the Storage account keep public endpoints protected by RBAC and network
  rules respectively. Add private endpoints if policy requires them.
* The worker's object cache size, idle thresholds, and the 24-hour sweep grace are fixed
  constants in `accelerator.runtime.objects`.
