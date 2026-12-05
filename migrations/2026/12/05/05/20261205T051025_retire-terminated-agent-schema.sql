LOCK TABLE public.agents_meta, public.inbound_messages IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF (SELECT count(*) FROM public.schema_migrations WHERE name IN (
        '20261201T000001_retire-lifecycle-interval-trigger',
        '20261201T000000_agent-status-normalization',
        '20261201T010000_retire-legacy-agent-settings'
    )) <> 3 THEN
        RAISE EXCEPTION 'Apply the lifecycle interval retirement, agent status normalization, and legacy agent settings migrations before retiring the terminated state.';
    END IF;
    IF EXISTS (SELECT FROM public.agents_meta WHERE status = 'terminated' OR termination_source IS NOT NULL) THEN
        RAISE EXCEPTION 'Normalize legacy agent status and termination provenance before retiring the terminated state.';
    END IF;
    IF EXISTS (SELECT FROM public.inbound_messages WHERE kind IN ('terminate', 'resurrect') AND status <> 'done') THEN
        RAISE EXCEPTION 'Settle outstanding terminate and resurrect commands before retiring the terminated state.';
    END IF;
END $$;

-- Preserve the completed external terminate cutoff before removing it from readers.
WITH cutoffs AS (
    SELECT agent_id, max(id) AS last_terminate
    FROM public.inbound_messages
    WHERE kind = 'terminate' AND status = 'done' AND source <> 'self'
      AND payload->'lifecycle_result' IS NULL
      AND payload->>'consumed_without_execution' IS DISTINCT FROM 'true'
    GROUP BY agent_id
)
UPDATE public.inbound_messages AS m
SET status = 'done',
    payload = COALESCE(m.payload, '{}'::jsonb)
        || jsonb_build_object('consumed_without_execution', true)
FROM cutoffs
WHERE m.agent_id = cutoffs.agent_id AND m.id < cutoffs.last_terminate
  AND m.status IN ('pending', 'claimed');

-- A completed terminate at or after the halt already exempted it from admission.
-- Preserve cooldowns owned by other recovery paths.
UPDATE public.agents_meta AS m
SET permanent_reject_streak = 0,
    last_permanent_reject_reason = NULL,
    recovery_halted_at = NULL,
    wake_suppressed_until = CASE WHEN wake_suppress_reason = 'permanent_provider_reject'
        THEN NULL ELSE wake_suppressed_until END,
    wake_suppress_reason = CASE WHEN wake_suppress_reason = 'permanent_provider_reject'
        THEN NULL ELSE wake_suppress_reason END
WHERE m.permanent_reject_streak >= 1 AND m.recovery_halted_at IS NOT NULL
  AND EXISTS (
      SELECT FROM public.inbound_messages AS t
      WHERE t.agent_id = m.id AND t.kind = 'terminate' AND t.status = 'done'
        AND t.payload->'lifecycle_result' IS NULL
        AND t.payload->>'consumed_without_execution' IS DISTINCT FROM 'true'
        AND COALESCE(t.claimed_at, t.created_at) >= m.recovery_halted_at
  );

DROP TRIGGER agents_meta_cancel_schedules ON public.agents_meta;
DROP FUNCTION public.cancel_agent_schedules_on_termination();
DROP INDEX public.agents_meta_live_roster_idx;

ALTER TABLE public.agents_meta
    DROP CONSTRAINT agents_meta_status_check,
    ADD CONSTRAINT agents_meta_status_check CHECK (status IN ('running', 'idling')),
    DROP COLUMN termination_source;

ALTER TABLE public.inbound_messages
    ADD CONSTRAINT inbound_messages_retired_lifecycle_done
    CHECK (kind NOT IN ('terminate', 'resurrect') OR status = 'done');

DROP TRIGGER agents_meta_clear_invalid_runtime_write_lease ON public.agents_meta;
CREATE TRIGGER agents_meta_clear_invalid_runtime_write_lease
BEFORE UPDATE OF machine, runtime_owner, runtime_generation, harness ON public.agents_meta
FOR EACH ROW
WHEN (
    OLD.write_lease_id IS NOT NULL AND (
        NEW.machine IS DISTINCT FROM OLD.machine
        OR NEW.runtime_owner IS DISTINCT FROM OLD.runtime_owner
        OR NEW.runtime_generation IS DISTINCT FROM OLD.runtime_generation
        OR NEW.harness IS DISTINCT FROM OLD.harness
    )
)
EXECUTE FUNCTION clear_invalid_runtime_write_lease();
