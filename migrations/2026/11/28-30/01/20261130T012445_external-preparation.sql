SET LOCAL search_path = public, pg_catalog;

CREATE TABLE runtime_external_preparation (
    agent_id BIGINT NOT NULL REFERENCES public.agents_meta (id) ON DELETE CASCADE,
    epoch INTEGER NOT NULL CHECK (epoch >= 0),
    record_key TEXT NOT NULL,
    document JSONB NOT NULL CHECK (jsonb_typeof(document) = 'object'),
    PRIMARY KEY (agent_id, epoch, record_key)
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, UPDATE ON public.runtime_external_preparation TO meiva_runner;
    END IF;
END $$;
