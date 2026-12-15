# Remove the frozen archive browser transport

MetaHarness deployed Node Chat with archive reads disabled. The current Owner
already serves live turns and paged prior messages. Keeping a second browser
transport for signed archive snapshots would preserve an unused session mode
and two sources of conversation identity. The browser now uses the Node
session and Owner grants for Chat and Node Status.

The central PostgreSQL Gateway remains in this revision. The supervised
service roster still starts it, OpenAPI generation imports its application
factory, and the repository's end-to-end fixtures launch it. Removing its
implementation requires retiring or migrating those consumers first.
