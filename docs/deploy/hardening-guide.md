# Result Portal Hardening Guide

This checklist covers production-facing `result_server` deployments.

## Request Limits

The portal enforces an application-level request body limit:

```text
RESULT_SERVER_MAX_UPLOAD_MB=512
```

Large estimation artifact archives are also checked per member:

```text
RESULT_SERVER_MAX_ARCHIVE_MEMBER_MB=1024
```

Set these values to match the largest expected PA Data or estimation artifact
archive. Keep the reverse proxy body limit at or below the Flask limit so that
oversized uploads are rejected before they consume worker memory.

## Rate Limits

Login POST, API ingest/query routes, and admin write routes use Redis-backed
fixed-window rate limits. Production deployments must keep Redis monitored and
available; when Redis is required but unavailable, protected operations fail
closed with a 503 response.

Default limits:

- Login verification: 20 requests per client source per minute
- API ingest: 120 requests per runner per minute
- API query: 60 requests per runner per minute
- Admin write actions: 20 requests per admin user per minute

Login failures also maintain a short-lived per-email counter for audit and
alerting context, but the counter does not hard-lock the account. This avoids a
targeted lockout DoS where an attacker can repeatedly close a known user's
login window; volume control is enforced by the source-scoped login limit.

## Browser Session Revocation

Browser sessions are bound to the current account record, its revocation
generation, and the environment's cookie name and identity prefix. Each browser
request with an authenticated session rereads the identity store before the
view runs. Administrative operations use the current affiliations, not the
affiliations recorded at login. IP allowlists and successful historical login
are not authorization decisions.

Changing affiliations, clearing a TOTP secret, or replacing an account rotates
its generation. Deletion makes the identity unavailable; recreating the same
email creates a new generation even if the credentials and affiliations match.
Old sessions are logically invalid immediately after that identity transaction
commits: their next request receives 401 and clears the browser session. A
current non-admin session receives 403 on admin operations. Identity storage
failures receive 503 without falling back to cached session privileges. The
check is request-scoped, not a cross-request cache. Requests already authorized
before a concurrent change are not canceled or rolled back by this mechanism.

Service APIs retain their independent API-key/mTLS or delivery-key contracts;
changing browser roles does not revoke those separate credentials. Session
records need not be enumerated or physically deleted to enforce revocation;
normal expiry still applies to retained records.

### Upgrade and Acceptance

- Back up the identity/session stores and keep the previous code and its
  configuration. Rehearse against synthetic accounts in a copy, not live users.
- Existing user records require no schema migration. A successful fresh login
  can use a legacy user record; subsequent account changes add a generation.
  Existing sessions without the authorization stamp are rejected and require
  fresh login. Do not silently enroll an already authenticated legacy session.
- Upgrade all browser-serving workers and account writers for one environment
  together. Mixed old/new workers cannot guarantee revocation: old workers do
  not enforce the new check or rotate generations. Keep environments' keys,
  cookie names, prefixes and identity/session stores separate.
- Verify old sessions after demotion, deletion, recreation and TOTP reset;
  verify normal admin/member requests and identity-store failure. On denial,
  verify no business-data writes or outbound submissions. Session clearing is
  an intentional authentication-state change, not a business-data mutation.
- Keep browser traffic closed during worker replacement until the copied-store
  acceptance and version consistency checks pass. Deployment, traffic changes
  and invalidating real users' sessions require operator approval.

### Rollback

Prefer rolling forward or retaining the new authorization guard while reverting
unrelated changes. An unmodified older release does not enforce these guarantees
and may accept previously revoked sessions still in storage. Before such a
rollback, separately authorize closing browser access and invalidating *all*
browser sessions (including legacy session records and the ability to reuse
old cookies), then verify the old release against a synthetic revoked account.
Restoring a pre-revocation identity backup can also restore obsolete authority:
do not restore it into an open service without a separately approved session
reset. There is no safe automatic downgrade that preserves active sessions
and the new revocation guarantee. Do not change API/service credentials merely
to reset browser sessions.

## Reverse Proxy

