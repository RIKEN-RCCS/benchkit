# Standalone Observation Receiver

Use a stable observation receiver and an independent Collector when the shared
observation store must outlive a development Portal checkout. Installing code
does not enable the API, change existing collection or authorize a shared-store
cutover. Start with the [isolated acceptance checklist](../runner-observation-isolated-acceptance.md).

## Deployment Units

- Receiver: a selected immutable release, compatible Python 3.12+ environment,
  dedicated configuration, TLS certificate/key and an existing SQLCipher store.
  Use the existing server requirements and optional encrypted-DB requirements.
  No package acquisition or environment creation happens at application startup.
- Collector: its own selected release, Python 3.12+, explicit private JSON
  configuration, delivery credential, GitLab read-only credential references
  and private delivery state. Its runtime uses the standard library; it does not
  need the receiver's Flask, Redis client, SQLCipher or Web environment.
- Security state: choose a dedicated Redis Unix socket or a private SQLCipher
  Guard DB. This stores rate-limit state, not Runner observations. The receiver
  never falls back to a Portal backend. Separate Redis namespaces alone do not
  provide physical isolation.

Record release revisions as provenance. Do not require Collector and receiver
to share a revision when their protocol and behavior are compatible. Installed
release copies are deployment artifacts, not separately edited source trees.

## Receiver Configuration and Startup

Examples are in [deploy/runner-observations](../../deploy/runner-observations/).
They are inert templates, not installers. Review all paths, bind port, target
identities, generation, credential digest, schedule and service names before
creating any deployment files. Replace every `/example` path and sample identity.
The example port is not reserved or checked for availability by the templates.

Configure these settings for the receiver:

| Setting | Meaning |
| --- | --- |
| `RESULT_SERVER_RUNNER_OBSERVATION_INGEST_ENABLED` | Must be explicitly true for this standalone process |
| `RESULT_SERVER_RUNNER_OBSERVATION_PREFIX` | Optional route prefix; no trailing slash or URL/query components |
| `RESULT_SERVER_RUNNER_OBSERVATION_BIND` | Explicit `127.0.0.1:<port>` listener; wildcard/hostname binds are rejected |
| `RESULT_SERVER_RUNNER_OBSERVATION_TLS_CERT_FILE` / `TLS_KEY_FILE` | Absolute certificate/private-key references for Gunicorn |
| `RESULT_SERVER_OBSERVATION_STATE_BACKEND` | `redis` (default) or `sqlcipher`; no backend fallback |
| `RESULT_SERVER_RUNNER_OBSERVATION_REDIS_SOCKET` | Absolute Redis Unix socket; required only for the Redis backend |
| `RESULT_SERVER_RUNNER_OBSERVATION_REDIS_PREFIX` | Security-state namespace ending in `:`, required for both backends |
| `RESULT_SERVER_OBSERVATION_SECURITY_DB` | Absolute existing Guard DB path; required for the SQLCipher backend |
| `RESULT_SERVER_OBSERVATION_SECURITY_KEY_FILE` | Absolute Guard key path in a separate private directory; required for the SQLCipher backend |
| `RESULT_SERVER_RUNNER_MONITOR_DB_PATH` / `KEY_FILE` | Absolute existing encrypted store and key in separate directories |
| `RESULT_SERVER_GITLAB_TARGETS` | Target identity catalog, without GitLab credentials |
| `RESULT_SERVER_RUNNER_OBSERVATION_SOURCES` | Dedicated credential digests and complete allowed collector/source/generation/target scope |
| `RESULT_SERVER_SHARED_DB_POLICY` | Optional absolute path to a root-controlled shared DB policy; set it in each writer or reader environment that uses shared access |

The TLS short names in the table use the same
`RESULT_SERVER_RUNNER_OBSERVATION_` prefix. The store's key-file setting is
`RESULT_SERVER_RUNNER_MONITOR_KEY_FILE`. Do not load a Portal environment file or
copy its session secrets, pipeline tokens, general ingest credentials or
submission grants. Use a new dedicated delivery credential, not an existing
Result API key; the receiver holds its SHA-256, not the delivery credential.

Keep configuration and key directories private, and key files readable only by
their authorized owner. The Collector does not need access to either database
or either encryption key. The receiver does not create or migrate either DB on
startup. Validate permissions, integrity and recovery on isolated fixtures first.

With `redis`, the factory constructs the Redis client but does not connect to
the socket or open a Guard DB. Requests that need unavailable security state
fail closed. With `sqlcipher`, the factory instead reads the Guard key and opens
the existing Guard DB read-only to verify that it is readable and has the
expected schema. Missing, unreadable or incompatible Guard storage prevents
startup. No Redis socket is needed for that backend.

Separately, each Gunicorn worker checks the Runner observation DB at startup,
including its observation key, schema and current journal mode. This is not a
Guard check and does not change the journal mode. Merely loading the configuration
does not prove the referenced files or backend are usable.

From the release's `result_server` directory, select the compatible receiver
environment and use the same settings for Gunicorn and the WSGI factory:

```text
<receiver-venv>/bin/gunicorn --config python:observation_gunicorn 'observation_app:create_app()'
```

