# Execution evidence in Runs

Runs can display execution observations even when no Result exists. Explicit
offline import remains available; an optional Collector can also read GitLab
and automatically save observations. Neither path submits or retries a job,
contacts a scheduler, or modifies existing Results. Automatic tracking is off
unless explicitly configured and started.

## Meaning of the displayed states

- Submission remains the recorded acceptance decision, not completion.
- CI observed is GitLab's pipeline state at the supplied observation time.
- Unfinished jobs lists observed job stages and states, without inferring a
  stage from a job name. Pipeline state does not establish computation success.
- Compute job ID, start, state and exit code require explicit compute evidence.
  A Runner wait timeout alone does not establish whether computation started
  or ended. Use `null` / `unknown` when not confirmed.
- Stored Results uses the existing, separate Result association. A successful
  delivery job alone never establishes Result storage.

Observation and import timestamps are separate. These are historical snapshots,
not live monitoring. Missing evidence, unavailable storage and unknown compute
facts are distinct. The details page shows at most the latest 20 observations;
older observations remain in encrypted storage. No automatic expiry is applied.

## Explicit import

An existing initialized encrypted CX metadata database and its key file are
required. The importer never initializes, migrates or falls back to plaintext
storage. No schema update or Result index rebuild is necessary.

Run either `python -m result_server.execution_evidence --plan PLAN --input INPUT`
from the repository root, or `python result_server/execution_evidence.py ...`.
Both files must follow the existing private-input rules (private directory,
owner-only regular file, no symlink). The plan has exactly these path fields:

```json
{
  "database": "/private/cx/metadata.db",
  "key_file": "/private/keys/cx.key",
  "artifact_database": "/private/cx/artifacts.db"
}
```

`artifact_database` is optional when the standard sibling filename is used.
Paths must be absolute. Never put key values, tokens, cookies, raw traces or
environment dumps in the plan or evidence. CLI failures report a fixed status,
not exception text, paths, SQL or document contents.

## Observation format, version 1

The input is a normalized observation, not an unfiltered GitLab API response or
an arbitrary `execution.json`. A trusted administrative producer must select
the listed facts from saved pipeline/job observations and execution or Runner
records. It must not fill gaps from a Result's absence or a job's name.
The optional Collector described below performs this selection for supported
structured artifacts. It never imports raw job traces.

For an explicitly reviewed historical record, optional `basis` can be
`saved_record_review` (default: `direct_observation`). In this mode `observed_at`
is the time the saved records were reviewed, not the original API retrieval or
computation time. The UI labels it as a review. Pipeline status may be `unknown`,
job name/stage may be `null`, and compute `observed_at` may be `null` when those
facts were not retained. Compute state, start and exit consistency rules still
apply. Do not infer pipeline success from successful jobs or reuse the review
time as an unknown historical compute observation time. This is an additive
input format change; encrypted storage and schema are unchanged.
Direct observations take precedence over saved-record reviews for the current
snapshot, regardless of review time. Reviews still remain in observation history.
Import reviews only after selecting a reader that supports this format. Older
strict readers cannot display review entries; unchanged database schema does
not make these observations readable by an older application. Preserve a
compatible reader when restoring or rolling back after review import.

```json
{
  "version": 1,
  "source": "manual",
  "record_id": 1,
  "project": "gitlab.example.org/team/benchmark",
  "pipeline_id": 42,
  "observed_at": "2026-11-20T01:00:00Z",
  "pipelines": [
    {
      "project": "gitlab.example.org/team/benchmark",
      "id": 42,
      "parent": null,
      "status": "failed"
    }
  ],
  "jobs": [
    {
      "project": "gitlab.example.org/team/benchmark",
      "pipeline_id": 42,
      "id": 90,
      "name": "wait-for-compute",
      "stage": "run",
      "phase": "queue",
      "status": "failed",
      "compute": {
        "scheduler": "batch",
        "job_id": "12345",
        "started": null,
        "status": "unknown",
        "exit_code": null,
        "source": "runner_record",
        "observed_at": "2026-11-20T00:59:00Z"
      }
    }
  ]
}
```

