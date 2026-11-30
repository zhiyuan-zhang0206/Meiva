SET LOCAL lock_timeout = '500ms';

CREATE TABLE IF NOT EXISTS public.agent_runtime_usage_receipts (
    receipt_id UUID PRIMARY KEY,
    agent_id BIGINT NOT NULL REFERENCES public.agent_runtime_streams(agent_id) ON DELETE CASCADE,
    epoch INTEGER NOT NULL CHECK (epoch >= 0),
    harness TEXT NOT NULL CHECK (harness IN ('meiva', 'codex', 'claude_code', 'antigravity')),
    session_id TEXT NOT NULL CHECK (length(session_id) BETWEEN 1 AND 512),
    generation TEXT NOT NULL CHECK (length(generation) BETWEEN 1 AND 64),
    turn_id TEXT NOT NULL CHECK (length(turn_id) BETWEEN 1 AND 512),
    business_key VARCHAR(512) NOT NULL CHECK (length(business_key) > 0),
    model TEXT NOT NULL CHECK (length(model) BETWEEN 1 AND 512),
    status TEXT NOT NULL CHECK (status IN ('complete', 'partial', 'faulted', 'interrupted', 'pending', 'missing')),
    payload BYTEA CHECK (octet_length(payload) BETWEEN 1 AND 8192),
    native_checkpoint_id VARCHAR(128),
    record_key TEXT CHECK (length(record_key) BETWEEN 1 AND 1024),
    pricing TEXT,
    record_start BIGINT CHECK (record_start >= 0),
    binding_id UUID,
    seal_id UUID,
    UNIQUE (agent_id, business_key),
    CHECK ((payload IS NULL) = (status IN ('pending', 'missing'))),
    CHECK ((binding_id IS NULL) = (seal_id IS NULL)),
    CHECK ((binding_id IS NULL) = (record_start IS NULL)),
    CHECK (
        (harness = 'meiva' AND native_checkpoint_id IS NOT NULL AND seal_id IS NULL)
        OR (harness <> 'meiva' AND native_checkpoint_id IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS agent_runtime_usage_unsealed
    ON public.agent_runtime_usage_receipts (agent_id, epoch, harness, session_id, generation, business_key)
    WHERE harness <> 'meiva' AND seal_id IS NULL;

CREATE FUNCTION public.guard_runtime_usage_receipt() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    IF (OLD.status, OLD.payload) IS DISTINCT FROM (NEW.status, NEW.payload)
       AND OLD.status <> 'pending' THEN
        RAISE EXCEPTION 'runtime usage evidence can be resolved once for its original call';
    END IF;
    IF OLD.seal_id IS NOT NULL
       AND (OLD.binding_id, OLD.seal_id, OLD.record_start)
           IS DISTINCT FROM (NEW.binding_id, NEW.seal_id, NEW.record_start) THEN
        RAISE EXCEPTION 'runtime usage evidence already belongs to a seal';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER runtime_usage_receipt_guard
    BEFORE UPDATE ON public.agent_runtime_usage_receipts
    FOR EACH ROW EXECUTE FUNCTION public.guard_runtime_usage_receipt();

REVOKE ALL ON public.agent_runtime_usage_receipts FROM PUBLIC;
DO $$
BEGIN
    IF to_regrole('meiva_gateway') IS NOT NULL THEN
        REVOKE ALL ON public.agent_runtime_usage_receipts FROM meiva_gateway;
    END IF;
    IF to_regrole('meiva_runner') IS NOT NULL THEN
        GRANT SELECT, INSERT ON public.agent_runtime_usage_receipts TO meiva_runner;
        GRANT UPDATE (binding_id, seal_id, record_start, status, payload) ON public.agent_runtime_usage_receipts TO meiva_runner;
    END IF;
END;
$$;
