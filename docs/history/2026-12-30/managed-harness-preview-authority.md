# Managed harness previews and durable conversation state

The managed lane used to materialize draft blocks and unfinished work in the
same timeline that serves unread state, notifications, quotations and history.
A partial reply could become observable through those reads before a provider
record confirmed it. Publishing both live and recorded rows also made the
result depend on which frames happened to arrive before record projection.

Live previews remain available over the existing timeline stream because the
provider can take a full model response or tool call to write its next record.
Their lifecycle is entirely in memory. An upsert under the preview identity
carries a local sort position and a revision used only by its deltas. Closing
that identity clears the turn's overlay. The browser keeps its history cursor
and read position on the committed rows. The Host excludes rows left by older
managed previews from attention and quote reads.

Input pickup updates the lane's running ownership immediately. The record
projection settles the corresponding inbox row, with the same turn identity
and timestamps online and on recovery.

Codex's rollout can prove that model work preceded a recorded steer. If the
first observed cause is a matched input, a preceding bare task start gives no
further attribution. The same rule applies in both scans. A closed projection
can correct an earlier origin when the same record proves the same result,
status and ordered inputs. Its publication keeps its existing identity.

The existing reply marker grammar accepts historical inline separators. The
preview waits until it can apply that same grammar to the initial body, which
allows a marker or CRLF separator to cross any number of stream frames.
