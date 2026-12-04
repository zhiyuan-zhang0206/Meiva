ALTER TABLE public.agent_runtime_streams
    ADD COLUMN IF NOT EXISTS admitted_history_cutoff_at TIMESTAMPTZ;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT INSERT (agent_id, epoch, context_id, active, admitted_history_cutoff_at)
            ON public.agent_runtime_streams TO meiva_runner;
        GRANT UPDATE (active, admitted_history_cutoff_at)
            ON public.agent_runtime_streams TO meiva_runner;
    END IF;
END $$;
