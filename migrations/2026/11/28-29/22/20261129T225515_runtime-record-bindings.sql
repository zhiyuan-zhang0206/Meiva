SET LOCAL search_path = public, pg_catalog;

CREATE TABLE runtime_record_bindings (
    binding_id UUID PRIMARY KEY,
    agent_id BIGINT NOT NULL,
    epoch INTEGER NOT NULL,
    session_id TEXT,
    harness TEXT NOT NULL,
    machine TEXT NOT NULL,
    placement_revision BIGINT NOT NULL CHECK (placement_revision >= 0),
    process_generation BIGINT NOT NULL CHECK (process_generation >= 0),
    state TEXT NOT NULL CHECK (state IN (
        'launch_pending', 'active', 'recovering', 'sealed', 'compatibility_read_only'
    )),
    clone_floor_ref TEXT,
    interest BOOLEAN NOT NULL DEFAULT TRUE,
    next_check_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    revision BIGINT NOT NULL DEFAULT 0 CHECK (revision >= 0),
    CONSTRAINT runtime_record_bindings_epoch_fkey
        FOREIGN KEY (agent_id, epoch) REFERENCES public.agent_harness_epochs (agent_id, seq)
        ON DELETE CASCADE,
    CONSTRAINT runtime_record_bindings_live_session
        CHECK (session_id IS NOT NULL OR state IN ('launch_pending', 'compatibility_read_only'))
);

CREATE INDEX runtime_record_bindings_epoch_idx
    ON public.runtime_record_bindings (agent_id, epoch);
CREATE UNIQUE INDEX runtime_record_bindings_active_idx
    ON public.runtime_record_bindings (agent_id, epoch)
    WHERE state IN ('launch_pending', 'active');
CREATE INDEX runtime_record_bindings_interest_idx
    ON public.runtime_record_bindings (machine, interest, next_check_at, binding_id);

CREATE TABLE runtime_source_watermarks (
    binding_id UUID NOT NULL REFERENCES public.runtime_record_bindings (binding_id) ON DELETE CASCADE,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('record', 'timing', 'input_ledger')),
    source_identity TEXT NOT NULL,
    locator TEXT NOT NULL,
    record_revision TEXT NOT NULL,
    epoch_start BIGINT NOT NULL CHECK (epoch_start >= 0),
    legacy_settled_cut BIGINT NOT NULL,
    handoff_end BIGINT NOT NULL,
    range_end BIGINT,
    start_anchor_digest TEXT NOT NULL,
    handoff_anchor_digest TEXT NOT NULL,
    end_anchor_digest TEXT,
    complete_position BIGINT NOT NULL CHECK (complete_position >= 0),
    ordinal BIGINT NOT NULL CHECK (ordinal >= 0),
    anchor_digest TEXT NOT NULL,
    pending_refs TEXT[] NOT NULL DEFAULT '{}',
    settled_keys TEXT[] NOT NULL DEFAULT '{}',
    seal_id UUID,
    observation TEXT,
    PRIMARY KEY (binding_id, source_kind),
    CONSTRAINT runtime_source_watermarks_initial_cuts CHECK (
        epoch_start <= legacy_settled_cut AND legacy_settled_cut <= handoff_end
    ),
    CONSTRAINT runtime_source_watermarks_bounds CHECK (
        source_kind = 'timing' OR (
            legacy_settled_cut <= complete_position
            AND (range_end IS NULL OR (handoff_end <= range_end AND complete_position <= range_end))
        )
    ),
    CONSTRAINT runtime_source_watermarks_end_anchor
        CHECK ((range_end IS NULL) = (end_anchor_digest IS NULL))
);

CREATE INDEX runtime_source_watermarks_identity_idx
    ON public.runtime_source_watermarks (source_identity, record_revision);

CREATE TABLE runtime_source_seals (
    binding_id UUID NOT NULL,
    source_kind TEXT NOT NULL,
    seal_id UUID NOT NULL,
    batch_digest TEXT NOT NULL,
    PRIMARY KEY (binding_id, source_kind, seal_id),
    FOREIGN KEY (binding_id, source_kind)
        REFERENCES public.runtime_source_watermarks (binding_id, source_kind) ON DELETE CASCADE
);

CREATE TABLE runtime_source_facts (
    binding_id UUID NOT NULL,
    source_kind TEXT NOT NULL,
    fact_key TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    source_offset BIGINT NOT NULL CHECK (source_offset >= 0),
    PRIMARY KEY (binding_id, source_kind, fact_key),
    FOREIGN KEY (binding_id, source_kind)
        REFERENCES public.runtime_source_watermarks (binding_id, source_kind) ON DELETE CASCADE
);

CREATE TABLE runtime_record_refresh_intents (
    binding_id UUID NOT NULL,
    source_kind TEXT NOT NULL,
    source_key TEXT NOT NULL,
    announced_at TIMESTAMPTZ,
    PRIMARY KEY (binding_id, source_kind, source_key),
    FOREIGN KEY (binding_id, source_kind)
        REFERENCES public.runtime_source_watermarks (binding_id, source_kind) ON DELETE CASCADE
);

CREATE INDEX runtime_record_refresh_intents_pending_idx
    ON public.runtime_record_refresh_intents (binding_id, source_kind, source_key)
    WHERE announced_at IS NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, UPDATE ON
            public.runtime_record_bindings, public.runtime_source_watermarks TO meiva_runner;
        GRANT SELECT, INSERT ON public.runtime_source_seals, public.runtime_source_facts TO meiva_runner;
        GRANT UPDATE (content_digest) ON public.runtime_source_facts TO meiva_runner;
        GRANT SELECT, INSERT, UPDATE ON public.runtime_record_refresh_intents TO meiva_runner;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_gateway') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON
            public.runtime_record_bindings, public.runtime_source_watermarks,
            public.runtime_source_seals, public.runtime_source_facts,
            public.runtime_record_refresh_intents TO meiva_gateway;
    END IF;
END $$;
