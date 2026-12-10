CREATE INDEX CONCURRENTLY notification_events_pending_id_idx ON public.notification_events USING btree (id) WHERE (announced_at IS NULL);
