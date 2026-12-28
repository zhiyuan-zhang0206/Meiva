# Keep the sidebar and dock focused on unshown work

The descendant badge previously grew with the whole active subtree. A recurring
schedule on a visible child could keep the parent badge present indefinitely.
Each visible child already has a row for its own work, so the parent's badge
now counts the work the sidebar does not show.

The Agent liveness graph still propagates activity across all descendants.
The roster builds the Descendants projection after cutting links into
Agents with sidebar rows. This lets an unshown relay appear only when work
within its branch warrants a row, even when it also links a shown Agent.

Opening a hidden conversation loads its own projection without moving the
sidebar boundary. The existing list supplies both UI counts, so clients and
Hosts can roll out independently without a new wire field.
