-- Cover Timeline V2 external-harness chats that have been accepted by the
-- provider (`status = 'done'`) and remain visible in `list_pending_inbounds`
-- until `RecordTimeline` seals the corresponding `input` event into
-- `agent_runtime_events`. Without this partial index, checking
-- `status = 'done' AND (payload ? 'external_timeline_pending')` would scan every
-- historical `done` row for the agent.
--
-- Cost and locking: the migration runner wraps each migration in a single
-- transaction, so `CONCURRENTLY` is not used. Plain `CREATE INDEX` takes a
-- SHARE lock briefly during the deploy migration window and indexes only the
-- tiny subset of rows currently awaiting a timeline seal (normally 0 rows).
CREATE INDEX IF NOT EXISTS idx_inbound_per_agent_timeline_pending
    ON inbound_messages (agent_id, created_at, id)
    WHERE status = 'done' AND (payload ? 'external_timeline_pending');
