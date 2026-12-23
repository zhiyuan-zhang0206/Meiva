# Attachment storage

`host_attachments` owns browser attachments. The browser sends a file in windows,
and the Host keeps the bytes in the `host_chat_attachments` table until the send
claims them. A claimed file is copied to `uploads/<attachment id>/<name>` inside
the Agent's workspace: create-only, verified against its SHA-256, then fsynced.
One Agent's stored attachments are capped in total bytes and file count.

`naming` owns the file name. The person's name is kept, except that control
characters are replaced, path components are dropped and a name beyond the
filesystem byte budget is shortened at its stem.

`browser_submission` binds the browser inbox body to these attachment contracts.
