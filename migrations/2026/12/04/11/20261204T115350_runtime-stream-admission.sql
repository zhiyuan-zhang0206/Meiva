ALTER TABLE public.agent_runtime_streams
    ADD COLUMN IF NOT EXISTS native_history_checkpoint_id TEXT;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT INSERT (agent_id, epoch, context_id, active, native_history_checkpoint_id)
            ON public.agent_runtime_streams TO meiva_runner;
        GRANT UPDATE (active, native_history_checkpoint_id)
            ON public.agent_runtime_streams TO meiva_runner;
    END IF;
END $$;
