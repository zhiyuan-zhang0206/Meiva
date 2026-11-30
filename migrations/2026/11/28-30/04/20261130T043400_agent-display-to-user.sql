SET LOCAL lock_timeout = '1s';

ALTER TABLE public.agents_meta ADD COLUMN display_to_user boolean NOT NULL DEFAULT TRUE;
