# Update Capabilities and Acceptance

`result_server/update-contract.json` describes storage and browser-authentication
capabilities for an already initialized instance. It does not initialize an
instance, authorize deployment, or replace application and host acceptance.
The schema version of this document is not a database schema version.

## Stored Data

`layout` and `index` identify physical stores and their existing indexing
structure. `writes` and `reads` identify versioned application representations,
not just SQLite table versions. The identifiers are owned by this application;
they must change when a representation or indexing requirement changes.

- Documents are canonical Result and Estimate JSON. Artifacts include immutable
  input and archive chunks. Retained files preserve bytes whose identity cannot
  be safely inferred; they are not rewritten into canonical documents.
- Profile and submission history use the existing profile schema 12. Runtime
  history cursors do not add a database migration.
- Identity records support legacy users and generated account generations.
  Redis-backed identities and encrypted identities have separate representations.
- Session decoding and authorization are distinct. Legacy session data remains
  decodable, but an authenticated session without a valid authorization stamp
  requires login. Invitation and session expiration behavior remains in place.
- Execution state uses the existing namespaced value store. Expanded evidence
  and tracking status do not introduce a new physical database. Older readers
  reject expanded evidence, including multiple computations, compute errors,
  and an unknown scheduler job ID. The new reader retains single-computation
  evidence support; reverse readability must not be assumed.
- Security guards and sessions may change during authentication or rate limiting.
  These intentional security writes are not business-data mutations.
- Derived stores include catalog queries, execution lookup, Estimate lists and
  public projections. No automatic rebuild is authorized by this declaration.
- Budget and Runner observation stores are externally managed. Budget schemas
  3, 4 and 5 are supported without an implicit upgrade. Deployment must keep the
  selected existing schema; new initialization is a separate operation.

For initialized encrypted stores, startup validates existing storage and refuses
an unsupported or incomplete schema. It must not silently initialize, migrate,
rebuild, or fall back to plaintext. Explicit setup and maintenance commands are
outside this update declaration. Public projections are intentionally refreshed
by their own process and have independent disclosure and retirement rules.

## Fixed Application Tests

`result_server/tests/test_update_contract.py` provides named application checks
for forward storage reads, access control, snapshots, publication, service
authentication, instance isolation, forward recovery, and session revocation.
It executes application code with generated accounts and stores, not live data.

An isolated verifier can supply `CX_UPDATE_BASELINE` and
`CX_UPDATE_PUBLISHER` as read-only source directories. The former exercises
creation with the previous reader/writer in a separate process; the latter
exercises the retained publisher extension instead of substituting the public
publisher. An explicitly supplied but missing source is an error, not a skip.
With no supplied directories, local tests exercise synthetic legacy records and
the public publisher only; that result is not acceptance of a retained role.

Tests mock ACL provisioning and use application HTTP clients. They do not prove
host UID/MAC enforcement, proxy/mTLS authentication, socket draining, timer
coordination, or atomic replacement of all account writers. Those are independent
operator responsibilities. Passing named checks cannot substitute for those
host checks. An unavailable dependency or missing required test must fail the
verification rather than be recorded as successful.

## Authentication and Forward Recovery

`current_identity_revocation_v1` has the semantics documented in
[Browser Session Revocation](hardening-guide.md#browser-session-revocation).
All browser workers and account writers must change together. Existing users
need not be rewritten, but existing authenticated sessions need fresh login.
Service API credentials remain independently authorized.

Prefer forward repair. A recovery release must retain the new authorization
guard, generation writers and readers for all representations already written.
Do not strip evidence or restore an older identity snapshot to make an older
release appear compatible. A one-time session reset does not restore the older
release's missing continuous revocation guarantee.

An undeclared previous release requires an independently reviewed baseline
assessment bound to its actual source and role extensions. Do not edit old code,
inject this declaration into it, or treat the candidate's declaration as proof
of the previous release's capabilities. How an operator imports that baseline
assessment is outside this application specification.
