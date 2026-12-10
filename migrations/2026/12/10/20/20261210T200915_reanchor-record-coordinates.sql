ALTER TABLE public.runtime_source_facts
    ADD COLUMN IF NOT EXISTS retired_record_witness BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE public.agent_runtime_events
    ADD COLUMN IF NOT EXISTS record_body_unavailable BOOLEAN NOT NULL DEFAULT FALSE;

CREATE OR REPLACE FUNCTION public.guard_runtime_usage_receipt() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    IF (OLD.status, OLD.payload) IS DISTINCT FROM (NEW.status, NEW.payload)
       AND OLD.status <> 'pending' THEN
        RAISE EXCEPTION 'runtime usage evidence can be resolved once for its original call';
    END IF;
    IF OLD.seal_id IS NOT NULL AND (
        (OLD.binding_id, OLD.seal_id) IS DISTINCT FROM (NEW.binding_id, NEW.seal_id)
        OR (OLD.record_start IS DISTINCT FROM NEW.record_start
            AND (OLD.status <> 'pending' OR NEW.status <> 'pending'))
    ) THEN
        RAISE EXCEPTION 'runtime usage evidence already belongs to a seal';
    END IF;
    RETURN NEW;
END;
$$;

DO $$
BEGIN
    IF to_regrole('meiva_runner') IS NOT NULL THEN
        GRANT UPDATE (source_offset, retired_record_witness) ON public.runtime_source_facts TO meiva_runner;
        GRANT UPDATE (cut_position, fact_offsets) ON public.runtime_record_usage_pending TO meiva_runner;
        GRANT UPDATE (start_pos, end_pos, record_body_unavailable, turn_anchor)
            ON public.agent_runtime_events TO meiva_runner;
    END IF;
END $$;
