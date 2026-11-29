#!/usr/bin/env bash
# Apply the baseline db/schema.sql on a fresh empty DB + exercise trigger paths,
# guarding against schema bodies silently referencing wrong column / table names
# (CREATE OR REPLACE FUNCTION does not check column reference validity; a
# stand-alone apply will not blow up).
#
# Since the 2026-07-19 re-baseline, db/schema.sql is the squashed baseline (the
# full current schema, including trigger functions); migrations/ holds only
# post-baseline deltas. So the fresh-bootstrap smoke applies schema.sql, not the
# migration sequence — the trigger bodies it exercises now live there.
#
# Bug this shape catches (2026-05-20, then folded into the baseline): a
# cascade_close_agent_pages() written as NEW.agent_id while the trigger fires on
# agents_meta (column is `id`), causing every UPDATE status='terminated' to 5xx.
#
# Usage: uv run python scripts/ci/migration_smoke.py (starts a throwaway PG).
# With activated development environment and dedicated test PG:
#   PGHOST=postgres PGUSER=meiva scripts/ci/test_migrations_apply.sh
# Default: connect to postgres:5432 (CI container service sidecar default name).
set -euo pipefail

PGHOST="${PGHOST:-${MEIVA_PGHOST:-postgres}}"
PGUSER="${PGUSER:-${MEIVA_PGUSER:-meiva}}"
PGPORT="${PGPORT:-5432}"
ADMIN_DB="${PGDATABASE:-meiva}"
export PGHOST PGUSER PGPORT

TEST_DB="meiva_migration_smoke_$$"
FULL_DB="meiva_migration_full_$$"

cleanup() {
    psql -d "$ADMIN_DB" -c "DROP DATABASE IF EXISTS $TEST_DB" >/dev/null 2>&1 || true
    psql -d "$ADMIN_DB" -c "DROP DATABASE IF EXISTS $FULL_DB" >/dev/null 2>&1 || true
}
trap cleanup EXIT

REPO_ROOT="${MEIVA_REPO_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}"
cd "$REPO_ROOT"

echo "-> create $TEST_DB on $PGHOST:$PGPORT"
psql -d "$ADMIN_DB" -v ON_ERROR_STOP=1 -c "CREATE DATABASE $TEST_DB"

# The group roles are created before the baseline so the role-scoped GRANT blocks
# inside it actually run; without them those blocks are no-ops and an object that
# only the owner can read still passes this smoke (the 2026-10-18 live incident).
echo "-> create the reader roles so role-scoped grants are exercised"
psql -d "$ADMIN_DB" -v ON_ERROR_STOP=1 -q <<'SQL'
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        CREATE ROLE meiva_runner NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_gateway') THEN
        CREATE ROLE meiva_gateway NOLOGIN;
    END IF;
END $$;
SQL

echo "-> apply baseline db/schema.sql"
psql -d "$TEST_DB" -v ON_ERROR_STOP=1 -q -f db/schema.sql
echo "  ok"

echo "-> retired deploy storage is absent and the version-gate row survives"
psql -d "$TEST_DB" -v ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
    IF to_regclass('public.cluster_pin') IS NOT NULL
       OR to_regclass('public.cluster_last_update') IS NOT NULL
       OR to_regclass('public.agent_watchers') IS NOT NULL
       OR to_regprocedure('public.lock_runtime_publication_admission()') IS NOT NULL THEN
        RAISE EXCEPTION 'retired deploy or watcher storage is back in the baseline';
    END IF;
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'public' AND table_name = 'agents_meta'
                 AND column_name = 'closed_at') THEN
        RAISE EXCEPTION 'agents_meta.closed_at is back in the baseline';
    END IF;
    IF (SELECT array_agg(column_name::text ORDER BY column_name)
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'deployment_state')
       IS DISTINCT FROM ARRAY['id', 'min_code_version'] THEN
        RAISE EXCEPTION 'deployment_state must hold only id and min_code_version';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM deployment_state WHERE id = 1) THEN
        RAISE EXCEPTION 'the deployment_state singleton row is missing (version gate)';
    END IF;
END $$;
SQL
echo "  ok"

