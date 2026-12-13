---
title: Fabric REST Client Contract
description: Required transport, retry, long-running-operation, pagination and token behaviour shared by every Fabric REST client in the accelerator
ms.date: 2026-12-13
ms.topic: reference
---

## Purpose

The accelerator calls the Microsoft Fabric REST API from three languages. Every client must
behave identically for the same sequence of HTTP responses, so a throttled, failing, or
hostile response is handled the same way whether a deployment runs from CI, a Fabric
notebook, or the Fabric App backend.

| Client | Location | Status |
| --- | --- | --- |
| PowerShell transport | `scripts/FabricApi.psm1` (`Invoke-FabricRequest`, `Invoke-FabricFileUpload`, `Get-FabricAccessToken`) | Conforms; replays every vector |
| PowerShell resource layer | `scripts/FabricDeployment.psm1` | Built only on `Invoke-FabricRequest` |
| Python | `scripts/fabric_rest.py` (`FabricClient`), standard library only | Conforms; replays every vector |
| TypeScript | `apps/etl-migration-assessment-app/rayfin/functions/src/http/fabric-rest.ts` (`fabricRequest`) on `src/http/fabric-fetch.ts` (`fabricFetch`, `retryPolicy: "fabric-rest"`) | Conforms; replays every vector (`test/fabric-rest-vectors.node.ts`) |

The deployment scripts (`Deploy-FabricArtifacts.ps1`, `Deploy-FabricWorkspace.ps1`,
`Deploy-FabricApp.ps1`, `Invoke-FabricAlm.ps1`, `New-FabricDeploymentPipeline.ps1`) must not
call `Invoke-WebRequest` or `Invoke-RestMethod` for Fabric directly. `notebooks/Deploy_FEMA.ipynb`
loads `scripts/fabric_rest.py` from the staged `fema-deployment-bundle`
(`scripts/build-fema-bundle.mjs` copies it) instead of defining its own HTTP helpers.

## Source of truth

The executable contract is the language-neutral vector file
`tests/fixtures/characterization/fabric-rest-sequences.json`. Each vector lists a request,
the scripted HTTP responses, an optional pinned clock (`now`), and the expected outcome,
request URIs, sleeps, result, and error text. `tests/test_fabric_rest_vectors.py` replays
every vector against both the PowerShell and the Python client, and
`apps/etl-migration-assessment-app/rayfin/functions/test/fabric-rest-vectors.node.ts` replays
it against the TypeScript client (`npm test` in `rayfin/functions`). A behaviour change is
made by adding or updating vectors first; all three replays must stay green.

## Required behaviour

### Transport

1. Each attempt sends exactly one HTTP request with a 60 second timeout.
2. Redirects are never followed. A 3xx response is an error, so the bearer token cannot be
   forwarded to a redirect target.
3. Requests carry `Authorization: Bearer <token>` and `x-ms-fabric-skill: <skill>`. A valid
   `FABRIC_SKILL_TELEMETRY_OVERRIDE` (`^[a-z0-9-]+$`) replaces the skill name.
4. A JSON body sets `Content-Type: application/json`. A POST without a body sends
   `Content-Length: 0`.
5. A 2xx response with an empty body returns null; otherwise the JSON body is parsed.

### Retries

| Method | Retried statuses | Reason |
| --- | --- | --- |
| GET | 429, 500, 502, 503, 504 | Idempotent reads, including operation polls and `/result` reads |
| POST, PATCH, PUT, DELETE | 429, 503 | Fabric did not apply the request; retrying other failures could duplicate a create |

* At most six attempts in total. No sleep follows the final attempt.
* Transport failures (DNS, TLS, connection reset, timeout) are not retried; they surface as
  errors that do not contain the token.

### Retry-After

The delay before a retry, and the long-running-operation poll interval, come from
`Retry-After`:

* Delta-seconds (`[0-9]+`): the value when it is greater than zero, capped at 60. Values too
  large for a 32-bit integer are capped at 60.
* IMF-fixdate HTTP-date (`Wed, 21 Oct 2026 07:28:00 GMT`): the whole seconds until that
  instant, rounded up and capped at 60. The weekday is not cross-checked. Obsolete RFC 850 and
  asctime forms are not parsed.
* Anything else (missing, zero, negative, fractional, past dates, impossible dates such as
  day 32): 5 seconds.

Clients must accept an injected clock so HTTP-date handling is deterministic in tests.

### Errors

* A non-2xx response after retries fails with
  `Fabric request failed (<status>): <body>`.
