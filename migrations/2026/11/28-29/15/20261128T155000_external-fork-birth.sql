-- Bound acquisition of the short agents_meta DDL lock.
SET LOCAL lock_timeout = '1s';

ALTER TABLE agents_meta
    ADD COLUMN fork_source_kind           TEXT,
    ADD COLUMN fork_source_harness        TEXT,
    ADD COLUMN fork_source_machine        TEXT,
    ADD COLUMN fork_source_locator        TEXT,
    ADD COLUMN fork_clone_op_id           UUID UNIQUE,
    ADD
    CONSTRAINT agents_meta_fork_source_check CHECK (
        (fork_source_kind IS NULL
         AND (fork_source_agent_id IS NULL) = (fork_source_checkpoint_id IS NULL)
         AND fork_source_harness IS NULL AND fork_source_machine IS NULL
         AND fork_source_locator IS NULL AND fork_clone_op_id IS NULL)
        OR
        (fork_source_kind IS NOT DISTINCT FROM 'native'
         AND fork_source_agent_id IS NOT NULL AND fork_source_checkpoint_id IS NOT NULL
         AND fork_source_harness IS NULL AND fork_source_machine IS NULL
         AND fork_source_locator IS NULL AND fork_clone_op_id IS NULL)
        OR
        (fork_source_kind IS NOT DISTINCT FROM 'external'
         AND fork_source_agent_id IS NOT NULL AND fork_source_checkpoint_id IS NULL
         AND fork_source_harness IS NOT NULL AND fork_source_harness IN ('claude_code', 'codex')
         AND fork_source_machine IS NOT NULL AND fork_source_machine <> ''
         AND fork_source_locator IS NOT NULL AND fork_source_locator <> ''
         AND fork_clone_op_id IS NOT NULL)
    ) NOT VALID;

ALTER TABLE agents_meta VALIDATE CONSTRAINT agents_meta_fork_source_check;
ALTER TABLE agents_meta DROP CONSTRAINT agents_meta_fork_pair_check;
