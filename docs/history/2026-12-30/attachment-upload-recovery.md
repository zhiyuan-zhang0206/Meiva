# Give each staged attachment its own upload ID

Content-derived IDs made identical selections share one Host row. Removing one
selection could delete the bytes for another, including when a late upload
finished after a replacement was picked. A selection owns one random ID so
retry can resume its bytes and cleanup stays with that selection.

When the Host refuses a send because an attachment is unavailable, the browser
keeps the draft and invalidates the IDs in that submission. The reply carries
one reason for the send, so the browser asks for a fresh upload of each file in
it. The Host logs the individual reasons with IDs and byte counts. This keeps
the recovery action available without putting file names or chat text in logs.
