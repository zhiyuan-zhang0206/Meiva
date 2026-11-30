UPDATE public.agents_meta
SET status = 'idling', display_to_user = FALSE
WHERE status = 'terminated';

-- Settle old pending work without marking it claimed or changing its original content.
UPDATE public.inbound_messages AS m
SET status = 'done',
    payload = COALESCE(m.payload, '{}'::jsonb)
        || jsonb_build_object('consumed_without_execution', true)
WHERE m.status = 'pending'
  AND EXISTS (
      SELECT 1 FROM public.inbound_messages AS t
      WHERE t.agent_id = m.agent_id AND t.id > m.id AND t.source <> 'self'
        AND t.kind = 'terminate' AND t.status = 'done'
        AND t.payload->'lifecycle_result' IS NULL
        AND t.payload->>'consumed_without_execution' IS DISTINCT FROM 'true'
  );
