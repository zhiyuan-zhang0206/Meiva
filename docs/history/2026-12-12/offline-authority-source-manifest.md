# Pin the legacy source cut before writing agent databases

The offline conversion starts with an immutable source manifest. Reusing an
output directory with a different frozen cut could otherwise mix database
files rooted in different source snapshots. A reviewed file digest and the
table counts captured in the same snapshot pin the input before any output.
The manifest keeps the digest and disposition of every original row. Preserve
the frozen source alongside it so refused rows can be examined in full
without copying their bodies into diagnostics.

Legacy aliases remain with the agent identities they named in PostgreSQL.
The first offline conversion derives UUIDv7 assignments from the source
namespace, original creation time and legacy alias. This lets a retry recover
the same identities even if it was interrupted before publishing the
manifest. Keep the source namespace fixed for a given legacy cluster. The
migration's identity map is published with exclusive creation before any
subsequent destination writes.

The first deliverable is source preflight over synthetic cuts. Destination
verification will use the owning publication and read-state contracts on a
single writer-factory transaction per staging database. A compact boundary
with a missing parent stays refused until the native reader can prove that
the boundary can be reconstructed independently.

A retry checks the published bytes and synchronizes the file and its parent
before reporting success. The directory sync can fail after the atomic link
has made the name visible, so byte equality alone cannot attest that the
previous run durably published the manifest.