echo "-> audit_events is append-only: INSERT lands, UPDATE / DELETE / TRUNCATE are rejected"
psql -d "$TEST_DB" -v ON_ERROR_STOP=1 <<'SQL'
INSERT INTO audit_events (event_uid, ts, machine, process, event_name, level, source)
    VALUES (1, now(), 'smoke-machine', 'smoke', 'spawn', 'info', 'user');
DO $$
DECLARE
    statement TEXT;
BEGIN
    FOREACH statement IN ARRAY ARRAY[
        'UPDATE audit_events SET level = ''error''',
        'DELETE FROM audit_events',
        'TRUNCATE audit_events'
    ] LOOP
        BEGIN
            EXECUTE statement;
            RAISE EXCEPTION 'audit_events accepted: %', statement;
        EXCEPTION WHEN raise_exception THEN
            IF SQLERRM NOT LIKE 'audit_events is append-only%' THEN
                RAISE;
            END IF;
        END;
    END LOOP;
    IF (SELECT count(*) FROM audit_events) <> 1 THEN
        RAISE EXCEPTION 'audit_events lost its row';
    END IF;
END $$;
SQL
echo "  ok"

echo "-> trigger smoke: exercise agents_meta termination triggers"
psql -d "$TEST_DB" -v ON_ERROR_STOP=1 <<'SQL'
INSERT INTO agents (label) VALUES ('smoke-agent');
INSERT INTO agents_meta (id, status, machine)
    VALUES ((SELECT max(id) FROM agents), 'running', 'smoke-machine');
INSERT INTO schedules (
    name, script, command, machine, owner_agent_id, trigger_kind, run_at,
    next_launch_at, on_owner_terminate, status
) VALUES (
    'cancel-on-owner-termination', 'pass', 'python run.py', 'smoke-machine',
    (SELECT max(id) FROM agents), 'at', now() + interval '1 hour',
    now() + interval '1 hour', 'cancel', 'scheduled'
), (
    'keep-on-owner-termination', 'pass', 'python run.py', 'smoke-machine',
    (SELECT max(id) FROM agents), 'at', now() + interval '1 hour',
    now() + interval '1 hour', 'keep', 'scheduled'
);
UPDATE agents_meta SET status = 'terminated'
    WHERE id = (SELECT max(id) FROM agents);

-- Observed lifecycle time follows real row transitions, even without telemetry.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM agent_lifecycle_intervals
        WHERE agent_id = (SELECT max(id) FROM agents) AND ended_at >= started_at
    ) THEN
        RAISE EXCEPTION 'termination did not close the lifecycle interval';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM schedules
        WHERE name = 'cancel-on-owner-termination'
          AND enabled = FALSE AND status = 'cancelled' AND next_launch_at IS NULL
    ) THEN
        RAISE EXCEPTION 'termination did not cancel the owner-coupled schedule';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM schedules
        WHERE name = 'keep-on-owner-termination'
          AND enabled = TRUE AND status = 'scheduled' AND next_launch_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'termination changed the owner-independent schedule';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM inbound_messages
        WHERE agent_id = (SELECT max(id) FROM agents)
          AND kind = 'system_note'
          AND source = 'system:schedules'
          AND payload ->> 'note_tag' = 'lifecycle_terminate'
          AND (payload -> 'passive') = 'true'::jsonb
    ) THEN
        RAISE EXCEPTION 'termination schedule notice is missing note_tag=lifecycle_terminate or passive=true';
    END IF;
    BEGIN
        INSERT INTO inbound_messages (agent_id, content, kind, source, payload)
        VALUES ((SELECT max(id) FROM agents), 'bad note', 'system_note', 'system', '{"passive": true}'::jsonb);
        RAISE EXCEPTION 'inbound_messages accepted a system_note without note_tag';
    EXCEPTION WHEN check_violation THEN
        NULL;
    END;
END $$;

-- Check resurrection only after termination.
UPDATE agents_meta SET status = 'idling'
    WHERE id = (SELECT max(id) FROM agents);
UPDATE agents_meta SET status = 'running'
    WHERE id = (SELECT max(id) FROM agents);
