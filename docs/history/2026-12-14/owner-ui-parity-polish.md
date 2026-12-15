# Owner UI parity polish

The invocation package was already at its directory limit, so the publication
read-state protocol helpers moved to the existing outbox module. Prior timeline
reads moved to the interactions package, where the generation check still runs
inside the authorized owner transaction.

The workspace file copy action was anchored to a zero-height wrapper. Its bottom
offset placed part of the button above the scroll viewport. The file view now
anchors the button to the code content using top placement.
