# Owner workspace file navigation

Restoring the conversation's workspace panel surfaced a gap between file
navigation and Owner authorization. A file can be visible because a published
reply or document links to it, even when the file is outside the workspace.

The viewer carries the published source and the intervening Markdown references
through navigation and reload. The Owner rechecks every reference before reading
the next file. This preserves the ability to follow a published report into a
second report or image while keeping directory browsing scoped to the active
workspace.

The gateway translates file policy refusals to HTTP 403 at the browser boundary.
This keeps the existing signed reply status vocabulary compatible with mixed
deployments.