This is an observation-only app: no Portal factory, static files, Profile/Result
initialization, browser sessions or triggers. It registers only the existing
observation API and dedicated authentication. It rejects cleartext HTTP, does
not trust forwarded-scheme headers, and accepts no browser/proxy/Result-key
authentication fallback. Gunicorn binds loopback with TLS, disables access logs
and forwarded-scheme interpretation, and uses bounded worker/graceful timeouts.
Do not add payloads, authorization headers or key values to operational logs.

Scope and replay protections are the same as the [protocol](../runner-observation-protocol.md).
Invalid standalone configuration prevents factory startup with a fixed error.
Storage or security-state failures are not acknowledged as successful deliveries.

With the SQLCipher security-state backend, the regular worker startup logs
`observation_guard_journal_mode` at INFO using the existing read-only Guard
connection. It logs only the mode (or `unknown` if the query cannot report it)
without changing the database mode or logging paths, key material, or Guard values.

## Provision the Two Stores

**Runner observation DB.** Use the explicit `runner_monitor.py` lifecycle
commands `generate-key`, `init` and `check` with new paths and separate private
DB and key directories. Run as the intended writer. The observation lifecycle
creates the DB in SQLite `DELETE` journal mode. Gunicorn rejects other modes
without converting the store. Prepare an older WAL store separately, with
writers stopped and a consistent encrypted backup, before starting the receiver.
No retained WAL connection or WAL/SHM preservation is required.

**Observation Guard DB (SQLCipher backend only).** Provide an existing,
compatible Guard DB and its separate private key. This release does not include
a standalone Guard initializer. `runner_monitor.py init` provisions the
observation DB only; it is not a way to prepare or reset Guard storage. If a
compatible Guard store is not available, use the documented Redis backend.
The receiver does not require or select a Guard journal mode at startup.

### Shared Readers for the Runner Observation DB

The receiver is the observation writer. Without shared access, keep the
observation store private. To allow separate reader UIDs, use a
[version 2 shared DB policy example](../../deploy/runner-observations/shared-db-policy.example.json).
Use the exact absolute observation DB path seen by each process, without
symlink aliases. The policy file and its parent directories must be root-owned
and not writable by group or others. Use explicit, disjoint writer and reader
UIDs; version 1 does not support reader entries.

The host filesystem must support POSIX ACLs, and `/usr/bin/getfacl` must be
available to each participating process. The observation directory and files
must be owned by a writer, and their ACLs must match the policy, including the
directory's default ACL. Give readers only read access to files and read/search
access to the directory. Do not grant access to unlisted users, groups or
others. Verify the effective ACLs with the intended reader and writer on a test
store before sharing a real DB. Keep key access separate. The Guard DB and key
remain private to the receiver and do not belong in the shared policy.

## Collector and Scheduling

Use the existing [Collector CLI](../runner-observation-protocol.md) with an
absolute private configuration path. Set the endpoint to the receiver's exact
HTTPS prefix plus `/api/v1/runner-observations`. If using a deployment-specific
CA, set the optional `delivery_ca_file` absolute path in the Collector JSON
configuration. It adds trust only to the delivery connection, keeping GitLab GETs
on their existing TLS trust settings. Do not set a receiver-only `SSL_CERT_FILE`
for the whole Collector: that can replace public CA trust needed by GitLab.
Do not disable TLS verification or change the machine-wide trust store.

State initialization remains a separate approved operation. The service template
only calls `collect`; it cannot initialize/reset state or change generation.
Name the installed service `benchkit-runner-collector.service` when using the
example timer, or adjust the timer's `Unit` consistently. Its five-minute interval
is an example, not a request to change an existing collection cadence. Review
stop/start timeouts against the existing collection and retry bounds.

Do not enable the new timer while a legacy direct-DB Collector owns the same
store. A newly enabled timer may collect immediately. Creation of credentials,
services, timers, listeners, actual GitLab requests and cleanup require explicit
deployment approval; these files do none of that automatically.

## Cutover and Return

First validate the permanent startup entry against a dedicated test DB,
credential, selected security backend and fixture observations. Check TLS, authentication, rejected
requests, acknowledged state, retained observations, and the resolved paths. The
existing synthetic factory/Gunicorn tests do not prove systemd permissions, real
certificate trust or live isolation on a particular deployment.

For shared collection, stop the old timer, finish/drain writers and take a fresh
consistent encrypted backup. Check source/target identities and the latest
cursor/state before enabling one new writer. Stop on an existing unexpected
cursor or ownership conflict; no administrative retirement/reset command is
provided here. Confirm natural collection before changing a development Portal.
Changing the shared store can affect every Portal reading it even without a Web
restart; it is not an isolated development-only change.

Before the first API write, verify unchanged storage/state before returning to
the old writer. After any accepted write, keep the newest observations: stop and
drain the new writer/receiver, archive the latest encrypted snapshot/cursor and
pending state, and reconcile acknowledgements before returning. Never blindly
restore a pre-cutover DB. A legacy writer drops API cursor metadata, so a later
return to the API needs a reviewed new generation/state and retired authorization.
See the [handoff procedure](../runner-observation-handoff.md) for the full boundary.

Remove only explicitly approved temporary resources after acceptance. Retain
private operational backups according to the deployment's recovery policy;
do not delete them merely because a release reference was switched.
