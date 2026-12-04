-- Add nullable server-side timestamps (started_at, ended_at) to agent_runtime_events
-- and retire the unused phase_changed event kind. Unknown timestamps remain NULL
-- in pairs. The check validates existing rows without rewriting them.
SET LOCAL lock_timeout = '500ms';

DO $$
BEGIN
    IF to_regclass('public.agent_runtime_events') IS NULL THEN
        RETURN;
    END IF;

    ALTER TABLE public.agent_runtime_events
        ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ,
        ADD COLUMN IF NOT EXISTS ended_at TIMESTAMPTZ,
        ADD COLUMN IF NOT EXISTS turn_anchor JSONB;

    ALTER TABLE public.agent_runtime_events
        DROP CONSTRAINT IF EXISTS agent_runtime_events_time_order_check,
        ADD CONSTRAINT agent_runtime_events_time_order_check
            CHECK (
                (started_at IS NULL AND ended_at IS NULL)
                OR (started_at IS NOT NULL AND ended_at IS NOT NULL AND ended_at >= started_at)
            ),
        DROP CONSTRAINT IF EXISTS agent_runtime_events_turn_anchor_check,
        ADD CONSTRAINT agent_runtime_events_turn_anchor_check
            CHECK (
                turn_anchor IS NULL
                OR (kind = 'turn_opened' AND jsonb_typeof(turn_anchor) = 'object')
            );

    ALTER TABLE public.agent_runtime_events
        DROP CONSTRAINT IF EXISTS agent_runtime_events_kind_check,
        ADD CONSTRAINT agent_runtime_events_kind_check CHECK (kind IN (
            'input', 'prompt', 'standing_note', 'system_return', 'reply', 'reasoning',
            'tool_call', 'tool_result', 'attachment', 'timing_amendment', 'compact', 'harness_switch',
            'input_ack', 'turn_opened', 'turn_ended', 'context_membership',
            'fault', 'history_gap'
        ));

    ALTER TABLE public.agent_runtime_events
        DROP CONSTRAINT IF EXISTS agent_runtime_events_check6,
        ADD CONSTRAINT agent_runtime_events_check6 CHECK (
            CASE kind
                WHEN 'history_gap' THEN fact_code IS NOT NULL AND fact_code BETWEEN 0 AND 2
                WHEN 'fault' THEN fact_code IS NOT NULL AND fact_code BETWEEN 0 AND 5
                ELSE fact_code IS NULL
            END
        );

    ALTER TABLE public.agent_runtime_events
        DROP CONSTRAINT IF EXISTS agent_runtime_events_check7,
        ADD CONSTRAINT agent_runtime_events_check7 CHECK (
            kind NOT IN ('input_ack', 'timing_amendment', 'history_gap', 'fault', 'context_membership')
            OR (binding_id IS NULL AND checkpoint_id IS NULL)
        );
END $$;
