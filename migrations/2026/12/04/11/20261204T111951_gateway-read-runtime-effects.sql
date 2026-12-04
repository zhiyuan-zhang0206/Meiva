DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'meiva_gateway') THEN
        GRANT SELECT ON public.agent_runtime_effects TO meiva_gateway;
    END IF;
END $$;
