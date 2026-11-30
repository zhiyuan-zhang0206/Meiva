CREATE TABLE public.agent_runtime_streams (
    agent_id BIGINT PRIMARY KEY REFERENCES public.agents(id) ON DELETE CASCADE,
    last_seq BIGINT NOT NULL DEFAULT 0,
    retention_floor BIGINT NOT NULL DEFAULT 0,
    active BOOLEAN NOT NULL DEFAULT false,
    epoch INTEGER NOT NULL,
    context_id UUID NOT NULL,
    CHECK (retention_floor >= 0 AND last_seq >= retention_floor),
    FOREIGN KEY (agent_id, epoch) REFERENCES public.agent_harness_epochs(agent_id, seq)
        ON DELETE CASCADE
);

CREATE TABLE public.agent_runtime_events (
    agent_id BIGINT NOT NULL REFERENCES public.agent_runtime_streams(agent_id) ON DELETE CASCADE,
    seq BIGINT NOT NULL CHECK (seq > 0),
    epoch INTEGER NOT NULL,
    context_id UUID NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN (
        'input', 'prompt', 'standing_note', 'system_return', 'reply', 'reasoning',
        'tool_call', 'tool_result', 'attachment', 'timing_amendment', 'compact', 'harness_switch',
        'input_ack', 'turn_opened', 'turn_ended', 'phase_changed', 'context_membership',
        'fault', 'history_gap'
    )),
    source_key BYTEA NOT NULL CHECK (octet_length(source_key) = 32),
    semantic_digest BYTEA NOT NULL CHECK (octet_length(semantic_digest) = 32),
    turn_id UUID,
    block_id UUID,
    provenance TEXT NOT NULL CHECK (provenance IN (
        'native', 'provider', 'inbound', 'host', 'inherited', 'unattributed'
    )),
    visible BOOLEAN NOT NULL,
    quote_eligible BOOLEAN NOT NULL,
    binding_id UUID REFERENCES public.runtime_record_bindings(binding_id),
    checkpoint_id VARCHAR(128) CHECK (checkpoint_id ~ '^[A-Za-z0-9_-]{1,128}$'),
    start_pos BIGINT,
    end_pos BIGINT,
    block_pos BIGINT,
    anchor_digest BYTEA,
    fact_ref BIGINT,
    fact_code SMALLINT,
    related_key BYTEA CHECK (octet_length(related_key) = 32),
    member_from BIGINT,
    member_to BIGINT,
    PRIMARY KEY (agent_id, seq),
    UNIQUE (agent_id, source_key),
    FOREIGN KEY (agent_id, epoch) REFERENCES public.agent_harness_epochs(agent_id, seq)
        ON DELETE CASCADE,
    CHECK (
        (binding_id IS NOT NULL AND checkpoint_id IS NULL AND end_pos IS NOT NULL)
        OR (binding_id IS NULL AND checkpoint_id IS NOT NULL AND end_pos IS NOT NULL)
        OR (binding_id IS NULL AND checkpoint_id IS NULL AND start_pos IS NULL
            AND end_pos IS NULL AND block_pos IS NULL AND anchor_digest IS NULL)
    ),
    CHECK ((binding_id IS NULL AND checkpoint_id IS NULL) OR (
        start_pos IS NOT NULL AND start_pos >= 0
        AND (end_pos IS NULL OR end_pos > start_pos)
        AND block_pos IS NOT NULL AND block_pos >= 0
        AND anchor_digest IS NOT NULL AND octet_length(anchor_digest) = 32
    )),
    CHECK (NOT quote_eligible OR (visible AND (binding_id IS NOT NULL OR checkpoint_id IS NOT NULL))),
    CHECK (
        (kind = 'context_membership' AND member_from IS NOT NULL AND member_to IS NOT NULL
            AND member_from > 0 AND member_from <= member_to AND member_to < seq)
        OR (kind <> 'context_membership' AND member_from IS NULL AND member_to IS NULL)
    ),
    CHECK (
        CASE kind
            WHEN 'input_ack' THEN fact_ref IS NOT NULL AND fact_ref > 0
            WHEN 'timing_amendment' THEN fact_ref IS NOT NULL AND fact_ref >= 0
            ELSE fact_ref IS NULL
        END
    ),
    CHECK ((kind = 'timing_amendment') = (related_key IS NOT NULL)),
    CHECK (
        CASE kind
            WHEN 'phase_changed' THEN fact_code IS NOT NULL AND fact_code BETWEEN 0 AND 2
            WHEN 'history_gap' THEN fact_code IS NOT NULL AND fact_code BETWEEN 0 AND 2
            WHEN 'fault' THEN fact_code IS NOT NULL AND fact_code BETWEEN 0 AND 5
            ELSE fact_code IS NULL
        END
    ),
    CHECK (kind NOT IN ('input_ack', 'timing_amendment', 'phase_changed', 'history_gap',
                       'fault', 'context_membership') OR (binding_id IS NULL AND checkpoint_id IS NULL))
);
CREATE INDEX agent_runtime_events_context ON public.agent_runtime_events (agent_id, context_id, seq);
CREATE INDEX agent_runtime_events_turn ON public.agent_runtime_events (agent_id, turn_id, seq)
    WHERE block_id IS NOT NULL;