* The body is truncated to 1000 characters followed by `...`.
* If the response body echoes the bearer token (8 characters or longer), the token is
  replaced with `[REDACTED]` before the message is built. This also applies to failed
  operation details.

### Long-running operations

On a 202 response, unless the caller disables polling:

1. The operation URL is `https://api.fabric.microsoft.com/v1/operations/<id>` when
   `x-ms-operation-id` is present and not blank. The ID must match `^[A-Za-z0-9._-]+$`.
2. Otherwise `Location` is resolved against `https://api.fabric.microsoft.com`. The result must
   use `https`, the host `api.fabric.microsoft.com` (case-insensitive, normalized to lower
   case), the default port (an explicit `:443` is normalized away), and no user info.
   Anything else is rejected before any request is sent to it.
3. A 202 without either header is an error.
4. The poll interval is the bounded `Retry-After` of the 202. Each poll is a GET with the full
   retry policy, and a nested 202 is followed with the same rules.
5. `Succeeded` or `Completed` ends polling. `Failed`, `Cancelled`, or `Deduped` fails with
   `Fabric operation ended in <status>: <detail>`. An empty poll body keeps polling.
6. At most 120 polls, then `Fabric operation timed out in status '<status>'`.
7. With fetch-result, `<operation>/result` is read only after `Succeeded`.

When polling is disabled, the 202 body is returned without validating `Location`.

### Pagination

Collection reads follow `continuationUri` only when it is an absolute `https` URL for the same
scheme, host, port and path as the collection, without user info, and not already visited.
Every page must contain a `value` array. Callers can require a non-empty string
`displayName` on every entry. Violations fail with `Fabric returned an invalid or repeated
<label> page URI`, `Fabric returned an invalid <label> collection`, or `Fabric returned a
<label> entry without a display name`.

### Tokens

* Tokens are never logged or written to files, and only travel in the `Authorization` header.
* Microsoft Entra token requests in `Get-FabricAccessToken` (GitHub Actions OIDC assertion and
  the `oauth2/v2.0/token` call) use a 30 second timeout and at most three attempts. Network
  failures, timeouts, 408, 429, and 5xx are retried after 2 then 4 seconds; other failures
  (for example `invalid_client`) fail immediately. Azure CLI sign-in is not wrapped.

## Resource layer

`scripts/FabricDeployment.psm1` is the only PowerShell resource layer. The Python client
offers the subset the deployment notebook needs.

| Capability | PowerShell | Python |
| --- | --- | --- |
| GUID validation | `Test-FabricGuid`, `Assert-FabricGuid` (canonical 8-4-4-4-12, not all zeros) | `is_fabric_guid`, `assert_fabric_guid` |
| Paginated collection | `Get-FabricCollection` | `iter_collection`, `list_collection` |
| Workspace by name or ID, optional create | `Resolve-FabricWorkspace -CreateIfMissing -CapacityId` | Not needed |
| Item by name or ID, optional create and move | `Resolve-FabricItem -CreateIfMissing -FolderId` | `resolve_or_create_item` |
| Folder path | `Resolve-OrCreateFabricFolderPath` | `resolve_or_create_folder` |
| Create-or-update definition | `Set-FabricItemDefinition` (`Publish-FabricDefinedItem` wraps it for payload files) | `set_item_definition` |
| Read definition | `Get-FabricItemDefinition` | Not needed |
| Definition snapshot and restore | `Backup-FabricItemDefinition`, `Restore-FabricItemDefinition` | Not needed |

### Backup and rollback

`Backup-FabricItemDefinition` saves the `getDefinition` result to
`<folder>/<collection>-<itemId>-<UTC timestamp>.json` with the workspace ID, collection, item
ID, display name and format. `Restore-FabricItemDefinition` validates the snapshot (schema
version, GUIDs, collection name) and posts it to `updateDefinition`, adding
`updateMetadata=true` when the snapshot has a `.platform` part.

`Set-FabricItemDefinition -BackupDirectory` snapshots an existing item before updating it and
restores the snapshot if `updateDefinition` fails. `Deploy-FabricArtifacts.ps1
-BackupBeforeUpdate <folder>` uses this for every updated item and, when any later step of
the run fails (definition readback, Dataflow query validation, or a later item), restores
every definition updated in that run in reverse order. Items created by the failed run are
not deleted. Snapshots contain item source code, so keep the folder outside source control.

## Per-language differences

These differences are intentional and are not covered by the shared vectors:

