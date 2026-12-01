-- Status normalization rewrites legacy rows without starting a new lifecycle.
-- Keep the historical ledger while retiring the trigger that writes it.
DROP TRIGGER agents_meta_lifecycle_interval ON public.agents_meta;
DROP FUNCTION public.record_agent_lifecycle_interval();