DO $$
BEGIN
    IF (SELECT count(*) FROM agent_lifecycle_intervals
        WHERE agent_id = (SELECT max(id) FROM agents)) <> 2
       OR (SELECT count(*) FROM agent_lifecycle_intervals
           WHERE agent_id = (SELECT max(id) FROM agents) AND ended_at IS NULL) <> 1 THEN
        RAISE EXCEPTION 'resurrection or nonterminal transition corrupted lifecycle intervals';
    END IF;
END $$;

-- Lifecycle status transitions preserve spawn lineage, even when the parent is
-- terminated. This protects against a trigger reintroducing a spawner rewrite.
INSERT INTO agents (id, label) VALUES
    (991001, 'spawner-smoke-grandparent'),
    (991002, 'spawner-smoke-parent'),
    (991003, 'spawner-smoke-child'),
    (991004, 'spawner-smoke-terminated-child');
INSERT INTO agents_meta (id, spawner, status) VALUES
    (991001, 'user', 'running'),
    (991002, 'agent:991001', 'running'),
    (991003, 'agent:991002', 'running'),
    (991004, 'agent:991002', 'terminated');
UPDATE agents_meta SET status = 'terminated' WHERE id = 991002;
UPDATE agents_meta SET status = 'idling' WHERE id = 991004;

DO $$
DECLARE child_spawner TEXT;
DECLARE resurrected_spawner TEXT;
BEGIN
    SELECT spawner INTO child_spawner FROM agents_meta WHERE id = 991003;
    IF child_spawner <> 'agent:991002' THEN
        RAISE EXCEPTION 'terminating parent rewrote child spawner — child_spawner=%',
            child_spawner;
    END IF;
    SELECT spawner INTO resurrected_spawner FROM agents_meta WHERE id = 991004;
    IF resurrected_spawner <> 'agent:991002' THEN
        RAISE EXCEPTION 'resurrecting agent rewrote spawner — resurrected_spawner=%',
            resurrected_spawner;
    END IF;
END $$;
SQL

echo "-> harness switch smoke: mutable harness on agents_meta"
psql -d "$TEST_DB" -v ON_ERROR_STOP=1 <<'SQL'
-- `harness` can be switched on restart, and `agent_harness_messages` stays dropped.
INSERT INTO agents (id, label) VALUES (993001, 'harness-smoke');
INSERT INTO agents_meta (id, status, harness) VALUES (993001, 'idling', 'codex');
DO $$
DECLARE stored TEXT;
BEGIN
    IF (SELECT harness FROM agents_meta WHERE id = 993001) <> 'codex' THEN
        RAISE EXCEPTION 'the explicit harness was not stored';
    END IF;
    UPDATE agents_meta SET harness = 'meiva' WHERE id = 993001;
    SELECT harness INTO stored FROM agents_meta WHERE id = 993001;
    IF stored <> 'meiva' THEN
        RAISE EXCEPTION 'harness update did not succeed — stored=%', stored;
    END IF;
    IF to_regclass('public.agent_harness_messages') IS NOT NULL THEN
        RAISE EXCEPTION 'agent_harness_messages should be dropped';
    END IF;
END $$;
SQL

echo "-> born_spawner baseline smoke: append-only trigger"
psql -d "$TEST_DB" -v ON_ERROR_STOP=1 <<'SQL'
DO $$
DECLARE rejected_update BOOLEAN := FALSE;
BEGIN
    BEGIN
        UPDATE agents_meta SET born_spawner = 'agent:1' WHERE id = 991001;
    EXCEPTION WHEN raise_exception THEN rejected_update := TRUE;
    END;
    IF NOT rejected_update THEN
        RAISE EXCEPTION 'born_spawner update was not rejected';
    END IF;
END $$;
SQL

echo "-> convergence: db/schema.sql alone vs baseline-pending migrations (pg_dump --schema-only)"
psql -d "$ADMIN_DB" -v ON_ERROR_STOP=1 -c "CREATE DATABASE $FULL_DB"
psql -d "$FULL_DB" -v ON_ERROR_STOP=1 -q -f db/schema.sql
"${MEIVA_MIGRATION_SMOKE_PYTHON:-python}" scripts/ci/migration_smoke.py --compatible "$FULL_DB"

