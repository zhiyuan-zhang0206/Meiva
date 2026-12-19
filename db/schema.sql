-- Target extension for an ordinary agent.db selected for a client-owned session.
CREATE TABLE host_client_binding (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    binding_id TEXT NOT NULL CHECK (length(binding_id) = 32),
    verifier BLOB NOT NULL CHECK (length(verifier) = 32),
    cascade_id TEXT NOT NULL CHECK (length(cascade_id) > 0),
    record_path TEXT NOT NULL CHECK (substr(record_path, 1, 1) = '/')
) STRICT;

CREATE TABLE host_client_inbox_ack (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_inbox(id),
    binding_id TEXT CHECK (binding_id IS NULL OR length(binding_id) = 32)
) STRICT;

CREATE TABLE host_client_record_prefix (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    binding_id TEXT NOT NULL CHECK (length(binding_id) = 32),
    device INTEGER NOT NULL,
    inode INTEGER NOT NULL,
    end_offset INTEGER NOT NULL CHECK (end_offset >= 0),
    sha256 BLOB NOT NULL CHECK (length(sha256) = 32)
) STRICT;

CREATE TABLE host_client_publication_link (
    publication_id INTEGER PRIMARY KEY REFERENCES agent_publications(id),
    inbox_id INTEGER NOT NULL REFERENCES host_inbox(id)
) STRICT;

CREATE TABLE host_client_admission (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_client_inbox_ack(inbox_id),
    native_key TEXT NOT NULL UNIQUE CHECK (length(native_key) = 32)
) STRICT;

CREATE TABLE host_client_reply (
    reply_key TEXT PRIMARY KEY,
    publication_id INTEGER NOT NULL UNIQUE REFERENCES agent_publications(id)
) STRICT;

CREATE TABLE host_client_display_receipt (
    operation_key TEXT PRIMARY KEY,
    digest TEXT NOT NULL,
    publication_id INTEGER NOT NULL REFERENCES agent_publications(id)
) STRICT;

-- Optional per-agent extension for a provisioned record-free MCP identity.
CREATE TABLE host_record_free_client (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1)
) STRICT;
