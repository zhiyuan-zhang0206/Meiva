# Attachment storage

`host_attachments` owns browser attachments. The browser sends a file in windows,
and the Host keeps the bytes in the `host_chat_attachments` table. A send first
copies each file to `uploads/<attachment id>/<name>` inside the Agent's workspace,
create-only and fsynced, and then accepts the message and claims its files in one
transaction. The copy holds no database lock while it writes, so a slow disk does
not hold up other reads of the Host. One Agent's stored attachments are capped in
total bytes and file count.

A send checks which requested files are absent or only partially received before
copying them. The Host logs the unavailable IDs and byte counts so failures can
be diagnosed without logging file names or message text.

What a crash or a failed step leaves:

- Files without a message: the send was not accepted. Sending again finds the
  complete files, checks their SHA-256 and accepts the message. Without that, no
  message names them and nothing removes them.
- An unfinished copy: it has only a temporary name, `.meiva-upload-<n>`. The next
  copy of that file removes it: copies hold a lock on the file's directory, so no
  running copy owns such a name. Without a next copy it stays. The finished file
  never has part of the bytes.
- A message without its files cannot happen: it is committed only after the files
  and their directories are on disk.

`naming` owns the file name. No name is refused. The person's name is kept, except
that control characters, line separators and direction marks are replaced, path
components are dropped and a name beyond the filesystem byte budget is shortened
at its stem.

`browser_submission` binds the browser inbox body to these attachment contracts.