psql -d "$FULL_DB" -v ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
    IF to_regclass('public.runtime_transfer_results') IS NOT NULL
       OR EXISTS (SELECT 1 FROM schema_migrations
                  WHERE name = '20261129T221252_runtime-transfer-fence') THEN
        RAISE EXCEPTION 'ordinary startup applied the forward transfer migration';
    END IF;
END $$;
SQL

BASELINE_DUMP=$(mktemp)
FULL_DUMP=$(mktemp)
pg_dump -d "$TEST_DB" --schema-only -O -x > "$BASELINE_DUMP"
pg_dump -d "$FULL_DB" --schema-only -O -x > "$FULL_DUMP"
# pg_dump 17.10 emits a per-session random \restrict/\unrestrict token — strip
# it (and any other psql meta line) so the comparison is purely schema.
sed -i '' '/^\\restrict /d; /^\\unrestrict /d' "$BASELINE_DUMP" "$FULL_DUMP" 2>/dev/null     || sed -i '/^\\restrict /d; /^\\unrestrict /d' "$BASELINE_DUMP" "$FULL_DUMP"
if ! diff -u "$BASELINE_DUMP" "$FULL_DUMP"; then
    echo "FAIL: db/schema.sql is NOT the squashed net effect of the migrations —"
    echo "the diff above is what the baseline-pending migrations add/change vs"
    echo "the baseline. A new migration must also reflect its change in db/schema.sql"
    echo "and mark its name in the baseline seed when that folded delta is"
    echo "deliberately non-idempotent."
    rm -f "$BASELINE_DUMP" "$FULL_DUMP"
    exit 1
fi
rm -f "$BASELINE_DUMP" "$FULL_DUMP"
echo "ok convergence: schema.sql == baseline + ordinary migrations net schema"

echo "-> explicit forward apply on the compatible schema"
"${MEIVA_MIGRATION_SMOKE_PYTHON:-python}" scripts/ci/migration_smoke.py --expanded "$FULL_DB"

echo "-> transfer trigger smoke: claim, committed placement and runner admission"
psql -d "$FULL_DB" -v ON_ERROR_STOP=1 <<'SQL'
INSERT INTO agents (id, label) VALUES (993005, 'transfer-smoke');
INSERT INTO agents_meta (id, status, machine, termination_source)
    VALUES (993005, 'terminated', 'transfer-source', 'user');
INSERT INTO runtime_transfer_results (
    transfer_id, principal, operation_key, request_digest, agent_id, from_machine, to_machine,
    source_harness, source_revision, needs_seal, action
) VALUES (
    '12345678901234567890123456789012', 'smoke', 'op', repeat('a', 64), 993005,
    'transfer-source', 'transfer-target', 'meiva', 0, false, 'stage'
);
DO $$
BEGIN
    BEGIN
        UPDATE agents_meta SET status = 'idling', termination_source = NULL WHERE id = 993005;
        RAISE EXCEPTION 'the prepared source admitted a runtime';
    EXCEPTION WHEN check_violation THEN
        IF SQLERRM NOT LIKE '%transfer has not released runtime admission' THEN
            RAISE;
        END IF;
    END;
END $$;

UPDATE runtime_transfer_results SET state = 'COMMITTED' WHERE agent_id = 993005;
DO $$
BEGIN
    BEGIN
        UPDATE agents_meta SET machine = 'transfer-target', transfer_revision = 1,
            workspace_generation = '12345678901234567890123456789012' WHERE id = 993005;
        RAISE EXCEPTION 'placement advanced during an action claim';
    EXCEPTION WHEN check_violation THEN
        IF SQLERRM NOT LIKE '%placement requires an unclaimed committed transfer' THEN
            RAISE;
        END IF;
    END;
END $$;

SET ROLE meiva_runner;
DO $$
BEGIN
    BEGIN
        UPDATE runtime_transfer_results SET state = 'ABORTED' WHERE agent_id = 993005;
        RAISE EXCEPTION 'runner rewrote the authoritative transfer outcome';
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
END $$;
UPDATE runtime_transfer_results SET action = NULL WHERE agent_id = 993005;
RESET ROLE;
UPDATE agents_meta SET machine = 'transfer-target', transfer_revision = 1,
    workspace_generation = '12345678901234567890123456789012' WHERE id = 993005;
