CREATE TABLE IF NOT EXISTS public.runtime_harness_session_facts (
    agent_id BIGINT NOT NULL REFERENCES public.agents(id) ON DELETE CASCADE,
    harness TEXT NOT NULL,
    session_id TEXT NOT NULL,
    created_epoch INTEGER CHECK (created_epoch >= 0),
    blocked_epoch INTEGER CHECK (blocked_epoch >= 0),
    PRIMARY KEY (agent_id, harness, session_id),
    CHECK (created_epoch IS NOT NULL OR blocked_epoch IS NOT NULL)
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, UPDATE ON public.runtime_harness_session_facts TO meiva_runner;
    END IF;
END $$;
