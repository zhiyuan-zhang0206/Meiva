SET LOCAL lock_timeout = '1s';

-- Retire the unused cluster-wide agent model selection.
DROP TABLE IF EXISTS public.cluster_defaults;