DO $$
BEGIN
    BEGIN
        UPDATE agents_meta SET status = 'idling', termination_source = NULL WHERE id = 993005;
        RAISE EXCEPTION 'the committed target admitted a runtime before launch';
    EXCEPTION WHEN check_violation THEN
        IF SQLERRM NOT LIKE '%transfer has not released runtime admission' THEN
            RAISE;
        END IF;
    END;
END $$;

GRANT SELECT, UPDATE ON agents_meta TO meiva_runner;
SET ROLE meiva_runner;
BEGIN;
UPDATE runtime_transfer_results SET ready = true, launched = true WHERE agent_id = 993005;
UPDATE agents_meta SET status = 'idling', termination_source = NULL WHERE id = 993005;
COMMIT;
RESET ROLE;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM agents_meta AS a JOIN runtime_transfer_results AS r ON r.agent_id = a.id
        WHERE a.id = 993005 AND a.machine = 'transfer-target' AND a.status = 'idling'
          AND a.transfer_revision = 1 AND a.workspace_generation = r.transfer_id
          AND r.state = 'COMMITTED' AND r.ready AND r.launched AND r.action IS NULL
    ) THEN
        RAISE EXCEPTION 'runner failed to register the transfer wake for its committed placement';
    END IF;
END $$;

TRUNCATE agents_meta CASCADE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM runtime_transfer_results) THEN
        RAISE EXCEPTION 'test isolation did not clear forward transfer results';
    END IF;
END $$;
SQL

echo "-> trigger smoke: exercise agents_meta termination triggers"
psql -d "$TEST_DB" -v ON_ERROR_STOP=1 <<'SQL'
INSERT INTO agents (label) VALUES ('smoke-agent');
INSERT INTO agents_meta (id, status, machine)
    VALUES ((SELECT max(id) FROM agents), 'running', 'smoke-machine');
INSERT INTO schedules (
    name, script, command, machine, owner_agent_id, trigger_kind, run_at,
    next_launch_at, on_owner_terminate, status
) VALUES (
    'cancel-on-owner-termination', 'pass', 'python run.py', 'smoke-machine',
    (SELECT max(id) FROM agents), 'at', now() + interval '1 hour',
    now() + interval '1 hour', 'cancel', 'scheduled'
), (
    'keep-on-owner-termination', 'pass', 'python run.py', 'smoke-machine',
    (SELECT max(id) FROM agents), 'at', now() + interval '1 hour',
    now() + interval '1 hour', 'keep', 'scheduled'
);
UPDATE agents_meta SET status = 'terminated'
    WHERE id = (SELECT max(id) FROM agents);

-- Observed lifecycle time follows real row transitions, even without telemetry.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM agent_lifecycle_intervals
        WHERE agent_id = (SELECT max(id) FROM agents) AND ended_at >= started_at
    ) THEN
        RAISE EXCEPTION 'termination did not close the lifecycle interval';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM schedules
        WHERE name = 'cancel-on-owner-termination'
          AND enabled = FALSE AND status = 'cancelled' AND next_launch_at IS NULL
    ) THEN
        RAISE EXCEPTION 'termination did not cancel the owner-coupled schedule';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM schedules
        WHERE name = 'keep-on-owner-termination'
          AND enabled = TRUE AND status = 'scheduled' AND next_launch_at IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'termination changed the owner-independent schedule';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM inbound_messages
        WHERE agent_id = (SELECT max(id) FROM agents)
          AND kind = 'system_note'
          AND source = 'system:schedules'
          AND payload ->> 'note_tag' = 'lifecycle_terminate'
          AND (payload -> 'passive') = 'true'::jsonb
    ) THEN
        RAISE EXCEPTION 'termination schedule notice is missing note_tag=lifecycle_terminate or passive=true';
    END IF;
    BEGIN
        INSERT INTO inbound_messages (agent_id, content, kind, source, payload)
        VALUES ((SELECT max(id) FROM agents), 'bad note', 'system_note', 'system', '{"passive": true}'::jsonb);
        RAISE EXCEPTION 'inbound_messages accepted a system_note without note_tag';
    EXCEPTION WHEN check_violation THEN
        NULL;
    END;
