# Enforce value redaction at config audit boundaries

Config audit records help operators attribute changes and diagnose regressions.
They can retain value diffs for registered, non-sensitive fields. The config
registry makes that decision because the writer that supplies the value may
have no reason to carry display metadata. Unknown aliases retain their names.

Readers apply the same rule to historical records and runner responses.
A serialized flag can preserve a past withholding decision, while permission to
show a value comes from current metadata. This covers direct reads and mixed
versions without rewriting historical evidence as part of a config write.

Audit appends create owner-only files and repair the open file's permissions
before appending. The same file-opening rule covers alarm logs, conversation
dumps, and self-evolution datasets. Their diagnostic and replay formats
retain free text.

The read boundary projects the known audit fields and omits malformed diffs.
The private opener checks that the open descriptor belongs to the current
user and has one link before repairing permissions.
