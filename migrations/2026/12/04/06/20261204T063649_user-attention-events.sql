SET LOCAL search_path = public, pg_catalog;

-- The human user's attention, one row per change of what the web console shows them: the agent
-- they are looking at while the page is visible, focused and not idle, or NULL when they look at
-- no agent. A tab re-posts its current state as a heartbeat while it attends, so a stream whose
-- rows stop (a closed laptop) ends by itself. Rows are permanent history: switching, glancing and
-- late-night use are read back over days and weeks, and nothing expires them.
CREATE TABLE IF NOT EXISTS user_attention_events (
    id          BIGSERIAL PRIMARY KEY,
    client_id   TEXT NOT NULL CHECK (char_length(client_id) BETWEEN 1 AND 64),
    agent_id    BIGINT REFERENCES agents(id) ON DELETE CASCADE,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS user_attention_events_recorded_at_idx ON user_attention_events (recorded_at, id);

-- The user's own chat messages by time, for the attention summaries that set looking against
-- writing; the other inbound indexes are per agent or per pending status.
CREATE INDEX IF NOT EXISTS inbound_messages_user_chat_created_at_idx
    ON inbound_messages (created_at)
    WHERE kind = 'chat' AND source = 'user';