| Area | PowerShell | Python | TypeScript |
| --- | --- | --- | --- |
| Caller-supplied request host | Not validated; scripts build URIs from constants | Must be `https://api.fabric.microsoft.com` or `https://api.powerbi.com` on the default port without user info | Same as Python |
| Token input | A token string per call | A string or a provider callable invoked per request, with a per-call override (used for Power BI tokens) | A token string per call (`ctx.Tokens.Fabric` in the app) |
| Raw downloads | `Invoke-FabricRequest -OutFile` streams a 2xx body to a file without LRO polling and removes partial files on failure | Not provided | Not provided |
| Uploads | `Invoke-FabricFileUpload` (octet-stream or multipart) | `request(raw_bytes=...)`, `upload_multipart_file` | Not provided; OneLake uploads use `fabricFetch` directly |
| Token acquisition | `Get-FabricAccessToken` | Not provided; the notebook uses `notebookutils` | Not provided; Rayfin supplies per-invocation tokens |
| HTTP methods | GET, POST, PATCH, DELETE | Also PUT (mutation retry policy) | Same as Python |
| Pagination | `Get-FabricCollection` | `iter_collection`, `list_collection` | Not provided; the app reads no Fabric collections |
| Sleep and clock injection | Seconds (`Start-Sleep`), `UtcNowProvider` | Seconds, `clock()` in POSIX seconds | Milliseconds (`sleep(ms)`), `now()` in epoch milliseconds; delays are always whole seconds |
| Redirect check in the vector replay | `MaximumRedirection 0` and `SkipHttpErrorCheck` asserted on every call | Asserted by a unit test of the default urllib transport | `redirect: "manual"` asserted on every call |
| Timeout check in the vector replay | `TimeoutSec 60` asserted on every call | `timeout == 60` asserted on every call | Not asserted; each attempt gets an `AbortSignal.timeout(60_000)` signal, whose presence is asserted |
| Invalid 2xx JSON | Error from `ConvertFrom-Json` | `json.JSONDecodeError` | `FabricRestError` `Fabric returned invalid JSON (<status>): <body>` |

## TypeScript client

The Fabric App functions in `apps/etl-migration-assessment-app/rayfin/functions` provide two
layers:

* `fabricRequest` (`src/http/fabric-rest.ts`) is the contract client: transport, retries,
  `Retry-After`, errors, token redaction and long-running operations exactly as above. It
  replays every vector in `fabric-rest-sequences.json` with an injected `fetch`, sleep and
  clock; no vector is marked not applicable.
* `fabricFetch` (`src/http/fabric-fetch.ts`) returns the raw `Response` and only retries. With
  `retryPolicy: "fabric-rest"` it applies the contract's retry table, six attempts and bounded
  `Retry-After`. Its default `transport` policy is for OneLake DFS and Microsoft Graph, which
  are not Fabric REST endpoints: every method is retried on 429 and 503 only, at most four
  attempts with a 30 second timeout, waiting for `Retry-After` (capped at 60 seconds) or 1, 2
  and 4 seconds of exponential backoff.

Both layers accept an optional `deadlineMs` (default unlimited, and unset in the vector
replay): an overall budget, measured with the injected clock, that clips each attempt's
timeout to the remaining time. A retry wait that would reach the deadline is skipped and the
last response (for `fabricRequest`, its `Fabric request failed` error) is returned. A poll
wait that would reach it fails with `Fabric operation did not finish within the deadline in
status '<status>'`.

The notebook job functions (`src/notebook/assessment-jobs.ts`) call Fabric REST through
`fabricFetch` with the `fabric-rest` policy, a 60 second timeout and `redirect: "manual"`
instead of `fabricRequest`. To stay well within the User Data Function invocation limit,
they make at most 3 attempts within an overall deadline of 90 seconds for start and 60
seconds for status and cancel. They use `fabricFetch` instead of `fabricRequest` because:

* the `jobs/execute` 202 `Location` is a job instance, not an operation, so it is returned to
  the caller unpolled (the `no_lro_poll` behaviour) and its job ID is signed into a
  caller-bound handle;
* failures surface to the browser as `<summary> (HTTP <status>). Reference: <id>`, with the
  upstream body logged server-side only (redacted), instead of the contract's
  `Fabric request failed (<status>): <body>` text.

## Changing the contract

1. Add a vector for the new behaviour, or update the expected outcome of the vector whose
   behaviour intentionally changes, and explain the change in its description.
2. Make the PowerShell and Python clients pass `tests/test_fabric_rest_vectors.py` and the
   TypeScript client pass `test/fabric-rest-vectors.node.ts` (`npm test` in
   `apps/etl-migration-assessment-app/rayfin/functions`).
3. Update this document and, when relevant, the Pester suites in `tests/pester` and
   `tests/test_fabric_rest_client.py`.
