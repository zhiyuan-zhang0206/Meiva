-- Quiesce database consumers and reconcile the active keep inventory before startup.
-- Lock the table so a checked row cannot gain an owner or become enabled before the drop.
LOCK TABLE schedules IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM schedules
        WHERE on_owner_terminate = 'keep' AND owner_agent_id IS NOT NULL
          AND enabled AND status NOT IN ('completed', 'cancelled')
    ) THEN
        RAISE EXCEPTION 'Active schedules still have an owner and keep policy. Reconcile their ownership before applying this migration.';
    END IF;
END $$;

-- Responses store ScheduleFullRow as a positional array. The old policy occupies
-- zero-based index 26, followed by next_launch_at and optional creator provenance.
UPDATE schedule_operation_receipts
SET response = response - 26
WHERE response ->> 26 IN ('cancel', 'keep');

-- Owner reassignments used to add cancel to fields before recording the request.
UPDATE schedule_operation_receipts
SET request = request #- '{fields,on_owner_terminate}'
WHERE request #> '{fields,on_owner_terminate}' IS NOT NULL;

ALTER TABLE schedules DROP COLUMN on_owner_terminate;

COMMENT ON COLUMN schedules.owner_agent_id IS
    'Agent this schedule speaks as and whose workspace contains its declarative run files; NULL means a system-level schedule. The SDK/API may assign it and default placement to that agent''s machine. Written into MEIVA_AGENT_ID and schedule_runs.agent_id. It controls attribution, locality, and cancellation on owner release.';
COMMENT ON COLUMN schedules.created_by_agent_id IS
    'Agent that created this schedule (provenance only). Does not affect execution identity, workspace, machine placement, or cancellation on owner release.';
CREATE OR REPLACE FUNCTION cancel_agent_schedules_on_termination()
RETURNS TRIGGER AS $$
DECLARE
    cancelled_schedules TEXT;
BEGIN
    IF NEW.status = 'terminated' AND OLD.status IS DISTINCT FROM 'terminated' THEN
        -- Restart intent is local to the releasing transaction, including
        -- savepoints; the terminate command remains the auto-resurrection fence.
        IF NEW.termination_source = 'user'
           AND current_setting('meiva.lifecycle_release', true) = 'restart' THEN
            RETURN NEW;
        END IF;

        WITH cancelled AS (
            UPDATE schedules
            SET enabled = FALSE,
                status = 'cancelled',
                next_launch_at = NULL,
                updated_at = now()
            WHERE owner_agent_id = NEW.id
              AND status NOT IN ('completed', 'cancelled')
            RETURNING id, name
        )
        SELECT string_agg(format('- #%s: %s', id, name), E'\n' ORDER BY id)
        INTO cancelled_schedules FROM cancelled;

        IF cancelled_schedules IS NOT NULL THEN
            INSERT INTO inbound_messages (agent_id, content, kind, source, payload)
            VALUES (
                NEW.id,
                'Owner termination cancelled these schedules:' || E'\n' || cancelled_schedules,
                'system_note', 'system:schedules',
                '{"note_tag": "lifecycle_terminate", "passive": true}'::jsonb
            );
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
