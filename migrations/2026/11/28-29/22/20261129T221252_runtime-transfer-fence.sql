ALTER TABLE agents_meta
    ADD COLUMN transfer_revision bigint NOT NULL DEFAULT 0,
    ADD COLUMN workspace_generation text;

CREATE TABLE runtime_transfer_results (
    transfer_id text PRIMARY KEY,
    principal text NOT NULL,
    operation_key text NOT NULL,
    request_digest text NOT NULL,
    agent_id bigint NOT NULL REFERENCES agents_meta(id) ON DELETE CASCADE,
    from_machine text NOT NULL,
    to_machine text NOT NULL,
    source_harness text NOT NULL,
    source_revision bigint NOT NULL,
    source_generation text,
    expected_target_generation text,
    needs_seal boolean NOT NULL,
    sealed boolean NOT NULL DEFAULT false,
    killed_shells bigint[] NOT NULL DEFAULT '{}',
    target_has_workspace boolean,
    target_prepared boolean NOT NULL DEFAULT false,
    state text NOT NULL DEFAULT 'PREPARED' CHECK (state IN ('PREPARED', 'ABORTED', 'COMMITTED')),
    source_cut bigint,
    source_digest text,
    staging_digest text,
    receipt jsonb,
    harnesses text[] NOT NULL DEFAULT '{}',
    ready boolean NOT NULL DEFAULT false,
    launched boolean NOT NULL DEFAULT false,
    action text,
    action_generation text,
    UNIQUE (principal, operation_key)
);

CREATE UNIQUE INDEX runtime_transfer_one_prepared
    ON runtime_transfer_results (agent_id) WHERE state = 'PREPARED';
CREATE UNIQUE INDEX runtime_transfer_one_claim
    ON runtime_transfer_results (agent_id) WHERE action IS NOT NULL;

CREATE FUNCTION guard_runtime_transfer_placement() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.machine IS DISTINCT FROM OLD.machine THEN
        IF EXISTS (SELECT 1 FROM runtime_transfer_results
                   WHERE agent_id = OLD.id AND action IS NOT NULL)
           OR (NEW.transfer_revision <> OLD.transfer_revision + 1)
           OR NOT EXISTS (
               SELECT 1 FROM runtime_transfer_results
               WHERE transfer_id = NEW.workspace_generation AND agent_id = OLD.id
                 AND state = 'COMMITTED' AND source_revision = OLD.transfer_revision
                 AND from_machine = OLD.machine AND to_machine = NEW.machine
           ) THEN
            RAISE EXCEPTION 'agent % placement requires an unclaimed committed transfer', OLD.id
                USING ERRCODE = 'check_violation';
        END IF;
    ELSIF NEW.transfer_revision <> OLD.transfer_revision
          OR NEW.workspace_generation IS DISTINCT FROM OLD.workspace_generation THEN
        RAISE EXCEPTION 'agent % workspace generation requires a placement change', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;

    IF (NEW.status <> 'terminated' AND NEW.status IS DISTINCT FROM OLD.status)
       OR (NEW.runtime_owner IS NOT NULL AND NEW.runtime_owner IS DISTINCT FROM OLD.runtime_owner)
       OR (NEW.runtime_generation IS NOT NULL
           AND NEW.runtime_generation IS DISTINCT FROM OLD.runtime_generation) THEN
        IF EXISTS (
            SELECT 1 FROM runtime_transfer_results
            WHERE agent_id = OLD.id AND (
                (state = 'PREPARED' AND source_revision = OLD.transfer_revision)
                OR (transfer_id = OLD.workspace_generation AND NOT launched)
            )
        ) THEN
            RAISE EXCEPTION 'agent % transfer has not released runtime admission', OLD.id
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER guard_runtime_transfer_placement
    BEFORE UPDATE OF machine, status, runtime_owner, runtime_generation,
                     transfer_revision, workspace_generation
    ON agents_meta FOR EACH ROW EXECUTE FUNCTION guard_runtime_transfer_placement();

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT ON runtime_transfer_results TO meiva_runner;
        GRANT UPDATE (
            action, action_generation, sealed, killed_shells, source_cut, source_digest,
            target_prepared, expected_target_generation, target_has_workspace, staging_digest,
            receipt, harnesses, ready, launched
        ) ON runtime_transfer_results TO meiva_runner;
    END IF;
END;
$$;