All shown fields are required. Use `compute: null` when no compute record is
available. A job may additionally contain `computations`, a list of at most 64
compute records, with `compute: null`; this avoids collapsing several scheduler
jobs into one. An explicitly recorded execution without a scheduler ID uses
`job_id: null`, not a fabricated ID. Optional `compute_error` is a fixed artifact
read/validation error code, separate from GitLab and compute status.
`source` is `manual` or `runner`; `record_id` is the positive ID in
that submission-history table. IDs from the two tables remain distinct.

Pipeline/job status is one of `created`, `waiting_for_resource`, `preparing`,
`pending`, `running`, `success`, `failed`, `canceled`, `skipped`, `manual`,
`scheduled`. `phase` is an explicit classification from the producer:
`unknown`, `generation`, `build`, `submission`, `queue`, `compute`, `delivery`.
It is not used to guess missing lifecycle facts.

Compute status is `unknown`, `queued`, `running`, `completed`, `failed`,
`canceled`, or `timeout`. `started` is true, false or null. `running` and
`completed` require true; an exit code also requires a recorded start.
`source` is `execution_record`, `runner_record` or `scheduler_record`, identifying
the evidence class. The job/pipeline IDs identify its GitLab context. Imported
facts are assertions by the trusted producer, not independently verified claims.
Do not copy a Runner's own timeout into compute status without compute evidence.

Each child pipeline carries an explicit `parent: {"project": ..., "id": ...}`.
All pipelines must connect to the recorded root, with no cycles or duplicates.
Every job must belong to one of these pipelines. A host-qualified project is
mandatory at every level; equal pipeline/job numbers on different hosts or
projects do not establish identity. URLs are constructed from validated
identities, never accepted from the input.

The root must exactly match an existing submitted, non-preview history record.
Unknown fields, duplicate JSON keys, control characters, unsafe project paths,
invalid types, disconnected graphs and contradictory start facts are rejected.
Limits: 1 MiB input, 128 pipelines, 1,024 jobs, 160 characters per job name or
stage, 512 per project, 128 per compute job ID. Timestamps require an explicit
timezone and are normalized to UTC. Compute observations cannot follow their
enclosing observation.

## Consistency and access

Import uses one transaction for history binding, immutable observation insertion
and latest-observation update. Re-importing the same observation is idempotent.
Different content at the same observation time is rejected. Within the same
observation basis, older observations are retained but do not replace the latest.
Direct observations take precedence over reviews as described above. Existing encrypted
metadata backups include both current and historical evidence automatically.

Runs reads only a bounded page of local evidence and tracking status;
the details page does not scan Results. Profile editing and dry-run do not wait
for evidence or Result resolution. Evidence details share the existing admin
authorization boundary. The optional Collector endpoints are dedicated,
project-scoped APIs, never public pages or submission endpoints.
Enabling storage, selecting a trusted producer and an operational retention
policy remain explicit administrative decisions, not application startup work.

## Optional automatic tracking

The Collector and CX receiver have separate responsibilities and credentials:

- Collector: per-project GitLab read credentials, a dedicated CX delivery key,
  and a private scan-cursor directory. No CX database, database key or submit
  credential is needed. Only HTTPS GET is used against GitLab.
- CX Console: the existing encrypted metadata store and a SHA-256 digest of
  the delivery key, scoped to an explicit host-qualified project allowlist.
  It validates every root/child project and binds each observation to the
  original submitted, non-preview manual or scheduled history record.
- Browser: existing Runs and evidence-detail pages, with existing operator
  authorization. Reads are local; reload the page to see saved updates.

Set `RESULT_SERVER_EXECUTION_TRACKING_SOURCES` only for the intended Console:

```json
{
  "collector": {
    "key_sha256": "<64 lowercase hex characters>",
    "projects": ["gitlab.example.org/team/benchmark"]
  }
}
```

The delivery key must be a new 32-256 character URL-safe secret, not an ingest,
Runner-observation, GitLab or database credential. Configuration rejects reuse
of configured ingest/Runner-observation key digests. Store plaintext secrets in
owner-only credential files, never in source control. Collector configuration
and state directories must be owned by the Collector UID, mode 700; credential
and configuration files must be regular owner-only files, mode 600, not links.
These requirements do not grant that UID access to the Console's private data.

Example Collector configuration (paths and host are placeholders):