CREATE TABLE public.agent_runtime_legacy_aliases (
    agent_id BIGINT NOT NULL,
    namespace SMALLINT NOT NULL CHECK (namespace >= 0),
    alias_digest BYTEA NOT NULL CHECK (octet_length(alias_digest) = 32),
    seq BIGINT NOT NULL,
    quote_eligible BOOLEAN NOT NULL,
    PRIMARY KEY (agent_id, namespace, alias_digest),
    FOREIGN KEY (agent_id, seq) REFERENCES public.agent_runtime_events(agent_id, seq) ON DELETE CASCADE
);

CREATE TABLE public.agent_runtime_import_proofs (
    agent_id BIGINT NOT NULL REFERENCES public.agent_runtime_streams(agent_id) ON DELETE CASCADE,
    epoch INTEGER NOT NULL,
    inventory_digest BYTEA NOT NULL CHECK (octet_length(inventory_digest) = 32),
    source_cut UUID,
    mapping_digest BYTEA NOT NULL CHECK (octet_length(mapping_digest) = 32),
    first_seq BIGINT,
    last_seq BIGINT,
    parent_count BIGINT NOT NULL CHECK (parent_count >= 0),
    alias_count BIGINT NOT NULL CHECK (alias_count >= 0),
    gap_count BIGINT NOT NULL CHECK (gap_count >= 0),
    unresolved_count BIGINT NOT NULL CHECK (unresolved_count >= 0),
    result SMALLINT NOT NULL CHECK (result BETWEEN 0 AND 3),
    PRIMARY KEY (agent_id, epoch),
    FOREIGN KEY (agent_id, epoch) REFERENCES public.agent_harness_epochs(agent_id, seq) ON DELETE CASCADE,
    CHECK ((first_seq IS NULL AND last_seq IS NULL) OR (
        first_seq IS NOT NULL AND last_seq IS NOT NULL AND first_seq > 0 AND last_seq >= first_seq
    ))
);

CREATE TABLE public.agent_runtime_effect_cursors (
    agent_id BIGINT NOT NULL REFERENCES public.agent_runtime_streams(agent_id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('usage', 'publication')),
    last_no BIGINT NOT NULL DEFAULT 0,
    contiguous_acked BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (agent_id, kind),
    CHECK (contiguous_acked >= 0 AND last_no >= contiguous_acked)
);

CREATE TABLE public.agent_runtime_effects (
    agent_id BIGINT NOT NULL,
    kind TEXT NOT NULL,
    effect_no BIGINT NOT NULL CHECK (effect_no > 0),
    business_key VARCHAR(512) NOT NULL CHECK (length(business_key) > 0),
    source_key BYTEA,
    receipt_ref UUID,
    receipt_digest BYTEA NOT NULL CHECK (octet_length(receipt_digest) = 32),
    delivery_mode TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'missing_evidence', 'acked')),
    PRIMARY KEY (agent_id, kind, business_key),
    UNIQUE (agent_id, kind, effect_no),
    FOREIGN KEY (agent_id, kind) REFERENCES public.agent_runtime_effect_cursors(agent_id, kind)
        ON DELETE CASCADE,
    FOREIGN KEY (agent_id, source_key) REFERENCES public.agent_runtime_events(agent_id, source_key),
    CHECK (
        (kind = 'usage' AND delivery_mode IS NULL AND (receipt_ref IS NOT NULL OR state = 'missing_evidence'))
        OR (kind = 'publication' AND receipt_ref IS NULL AND source_key IS NOT NULL
            AND delivery_mode IS NOT NULL AND delivery_mode IN ('naive', 'prefix'))
    )
);
CREATE INDEX agent_runtime_effects_pending ON public.agent_runtime_effects (agent_id, kind, effect_no)
    WHERE state <> 'acked';

