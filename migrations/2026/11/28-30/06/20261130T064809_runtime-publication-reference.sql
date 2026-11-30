SET LOCAL lock_timeout = '500ms';

ALTER TABLE public.agent_publications ADD COLUMN runtime_source_key BYTEA;
ALTER TABLE public.agent_publications ADD CONSTRAINT agent_publications_runtime_source_check CHECK (
    runtime_source_key IS NULL OR (
        octet_length(runtime_source_key) = 32 AND content IS NULL AND mode IN ('naive', 'prefix')
    )
) NOT VALID;
