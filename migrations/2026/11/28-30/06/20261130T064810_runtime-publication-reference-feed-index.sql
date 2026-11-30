CREATE INDEX CONCURRENTLY agent_publications_visible_by_agent ON public.agent_publications USING btree (agent_id, id) WHERE ((content IS NOT NULL) OR (runtime_source_key IS NOT NULL));
