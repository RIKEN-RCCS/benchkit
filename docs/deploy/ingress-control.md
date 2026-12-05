# Web Admission Control

The public, console and API application factories use one optional WSGI wrapper.
It decides whether to admit a request, not whether an update is safe or a user is
authorized. It does not manage services, schedules, deployments or databases.

## Connection Contract, Version 1

Set all four variables in the trusted startup environment:

| Variable | Meaning |
| --- | --- |
| `RESULT_SERVER_INGRESS_STATE_FILE` | Absolute, canonical path to the non-secret control JSON |
| `RESULT_SERVER_INGRESS_GENERATION` | Expected immutable application generation, 1-128 ASCII letters/digits/dots/underscores/hyphens, starting with a letter/digit |
| `RESULT_SERVER_INGRESS_PROBE_UIDS` | JSON array of permitted operating-system peer UIDs; empty disables probes |
| `RESULT_SERVER_INGRESS_PROBE_PATHS` | JSON array of exact paths from the reviewed read-only routes below; empty disables probes |

All variables absent means unchanged, disabled behavior. Any variable present
enables control. Partial or invalid configuration remains closed, including for
probes. Configuration is fixed at application construction, not taken from HTTP.
The generation is an operator-chosen identifier bound to the selected code; it
is not a secret or a new verification ticket.

The only mutable input is a JSON object, without extra or duplicate fields:

```json
{"version": 1, "generation": "release-example", "state": "closed"}
```

`state` is exactly `open` or `closed`; `version` is the integer 1. The expected
generation must match even for probes. Missing, unreadable, malformed, oversized,
unprotected or changing input denies all requests with a generic non-cacheable
503, without exposing paths or exception details.

The file must be a root-owned regular file, with one link, at most 4096 bytes,
and no group/other write permission. Its entire directory path must be root-owned,
not group/other writable, and free of symlinks. The Web worker runs as a non-root
UID and receives read-only access to the control directory. Operators must use a
stable directory mount, not a single-file bind: atomically replace the file in
that directory so new inodes become visible in every worker. Do not edit in place.
The wrapper reads on every request; it does not cache an open state.

## Closed-State Inspection

A valid `closed` state admits a probe only when all conditions hold:

- The method is exactly GET, with an empty query string and an exact allowed path.
- `gunicorn.socket` is the actual connected AF_UNIX/SOCK_STREAM socket supplied by
  the WSGI server, and Linux `SO_PEERCRED` supplies a permitted UID.
- The peer UID differs from the Web worker's effective UID.

TCP, absent/unsupported socket credentials, and every other method are denied.
HTTP headers, Host, forwarded addresses and localhost never grant an exception.
The WSGI server and outer middleware must preserve the real socket and must not
derive `gunicorn.socket` from client input. A trusted peer must connect directly;
credentials identify the connecting process, not a claimed user behind a proxy.
UID membership is an operator trust decision; do not allow the reverse-proxy UID,
Web UID, or a shared account available to untrusted clients.

Configured paths must exactly match registered, argument-free routes belonging
to `home`, `about`, `auth.login`, `results.results`, or `api.query_result`, including
the application's configured URL prefix. These cover public views, the normal
login page and the existing Result query API. Arbitrary GET endpoints, logout,
invitation setup, work claiming, submission and ingest cannot be configured.
No new inspection endpoint, token, listener or authentication bypass is added.

An admitted probe still traverses TLS checks, public-role restrictions, session
revocation, authorization, CSRF/rate guards and service API authentication normally.
It may produce a login page, redirect, 401/403, query-validation error, or an
existing role-specific 404. Admission is not evidence of successful authentication.
Read-only business behavior is distinct from legitimate session/CSRF/security-guard
state updates. Never use the probe exception to issue POST or ingest a Result.

## Operator Responsibilities and Limits

The wrapper runs outside Flask's request/session handling and ProxyFix. Keep it
installed when adding private middleware; do not replace or bypass `app.wsgi_app`.
The same process must not host both controlled and uncontrolled entry points.

A request already admitted before closure may finish. Operators must close
admission and perform their existing bounded drain/worker-stop checks; this is
not a cancellation mechanism. Every later request, including on a persistent
connection, rechecks the file. All old workers must be removed before relying
on a newly introduced control mechanism. File/setting disagreement between roles
is not repaired by this component.

Operators own state protection, generation selection, inspection UIDs and paths,
worker replacement, and failure containment. Web code owns only admission and
the existing authentication/authorization behavior. On failure keep admission
closed; do not automatically roll back identity data or weaken revocation.

This implementation does not change database schemas or start background work.
Synthetic tests do not establish real mount, UID, SELinux, Unix-socket permission,
mTLS, reverse-proxy, or multi-process deployment acceptance. Those checks require
an independently approved deployment using the same frozen code.
