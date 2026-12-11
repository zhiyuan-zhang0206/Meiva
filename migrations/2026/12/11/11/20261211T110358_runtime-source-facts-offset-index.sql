CREATE INDEX CONCURRENTLY runtime_source_facts_binding_offset_idx ON public.runtime_source_facts USING btree (binding_id, source_offset);
