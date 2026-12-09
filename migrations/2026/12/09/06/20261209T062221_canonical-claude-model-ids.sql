-- A trailing `[1m]` is Claude Code's context-window selector, not part of a model ID: the
-- platform lists, stores and bills `claude-fable-5-2`, never `claude-fable-5-2[1m]`
-- (base/agents/docs/harness/harness-models.md). Rewrite every stored model pin that a caller
-- wrote while the probe still listed the selector: agent pins, the spawn form's remembered
-- model, and restart commands that have not been applied yet.

UPDATE public.agents_meta
SET config_overlay = jsonb_set(
    config_overlay, '{llm_model}', to_jsonb(left(config_overlay->>'llm_model', -4))
)
WHERE jsonb_typeof(config_overlay->'llm_model') = 'string'
  AND lower(config_overlay->>'llm_model') LIKE '%[1m]';

UPDATE public.agents_meta
SET birth_config = jsonb_set(
    birth_config, '{llm_model}', to_jsonb(left(birth_config->>'llm_model', -4))
)
WHERE jsonb_typeof(birth_config->'llm_model') = 'string'
  AND lower(birth_config->>'llm_model') LIKE '%[1m]';

UPDATE public.user_settings
SET value = to_jsonb(left(value#>>'{}', -4)), updated_at = now()
WHERE key = 'behavior.spawn_model'
  AND jsonb_typeof(value) = 'string'
  AND lower(value#>>'{}') LIKE '%[1m]';

-- A queued restart carries its overlay at `config_overlay` (native) or
-- `restart_transition.config_overlay` (applied at the turn boundary).
UPDATE public.inbound_messages
SET payload = jsonb_set(
    payload,
    '{config_overlay,llm_model}',
    to_jsonb(left(payload#>>'{config_overlay,llm_model}', -4))
)
WHERE kind = 'restart'
  AND status IN ('pending', 'claimed')
  AND jsonb_typeof(payload#>'{config_overlay,llm_model}') = 'string'
  AND lower(payload#>>'{config_overlay,llm_model}') LIKE '%[1m]';

UPDATE public.inbound_messages
SET payload = jsonb_set(
    payload,
    '{restart_transition,config_overlay,llm_model}',
    to_jsonb(left(payload#>>'{restart_transition,config_overlay,llm_model}', -4))
)
WHERE kind = 'restart'
  AND status IN ('pending', 'claimed')
  AND jsonb_typeof(payload#>'{restart_transition,config_overlay,llm_model}') = 'string'
  AND lower(payload#>>'{restart_transition,config_overlay,llm_model}') LIKE '%[1m]';