```json
{
  "endpoint": "https://console.example.org/api/v1/execution-tracking",
  "key_file": "/private/collector/delivery.key",
  "state_directory": "/private/collector/state",
  "targets": [
    {
      "server": "https://gitlab.example.org",
      "project": "team/benchmark",
      "token_file": "/private/collector/gitlab.token"
    }
  ]
}
```

Use project-authorized read-only GitLab API credentials with access to project
metadata, pipeline jobs, bridges and job artifacts. Configure every permitted
downstream project separately. Returned URLs cannot introduce another host or
project. HTTPS uses normal certificate validation; redirects and environment
proxies are disabled. Optional `ca_file` affects only delivery to the Console.
An existing reverse proxy must route the two endpoints to the intended Console;
neither changing that route nor installing a service is performed by this CLI.

Run from the repository root:

```sh
python -B result_server/execution_tracking_collector.py --config /private/collector/tracking.json
# Optional continuing process, only after explicit operational approval:
python -B result_server/execution_tracking_collector.py --config /private/collector/tracking.json --interval 60
```

Each cycle obtains one work page from `GET /api/v1/execution-tracking/work` and
sends observations/fixed read failures to `POST /api/v1/execution-tracking/results`
using `X-Collector-Key`. The endpoints require HTTPS, scoped authentication and
rate limiting. They do not accept browser session authorization. No automatic
service/timer registration or configuration change is made by the application.

### Collection, Bounds and Failures

The scan uses stable history keyset pagination, at most 40 submitted records
per cycle, with a 240-second GitLab collection budget and 20-second individual
HTTP timeouts. New submissions cannot shift the cursor and skip older entries.
After the last page, scanning starts again. A large history therefore increases
refresh latency; the interval is not an individual-run freshness guarantee.
Repeated reads are skipped for 30 seconds. CI-terminal observations are allowed
a 180-second grace period, then checked at most hourly, so later manual GitLab
retries can still be observed without the Collector initiating them.

Pipeline bridges and jobs (including retried jobs) are enumerated with bounds:
128 pipelines, 1,024 jobs, 16 pages per enumeration. The Collector reads only
`execution.json` and `scheduler.jsonl` from job artifact archives, without
extracting them. Archives are bounded to 4 MiB / 512 entries; selected files to
1 MiB each / 4 MiB total / 256 records. The normalized delivery is at most 1 MiB.
Duplicate JSON keys, wrong CI job/pipeline IDs, unsafe archive paths and
credential echoes are rejected. Raw traces, environment dumps and unrelated
artifact contents are not saved. Malformed artifacts do not erase the CI
snapshot; their fixed error code appears beside unknown compute facts.

`benchmark_execution` version 1 records provide explicit compute start/status/
exit facts. `scheduler_observation` version 1 records provide scheduler IDs and,
only when present, explicit accounting facts. Submission acceptance, Runner
wait timeout or cancellation request alone leave compute start/end unknown.
If artifacts are missing, expired, inaccessible or never uploaded, unknown facts
remain unknown. GitLab state is sampled, not an atomic server-wide snapshot;
each saved observation carries its collection time.
Sharing a GitLab job does not prove that a benchmark execution belongs to a
particular scheduler job ID. The two evidence classes remain separate when
their producer does not supply that explicit association; a unique ID and a
unique execution in one artifact archive are not sufficient to invent it.

An observation and its last-read status commit atomically in encrypted storage.
A failed GitLab read updates only the fixed error/status timestamp and preserves
the last good evidence. Runs shows both the evidence observation time and the
last GitLab read, so an old successful snapshot cannot be mistaken for a fresh
successful read. Delivery failure stops the process without advancing its
cursor or immediately retrying; last good evidence and state remain. A later
explicit restart obtains fresh work. There is no resubmission or retransmission
of a stored payload. The local lock prevents concurrent cycles on one state
directory. State is bound to the endpoint and configured project set.

Current and historical evidence, plus last-read status, are included in existing
encrypted metadata backups. Retention has no automatic expiry: choose an
operational retention policy and monitor growth before enabling continuous
collection. Storage schema remains unchanged, but older readers do not support
the additive multiple-compute/error fields. Preserve a compatible reader for
rollback after automatic observations have been stored. Stopping collection
does not delete evidence; disable its dedicated source to revoke delivery.