Run the Flask app behind a reverse proxy that terminates TLS and forwards only
loopback traffic to the app. Keep `/admin/` and `/auth/` protected by portal
authentication; `robots.txt` only reduces crawler noise and is not an access
control mechanism.

For public portal deployments, split the browser-facing surface from restricted
viewer, operator, and runner/API surfaces. The public route allowlist and the
nginx/Flask responsibility split are described in
[`public-portal-access-control.md`](public-portal-access-control.md).

`app.py` trusts one reverse proxy hop with Werkzeug `ProxyFix`, so the frontend
proxy must set `X-Forwarded-For` and `X-Forwarded-Proto`. The configured hop
count assumes nginx is the only trusted proxy directly in front of Gunicorn. If
a load balancer or another proxy is inserted before nginx, review the
`ProxyFix` hop count and nginx header handling before enabling the deployment.
Do not expose Gunicorn directly to untrusted clients, because forwarded headers
are trusted only under the single-nginx deployment model.

## Gunicorn

Use Gunicorn 27.0.0 or newer within the 27.x series (`>=27.0.0,<28.0`), as
specified in [requirements-result-server.txt](../../requirements-result-server.txt).
The [27.x release notes](https://gunicorn.org/2026-news/) describe stricter HTTP
parsing, including rejection of requests whose `Transfer-Encoding` does not end
with `chunked`, non-digit `Content-Length` values, and chunk data without CRLF.
Clients sending `Transfer-Encoding: identity` must stop sending that header.
Operators should check their installed version and proxy forwarding behavior,
and retain strict HTTP parsing defaults. A requirements change does not update
an existing service: dependency installation, worker replacement, and deployment
acceptance are separate operator-controlled steps. These requirements do not
establish exploitability in any particular proxy configuration.
Custom deployments using the removed `eventlet` worker must select a supported
worker before upgrading; the examples below use the default WSGI worker.

Run Gunicorn under systemd with explicit worker, bind, timeout, and recycling
settings that match the deployment. The current `result_server` modules use
repo-local top-level imports (`routes.*`, `utils.*`), so set `PYTHONPATH` to the
`result_server` directory when importing the app as `benchkit.result_server.app`.
Keep stdout/stderr captured by journald or an append-only service log so
`benchkit.audit` JSON Lines emitted on stderr are retained.

Example options:

```text
WorkingDirectory=<deploy-root>
Environment=PYTHONPATH=<deploy-root>/benchkit/result_server
Environment=BASE_PATH=<result-data-root>
ExecStart=<venv>/bin/gunicorn \
  -w 2 \
  -b 127.0.0.1:8800 \
  --timeout 60 \
  --max-requests 1000 \
  benchkit.result_server.app:app
```

An equivalent direct import form is:

```text
BASE_PATH=<result-data-root> \
gunicorn --chdir <deploy-root>/benchkit/result_server \
  -w 2 \
  -b 127.0.0.1:8800 \
  --timeout 60 \
  --max-requests 1000 \
  app:app
```

Both styles work with the current tree because Python 3.3+ can import
`benchkit.result_server.app` as a namespace package without `__init__.py` files,
while the existing `from routes.*` and `from utils.*` imports are resolved by
putting `benchkit/result_server` on `PYTHONPATH` or making it the working
directory.

The legacy `app` and `app_dev` objects require `BASE_PATH` when requested and
use its `main` and `dev1` subdirectories respectively. Importing the module
alone does not initialize either application. Existing explicit
`create_app(prefix=..., base_dir=...)` calls remain supported.

For a shared instance definition across public Web, Console, and scheduled
triggers, see [Instance Configuration and Startup](instance-layout.md). The
opt-in factory requires an explicit instance and can use a direct data directory
without `BASE_PATH`; adopting it does not change existing deployments.

For deployments that want a separate audit file in addition to stderr capture,
set:

```text
RESULT_SERVER_AUDIT_LOG_FILE=/path/to/audit.jsonl
```

The service user must be able to append to that file. Keep rotation and access
controls in the systemd/logrotate or log aggregation layer.
