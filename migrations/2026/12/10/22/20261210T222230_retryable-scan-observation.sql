SET LOCAL lock_timeout = '1s';

ALTER TABLE public.runtime_record_refresh_intents
    ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT statement_timestamp();

CREATE INDEX IF NOT EXISTS notification_events_pending_id_idx
    ON public.notification_events (id)
    WHERE announced_at IS NULL;