END $$;

-- Check resurrection only after termination.
UPDATE agents_meta SET status = 'idling'
    WHERE id = (SELECT max(id) FROM agents);
UPDATE agents_meta SET status = 'running'
    WHERE id = (SELECT max(id) FROM agents);
DO $$
BEGIN
    IF (SELECT count(*) FROM agent_lifecycle_intervals
        WHERE agent_id = (SELECT max(id) FROM agents)) <> 2
       OR (SELECT count(*) FROM agent_lifecycle_intervals
           WHERE agent_id = (SELECT max(id) FROM agents) AND ended_at IS NULL) <> 1 THEN
        RAISE EXCEPTION 'resurrection or nonterminal transition corrupted lifecycle intervals';
    END IF;
END $$;

-- Lifecycle status transitions preserve spawn lineage, even when the parent is
-- terminated. This protects against a trigger reintroducing a spawner rewrite.
INSERT INTO agents (id, label) VALUES
    (991001, 'spawner-smoke-grandparent'),
    (991002, 'spawner-smoke-parent'),
    (991003, 'spawner-smoke-child'),
    (991004, 'spawner-smoke-terminated-child');
INSERT INTO agents_meta (id, spawner, status) VALUES
    (991001, 'user', 'running'),
    (991002, 'agent:991001', 'running'),
    (991003, 'agent:991002', 'running'),
    (991004, 'agent:991002', 'terminated');
UPDATE agents_meta SET status = 'terminated' WHERE id = 991002;
UPDATE agents_meta SET status = 'idling' WHERE id = 991004;

DO $$
DECLARE child_spawner TEXT;
DECLARE resurrected_spawner TEXT;
BEGIN
    SELECT spawner INTO child_spawner FROM agents_meta WHERE id = 991003;
    IF child_spawner <> 'agent:991002' THEN
        RAISE EXCEPTION 'terminating parent rewrote child spawner — child_spawner=%',
            child_spawner;
    END IF;
    SELECT spawner INTO resurrected_spawner FROM agents_meta WHERE id = 991004;
    IF resurrected_spawner <> 'agent:991002' THEN
        RAISE EXCEPTION 'resurrecting agent rewrote spawner — resurrected_spawner=%',
            resurrected_spawner;
    END IF;
END $$;
SQL

echo "-> harness switch smoke: mutable harness on agents_meta"
psql -d "$TEST_DB" -v ON_ERROR_STOP=1 <<'SQL'
-- `harness` can be switched on restart, and `agent_harness_messages` stays dropped.
INSERT INTO agents (id, label) VALUES (993001, 'harness-smoke');
INSERT INTO agents_meta (id, status, harness) VALUES (993001, 'idling', 'codex');
DO $$
DECLARE stored TEXT;
BEGIN
    IF (SELECT harness FROM agents_meta WHERE id = 993001) <> 'codex' THEN
        RAISE EXCEPTION 'the explicit harness was not stored';
    END IF;
    UPDATE agents_meta SET harness = 'meiva' WHERE id = 993001;
    SELECT harness INTO stored FROM agents_meta WHERE id = 993001;
    IF stored <> 'meiva' THEN
        RAISE EXCEPTION 'harness update did not succeed — stored=%', stored;
    END IF;
    IF to_regclass('public.agent_harness_messages') IS NOT NULL THEN
        RAISE EXCEPTION 'agent_harness_messages should be dropped';
    END IF;
END $$;
SQL

echo "-> born_spawner baseline smoke: append-only trigger"
psql -d "$TEST_DB" -v ON_ERROR_STOP=1 <<'SQL'
DO $$
DECLARE rejected_update BOOLEAN := FALSE;
BEGIN
    BEGIN
        UPDATE agents_meta SET born_spawner = 'agent:1' WHERE id = 991001;
    EXCEPTION WHEN raise_exception THEN rejected_update := TRUE;
    END;
    IF NOT rejected_update THEN
        RAISE EXCEPTION 'born_spawner update was not rejected';
    END IF;
END $$;
SQL

