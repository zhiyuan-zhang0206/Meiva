# Simplify conversation status

In visual review #3773, the user chose three visible stages for a message.
The send button spins while submission is pending. The pending strip begins
when the receiving owner accepts the message and ends when the same message
appears in the timeline. The timeline message itself signals arrival there.
The node still owns the internal receipts. At integration, correlate the
pending strip and timeline by message identity so their independent reads
can never display two copies.

The header shows only agent execution status. A timeline that is catching
up reuses the existing floating loading ring over the retained conversation.
The sidebar's existing offline marker carries runner reachability. An
unreachable runner suppresses the loading ring even if the index is behind.
The node's watermark and provider activity inform those decisions. Missing
bodies use a short inline placeholder, with runner reachability conveyed
by the sidebar.

[Initial presentation decision](node-timeline-status.md)

Update: User review moved the remaining execution label out of the header and
changed offline presentation to use the attention bar. See [sidebar offline
presentation](sidebar-offline-presentation.md).