-- The isolated importer can write unpublished streams only.
ALTER TABLE public.agent_runtime_streams ENABLE ROW LEVEL SECURITY;
CREATE POLICY runtime_stream_staging ON public.agent_runtime_streams
    USING (NOT COALESCE(pg_has_role(current_user, to_regrole('meiva_timeline_staging'), 'USAGE'), false) OR NOT active);

ALTER TABLE public.agent_runtime_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY runtime_events_staging ON public.agent_runtime_events
    USING (NOT COALESCE(pg_has_role(current_user, to_regrole('meiva_timeline_staging'), 'USAGE'), false) OR EXISTS (
        SELECT FROM public.agent_runtime_streams s
        WHERE s.agent_id = agent_runtime_events.agent_id AND NOT s.active
    ));

ALTER TABLE public.agent_runtime_legacy_aliases ENABLE ROW LEVEL SECURITY;
CREATE POLICY runtime_legacy_aliases_staging ON public.agent_runtime_legacy_aliases
    USING (NOT COALESCE(pg_has_role(current_user, to_regrole('meiva_timeline_staging'), 'USAGE'), false) OR EXISTS (
        SELECT FROM public.agent_runtime_streams s
        WHERE s.agent_id = agent_runtime_legacy_aliases.agent_id AND NOT s.active
    ));

ALTER TABLE public.agent_runtime_import_proofs ENABLE ROW LEVEL SECURITY;
CREATE POLICY runtime_import_proofs_staging ON public.agent_runtime_import_proofs
    USING (NOT COALESCE(pg_has_role(current_user, to_regrole('meiva_timeline_staging'), 'USAGE'), false) OR EXISTS (
        SELECT FROM public.agent_runtime_streams s
        WHERE s.agent_id = agent_runtime_import_proofs.agent_id AND NOT s.active
    ));

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'meiva_gateway') THEN
        REVOKE INSERT, UPDATE, DELETE ON public.agent_runtime_streams, public.agent_runtime_events
            FROM meiva_gateway;
        REVOKE ALL ON public.agent_runtime_import_proofs, public.agent_runtime_legacy_aliases,
            public.agent_runtime_effect_cursors, public.agent_runtime_effects FROM meiva_gateway;
        GRANT SELECT ON public.agent_runtime_streams, public.agent_runtime_events TO meiva_gateway;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        REVOKE ALL ON public.agent_runtime_import_proofs, public.agent_runtime_legacy_aliases FROM meiva_runner;
        GRANT SELECT ON public.agent_runtime_streams TO meiva_runner;
        GRANT UPDATE (last_seq, epoch, context_id) ON public.agent_runtime_streams TO meiva_runner;
        GRANT SELECT, INSERT ON public.agent_runtime_events, public.agent_runtime_effect_cursors,
            public.agent_runtime_effects TO meiva_runner;
        GRANT UPDATE (last_no, contiguous_acked) ON public.agent_runtime_effect_cursors TO meiva_runner;
        GRANT UPDATE (state) ON public.agent_runtime_effects TO meiva_runner;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'meiva_timeline_staging') THEN
        GRANT USAGE ON SCHEMA public TO meiva_timeline_staging;
        GRANT SELECT ON public.schema_migrations TO meiva_timeline_staging;
        GRANT SELECT ON public.runtime_record_bindings, public.runtime_source_watermarks,
            public.runtime_source_seals TO meiva_timeline_staging;
        GRANT SELECT ON public.agent_runtime_streams TO meiva_timeline_staging;
        GRANT INSERT (agent_id, epoch, context_id) ON public.agent_runtime_streams TO meiva_timeline_staging;
        GRANT SELECT, INSERT ON public.agent_runtime_events,
            public.agent_runtime_legacy_aliases, public.agent_runtime_import_proofs TO meiva_timeline_staging;
        GRANT UPDATE (last_seq) ON public.agent_runtime_streams TO meiva_timeline_staging;
        GRANT UPDATE (mapping_digest, last_seq, parent_count, alias_count)
            ON public.agent_runtime_import_proofs TO meiva_timeline_staging;
    END IF;
END $$;
