SET LOCAL lock_timeout = '1s';

ALTER TABLE public.runtime_record_refresh_intents
    ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT statement_timestamp();
