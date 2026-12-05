SET LOCAL lock_timeout = '1s';

LOCK TABLE public.runtime_record_refresh_intents IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (
        SELECT FROM pg_attribute
        WHERE attrelid = 'public.runtime_record_refresh_intents'::regclass
          AND attname = 'announced_at' AND NOT attisdropped
    ) THEN
        DELETE FROM public.runtime_record_refresh_intents WHERE announced_at IS NOT NULL;
        ALTER TABLE public.runtime_record_refresh_intents DROP COLUMN announced_at;
    END IF;

    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        REVOKE UPDATE ON public.runtime_record_refresh_intents FROM meiva_runner;
        GRANT DELETE ON public.runtime_record_refresh_intents TO meiva_runner;
    END IF;
END $$;
