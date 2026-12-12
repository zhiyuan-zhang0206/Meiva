# Manual unread in owner-local read state

A manual unread marker is conversation attention for the current reader. It
does not represent a delivery or affect the position used to reveal unseen
messages. Persist it beside the seen position in the target agent's database,
under the authority that already owns read state.

An automatic seen advance preserves the manual marker, including while the
conversation stays visible or the page reloads. A deliberate open clears the
marker generation the reader actually selected. A later user command creates
a new generation, and a repeat of the same keyed operation replays the owner
receipt. Comparing the observed generation saves an unread action from a
clear sent by a stale tab. Keep the read state mutation and its receipt inside
the same authorized owner transaction.

The existing sidebar attention bar can render the manual marker. Runner
unavailability takes precedence during an outage, and recovery reads the
current attention state. The separate marker keeps the delivery and
notification accounting tied to real messages.

[Sidebar offline presentation](sidebar-offline-presentation.md)
