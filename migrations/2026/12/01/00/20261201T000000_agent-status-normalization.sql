UPDATE public.agents_meta
SET status = 'idling', display_to_user = FALSE
WHERE status = 'terminated';
