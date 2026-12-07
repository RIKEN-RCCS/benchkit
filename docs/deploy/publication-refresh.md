# Public generation refresh and withdrawal

A publication worker can use the same Benchkit source as the reader and other
service roles. The application owns projection and generation exchange; the
deployment owns identities, mounts, disclosure policy, scheduling and the
reader supervisor. A reader does not need the source database or its key.

| Operation | When to use | Behavior |
| --- | --- | --- |
| `Publisher.refresh()` | Scheduled refresh when nothing is being withdrawn or reclassified | Builds the new projection in a private directory while a valid old generation remains readable under its original deadline. Then it withdraws and retires the old generation before activating the new one. |
| `Publisher.update(change=...)` | Changes to source data or policy that revoke access | Withdraws and drains readers before invoking the change. Rebuilds from current approvals without restoring old data if the rebuild fails. |
| `Publisher.expire()` | Explicit withdrawal or supervised expiry without rebuilding | Stops serving the old generation and retires it. |

Only opt a worker into `refresh()` if revocations go through the withdrawal
path. A write that revokes access must not be queued as a routine refresh.
The default rebuild entry retains its withdraw-first behavior.

The trusted supervisor must enforce the old deadline independently while the
next generation is built. The same writer lock serializes refresh, rebuild and
withdrawal; the publisher never extends the old lease. At handoff, the
supervisor must quiesce readers before the old files are retired, and enforce
the new deadline before activating the new generation. A failed generation or
handoff withdraws publication and does not restore an old pointer. Once the
cause is resolved, a new attempt builds a fresh projection. Plan capacity for
both generations during a routine refresh.

When replacing a site-specific publisher override, point all role source
references at the same public artifact, use `Publisher.refresh()` only in the
routine worker, and retain separate reader/publisher identities and storage
bindings. Verify the site's supervisor, expiry, revocation and failure behavior
with its actual role boundaries before deploying. The synthetic application
tests do not certify production UID, ACL, mount or service-manager behavior.
