CREATE TABLE IF NOT EXISTS public.runtime_record_input_bindings (
    binding_id UUID NOT NULL REFERENCES public.runtime_record_bindings(binding_id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    original_offset BIGINT NOT NULL CHECK (original_offset >= 0),
    current_offset BIGINT CHECK (current_offset >= 0),
    row_digest TEXT CHECK (length(row_digest) = 64),
    pending BOOLEAN NOT NULL DEFAULT TRUE,
    PRIMARY KEY (binding_id, key, original_offset),
    CHECK ((current_offset IS NULL) = (row_digest IS NULL))
);

CREATE INDEX IF NOT EXISTS runtime_record_input_bindings_pending
    ON public.runtime_record_input_bindings (binding_id) WHERE pending;

DO $$
BEGIN
    IF to_regrole('meiva_runner') IS NOT NULL THEN
        GRANT SELECT, INSERT, UPDATE ON public.runtime_record_input_bindings TO meiva_runner;
    END IF;
    IF to_regrole('meiva_gateway') IS NOT NULL THEN
        REVOKE INSERT, UPDATE, DELETE ON public.runtime_record_input_bindings FROM meiva_gateway;
        GRANT SELECT ON public.runtime_record_input_bindings TO meiva_gateway;
    END IF;
END $$;
