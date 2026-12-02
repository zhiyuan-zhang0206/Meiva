-- Birth transactions run under meiva_gateway and activate agent_runtime_streams
-- for every newly spawned or forked agent; UPDATE and DELETE stay revoked.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_gateway')
       AND to_regclass('public.agent_runtime_streams') IS NOT NULL THEN
        GRANT INSERT ON public.agent_runtime_streams TO meiva_gateway;
    END IF;
END $$;
