CREATE TABLE IF NOT EXISTS public.runtime_record_usage_pending (
    binding_id UUID NOT NULL REFERENCES public.runtime_record_bindings(binding_id) ON DELETE CASCADE,
    seal_id UUID NOT NULL,
    cut_position BIGINT NOT NULL CHECK (cut_position >= 0),
    fact_keys TEXT[] NOT NULL,
    fact_offsets BIGINT[] NOT NULL,
    fact_digests TEXT[] NOT NULL,
    PRIMARY KEY (binding_id, seal_id),
    CHECK (cardinality(fact_keys) = cardinality(fact_offsets)
           AND cardinality(fact_keys) = cardinality(fact_digests))
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, DELETE ON public.runtime_record_usage_pending TO meiva_runner;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_gateway') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.runtime_record_usage_pending TO meiva_gateway;
    END IF;
END $$;