echo "-> convergence: db/schema.sql alone vs baseline-pending migrations (pg_dump --schema-only)"
psql -d "$ADMIN_DB" -v ON_ERROR_STOP=1 -c "CREATE DATABASE $FULL_DB"
psql -d "$FULL_DB" -v ON_ERROR_STOP=1 -q -f db/schema.sql
"${MEIVA_MIGRATION_SMOKE_PYTHON:-python}" scripts/ci/migration_smoke.py --compatible "$FULL_DB"

BASELINE_DUMP=$(mktemp)
FULL_DUMP=$(mktemp)
pg_dump -d "$TEST_DB" --schema-only -O -x > "$BASELINE_DUMP"
pg_dump -d "$FULL_DB" --schema-only -O -x > "$FULL_DUMP"
# pg_dump 17.10 emits a per-session random \restrict/\unrestrict token — strip
# it (and any other psql meta line) so the comparison is purely schema.
sed -i '' '/^\\restrict /d; /^\\unrestrict /d' "$BASELINE_DUMP" "$FULL_DUMP" 2>/dev/null     || sed -i '/^\\restrict /d; /^\\unrestrict /d' "$BASELINE_DUMP" "$FULL_DUMP"
if ! diff -u "$BASELINE_DUMP" "$FULL_DUMP"; then
    echo "FAIL: db/schema.sql is NOT the squashed net effect of the migrations —"
    echo "the diff above is what the baseline-pending migrations add/change vs"
    echo "the baseline. A new migration must also reflect its change in db/schema.sql"
    echo "and mark its name in the baseline seed when that folded delta is"
    echo "deliberately non-idempotent."
    rm -f "$BASELINE_DUMP" "$FULL_DUMP"
    exit 1
fi
rm -f "$BASELINE_DUMP" "$FULL_DUMP"
echo "ok convergence: schema.sql == baseline + ordinary migrations net schema"

echo "-> reconstruct a pre-lease schema for explicit forward apply"
psql -d "$FULL_DB" -v ON_ERROR_STOP=1 -q <<'SQL'
DROP TRIGGER agents_meta_clear_invalid_runtime_write_lease ON agents_meta;
DROP FUNCTION clear_invalid_runtime_write_lease();
ALTER TABLE agents_meta DROP COLUMN write_lease_id, DROP COLUMN runtime_activation_version;
DELETE FROM schema_migrations WHERE name = '20261129T221343_runtime-write-lease';
SQL
"${MEIVA_MIGRATION_SMOKE_PYTHON:-python}" scripts/ci/migration_smoke.py --compatible "$FULL_DB"
echo "-> explicit forward apply on the compatible schema"
"${MEIVA_MIGRATION_SMOKE_PYTHON:-python}" scripts/ci/migration_smoke.py --expanded "$FULL_DB"

echo "-> trigger smoke: a parked lease survives and a terminated lease is cleared"
psql -d "$FULL_DB" -v ON_ERROR_STOP=1 -q <<'SQL'
INSERT INTO agents (label) VALUES ('smoke-write-lease');
INSERT INTO agents_meta (id, status, machine, runtime_owner, runtime_generation, write_lease_id,
                         runtime_activation_version)
    VALUES ((SELECT max(id) FROM agents), 'running', 'smoke-machine',
            gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 1);
DO $$
DECLARE
    agent bigint := (SELECT max(id) FROM agents);
    lease uuid := (SELECT write_lease_id FROM agents_meta WHERE id = agent);
BEGIN
    UPDATE agents_meta SET status = 'idling' WHERE id = agent;
    IF (SELECT write_lease_id FROM agents_meta WHERE id = agent) IS DISTINCT FROM lease THEN
        RAISE EXCEPTION 'parking revoked the write lease';
    END IF;
    UPDATE agents_meta SET status = 'terminated', termination_source = 'user' WHERE id = agent;
    IF (SELECT write_lease_id FROM agents_meta WHERE id = agent) IS NOT NULL THEN
        RAISE EXCEPTION 'termination kept the write lease';
    END IF;
    IF (SELECT runtime_activation_version FROM agents_meta WHERE id = agent) IS DISTINCT FROM 1 THEN
        RAISE EXCEPTION 'termination cleared the write activation';
    END IF;
END $$;
SQL

echo "ok migrations apply + trigger smoke passed ($TEST_DB)"
