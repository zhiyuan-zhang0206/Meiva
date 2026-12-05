-- Meiva schema — the squashed **baseline**: the full current schema a fresh DB
-- bootstraps from. Since the 2026-07-19 re-baseline this file IS the source of
-- truth for the current schema (history through sequential 0001..0081 was folded
-- in). A schema change ships as a `migrations/YYYYMMDDTHHMMSS_*.sql` delta AND is
-- reflected here, so this file always describes the latest schema.
--
-- Who uses this file (fresh-DB bootstrap — applies the whole baseline):
--   - `base.cluster.provision_database` — a new cluster's DB is created and this
--     file applied as the owning role (the real production fresh-bootstrap path)
--   - `tests/conftest.py` / `tests/e2e/conftest.py` execute the whole file each session
--     when creating an independent test DB
--   - `tests/test_agent_status_schema_sync.py` directly parses this file to verify CHECK
--     constraint sync
--
-- Who does not use this file:
--   - `base.deploy.schema.migrations.apply_pending_migrations` — it applies the post-baseline
--     `migrations/*.sql` deltas one by one, doesn't read this file. A fresh DB is
--     already at the baseline (via one of the paths above), so apply then only
--     runs deltas not already folded into this file's applied-set seed;
--     production self-update goes through it.
--
-- Postgres trust boundary:
--   - The `meiva_gateway` service dials the cluster-main role, which owns this
--     schema and is the only role allowed DDL or unbounded application writes.
--   - `meiva_runner` is a separate LOGIN NOSUPERUSER role. It has SELECT over the
--     public schema but may write only runner-local surfaces: inbound_messages
--     (claiming and self-lifecycle); agents_meta and agents (process state and
--     its own label); machine_units and machines (unit registration);
--     api_idempotency (runner /ops dedupe);
--     agent_shell_ttls (runner INSERT,
--     UPDATE and DELETE for persistent-shell creation, renewal, and terminal
--     cleanup); heartbeat_pause_log (pause history); agent_harness_epochs
--     (the row a harness switch closes and opens); and the LangGraph
--     checkpoints, checkpoint_blobs, and checkpoint_writes (agent state).
--   - `base.cluster.authority.groups.ensure_groups` is the sole grant list and
--     re-affirms it after migrations. All other writes travel through
--     `meiva_gateway`, so runner credentials cannot create agents, run DDL, or
--     mutate gateway-owned tables.
--
-- LangGraph PostgresSaver creates only at fresh install; later versions are
-- mirrored by Meiva timestamp migrations:
--   checkpoints / checkpoint_blobs / checkpoint_writes / checkpoint_migrations
-- Here we only manage our own tables:
--   agents            — agent identity + label (id also doubles as the LangGraph thread_id,
--                       the value is fed via str(id) into config["configurable"]["thread_id"];
--                       compact modifies messages in place, **does not create a new agent**)
--   agents_meta       — agent process lifecycle (1:1 with agents.id).
--                       spawn_agent INSERT unclaimed 'idling' → process claim
--                       UPDATE to 'running' → claim wait returns to 'idling' →
--                       got batch → 'running' → terminate path UPDATE 'terminated'
--   inbound_messages  — any trigger entering the agent (kinds enumerated in the CHECK constraint below)

-- ─────────────── agents ───────────────
-- The agents table is the source of truth for agent identity. id also doubles as LangGraph's thread_id
-- (PostgresSaver writes str(agents.id) into the checkpoints.thread_id column; "thread_id" is a wire constraint
-- internal to the framework, but externally we standardize on the "agent" naming).
--
-- label NULL = "unset": when spawn carries a prompt, the gateway BackgroundTask runs the LLM
-- to generate a short name, UPDATE WHERE label IS NULL CAS writes it in; on failure / spawn without prompt
-- the label stays NULL, and the frontend shows fallback "#N".
--
-- label_user_set: a sticky bit for whether the user has actively PATCHed. Any direction (set non-empty / reset
-- back to NULL) sets true; the LLM CAS adds `AND NOT label_user_set` — after a user reset, the LLM no
-- longer overwrites (otherwise it would break the "I want default to show #N" intent).
CREATE TABLE agents (
    id              BIGSERIAL PRIMARY KEY,
    label           TEXT,
    label_user_set  BOOLEAN NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- ids are 1-based (BIGSERIAL auto-assigns from 1); a non-positive id can
    -- only come from a buggy direct DB write. Reject it at the storage layer so
    -- no such write lands a ghost row, complementing the gateway's gt=0 API
    -- guard. (`meiva.AGENT_ID`'s pre-assignment placeholder is None, outside this
    -- id space, so a premature write fails on NOT NULL rather than reaching
    -- here.)
    CONSTRAINT agents_id_positive CHECK (id > 0)
);

-- ─────────────── agents_meta ───────────────
-- Agent process lifecycle table. 1:1 with agents — an agent process is forever bound to
-- a single agents row, and the concepts "agent" and "conversation" are unified.
--
-- State machine:
--   idling     — waiting for inbound work; owned by no host boot until its next admission
--   running    — a hosted turn admitted by the agent-host of the row's machine (one host per machine);
--                running an LLM / exec turn (any node: claim got a batch / before_llm / llm /
--                before_exec / exec / after_exec)
--   terminated — the agent ended; its history stays
--
-- Admission is one UPDATE (agent/ownership/hosted.py:admit_hosted_runtime): it claims the machine's own
-- running/idling row, writes runtime_owner (the host boot) and keeps runtime_generation while the same
-- boot admits again, minting a new one otherwise. The host settles its machine's `running` rows to
-- `idling` once, when it starts.
--
-- A "terminated" row can be UPDATEd back to 'idling' by resurrect_agent (agent + checkpoints + messages
-- all present, the agent picks up from its last state when woken).
--
-- Lineage fields:
--   spawner                   identifier of the entity that triggered spawn, as a string:
--                             - "user"          — UI button / scripts/start_agent
--                             - "agent:<id>"    — peer agent via meiva.agents.spawn(...)
--                             - "<other>"       — claude-code / cli / any external trigger
--                             root also uses "user" — no NULL, simplifies frontend tree construction
--                             For a fork this column records the fork SOURCE (the lineage
--                             parent, "agent:<fork_source_agent_id>") — NOT the executor who
--                             triggered the fork; the executor stays traceable via the fork
--                             event's `source` and the fork prompt inbound's source (user
--                             ruling 2026-08-28, task #1879)
--   born_spawner              birth-time original spawner; immutable audit lineage that
--                             folding must never rewrite. Forks record their source as
--                             "agent:<fork_source_agent_id>"; backfilled legacy rows are
--                             the best-known source from fork provenance, a timely agent
--                             chat, or the current spawner.
--   fork_source_agent_id      source agent of a fork; NULL for non-fork spawns
--   fork_source_checkpoint_id exact checkpoint id of the source agent (filled when forking);
--                             LangGraph's checkpoints are append-only, so a fork must
--                             point at a specific snapshot rather than "latest" — latest drifts under
--                             concurrent writes, and a fork should be reproducible
CREATE TABLE agents_meta (
    id                         BIGINT PRIMARY KEY REFERENCES agents(id),
    spawner                    TEXT NOT NULL DEFAULT 'user',
    born_spawner               TEXT,
    fork_source_agent_id       BIGINT REFERENCES agents(id),
    fork_source_checkpoint_id  TEXT,
    fork_source_kind           TEXT,
    fork_source_harness        TEXT,
    fork_source_machine        TEXT,
    fork_source_locator        TEXT,
    fork_clone_op_id           UUID UNIQUE,
    status                     TEXT NOT NULL CHECK (status IN ('running', 'idling', 'terminated')),
    spawned_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    session_index              BIGINT NOT NULL DEFAULT 0,  -- unified shell+watcher session sequence number, auto-incrementing; meiva.shell.new()/meiva.watcher.launch() atomically take the next via UPDATE ... RETURNING
    machine                    TEXT NOT NULL DEFAULT 'unknown',  -- physical machine identifier, for multi-machine deployment (private network + central Postgres); source = MEIVA_MACHINE_NAME, written on INSERT in the create path (spawn_agent), claim_agent_row only verifies
    harness                    TEXT NOT NULL DEFAULT 'meiva' CHECK (harness IN ('meiva', 'claude_code', 'codex', 'antigravity', 'kimi_code')),  -- the agent-loop runtime this agent runs on: 'meiva' = the built-in loop, the others = an external CLI harness (Claude Code / Codex / Antigravity; 'kimi_code' retained in CHECK for expand-contract phase 1). Written by the birth INSERT, and mutable on restart when idling or terminated. Model and provider are separate concerns and are not derived from it.
    status_changed_at          TIMESTAMPTZ NOT NULL DEFAULT now(),  -- when the row last entered its current status; maintained by the agents_meta_status_changed_at trigger. Lets the restarter reap unclaimed idling rows older than a grace (unlike spawned_at, this resets on resurrect's terminated -> idling)
    last_active_at             TIMESTAMPTZ NOT NULL DEFAULT now(),  -- when the agent last did REAL work: written = now() by the agent process on every completed LLM turn (agent/graph/llm/node.py). Deliberately NOT touched by ops lifecycle churn (rollout quiesce / restarter respawn / self.update / stop-start) — for an idle agent that whole cycle runs without an LLM turn, so this survives it. The heartbeat daemon's idle clock reads THIS (not status_changed_at, which every status flip incl. ops restarts bumps) so an ops event never resets an agent's idle timer. Backfilled from status_changed_at at add time.
    heartbeat_paused_until     TIMESTAMPTZ,              -- pause window for the gateway heartbeat daemon; set to now()+duration by meiva.self.pause_heartbeat(). While in the future, the daemon skips this agent's idle-nudge. NULL = never paused.
    last_heartbeat_at          TIMESTAMPTZ,              -- when the heartbeat daemon last inserted a check-in inbound for this agent. A durable cadence floor: once a heartbeat is consumed without a completed LLM turn, the daemon still waits MEIVA_HEARTBEAT_INTERVAL_SECONDS before inserting another, rather than selecting the same idle row every dispatch step. NULL = never reminded / pre-migration row.
    heartbeat_backoff_level    INTEGER NOT NULL DEFAULT 0 CHECK (heartbeat_backoff_level BETWEEN 0 AND 16),  -- platform-side nudge backoff (B7): consecutive no-op nudges raise the level, stretching the reminder floor to heartbeat_interval * 2^level (cap 24h); reset to 0 on real inbound or an agent pause.
    last_message_text          TEXT,                     -- text of the last AI message produced by this agent; survives compact (which replaces the entire checkpoint). Written by the agent process after each LLM turn; read by get_last_message API. NULL = no AI message yet.
    config_overlay             JSONB,                    -- per-agent config overlay (currently llm_model); authoritative source read at agent boot after spawn/respawn/resurrect. NULL = cluster defaults.
    birth_config               JSONB,                    -- the values the cluster defaults resolved to at THIS agent's birth, for every per-agent field the registry declares lifecycle="frozen" (base/config: the brain + the system-prompt-shaping set). Stamped once at the spawn boundary (base/agents/model/birth_config.py), replayed on every restart/respawn/resurrect/compact, and inherited verbatim by a fork. Deliberately a SEPARATE column from config_overlay so provenance survives: config_overlay = "someone chose this for this agent", birth_config = "nobody chose; this was merely the cluster default that day". Resolution order everywhere is config_overlay > birth_config > current config. NULL = resolve every frozen field live (pre-column rows the backfill skipped). A migration that rewrites a frozen field's stored VALUE must rewrite this column too — it is a second home for values that used to live only in config_overlay (precedent: 20260725T060802_pin-haiku-dated-model-id.sql rewrites config_overlay->>'llm_model'). The skill-name renames are NOT such a case: they canonicalize stored skill names only, since base/packages/skills/names.py folds dash and underscore so an already-stored per-agent value still resolves. See migrations/20260731T071400_agent-birth-config.sql.
    termination_source         TEXT CHECK (termination_source IN ('user', 'exit', 'reaper', 'launch-confirm', 'integrity')),  -- Historical termination provenance retained through the lifecycle contract migration.
    wake_suppressed_until      TIMESTAMPTZ,              -- automatic-wake suppression deadline. Written by the recovery breaker (until-human halt, 'permanent_provider_reject') and by the delivery watchdog's stranded-wake fallback as its per-owner retry cooldown ('stranded_wake'); new peer/user chats remain pending and become eligible again after expiry. Cleared by a successful chat resurrection, a successful claim, or an explicit eligible wake; a 'permanent_provider_reject' window is never replaced by the cooldown. NULL = not suppressed.
    wake_suppress_reason       TEXT,                     -- operator-readable cause paired with wake_suppressed_until: 'permanent_provider_reject' (until-human halt) or 'stranded_wake' (the fallback's retry cooldown). Cleared with the deadline on successful recovery.
    liveness_state             TEXT NOT NULL DEFAULT 'unknown' CHECK (liveness_state IN ('online', 'offline', 'unknown')),  -- gateway-owned derived liveness projection (Task #1174): 'online' = machine reachable; 'offline' = machine unreachable (2 consecutive failed status_probe); 'unknown' = not yet judged (fresh rows / unregistered machine). Written ONLY by the gateway heartbeat daemon's liveness pass — status stays lifecycle intent (R1 invariant #1); the frontend renders offline distinctly. 'terminated' rows are never judged.
    last_probe_at             TIMESTAMPTZ,              -- when the gateway liveness pass last judged this row (Task #1174).
    last_turn_fatal_at        TIMESTAMPTZ,              -- first fatal turn crash since the last completed LLM turn (the corpse marker: NULL = healthy, set = crash-dead). Stamped with COALESCE (never refreshed while dead) by the hosted runner at crash catch time (agent/hosted_ownership.stamp_turn_fatal); cleared by a completed LLM turn (_persist_last_active) and the resurrect transition. The agent_host beat's reaper terminates marked idling rows past CORPSE_REAP_GRACE_S with termination_source='reaper'.
    last_turn_fatal_reason    TEXT,                     -- sanitized, bounded summary of the most recent fatal turn error since the last completed turn, normal self-termination, or resurrect. Written alongside last_turn_fatal_at by stamp_turn_fatal; cleared by persist_last_active, self-terminate, and resurrect. NULL = no active fatal turn error.
    permanent_reject_streak    INTEGER NOT NULL DEFAULT 0 CHECK (permanent_reject_streak >= 0),  -- durable recovery breaker; see base/agents/recovery/breaker.py
    last_permanent_reject_reason TEXT,                   -- class of the latest rejection or harness halt
    harness_auth_retirement    JSONB,                   -- original External process and credential revision pending authenticated recovery
    recovery_halted_at         TIMESTAMPTZ,              -- cutoff for a fresh chat to retry; NULL on legacy halts
    runtime_generation UUID,
    runtime_owner UUID,
    write_lease_id UUID,
    runtime_activation_version INTEGER,
    last_admission_at TIMESTAMPTZ,  -- when the host last admitted a turn; NULL = never admitted (a fresh birth)
    last_launch_attempt_id UUID, -- rotated on explicit retry; fences delayed dispatch results
    last_launch_failure_reason TEXT CHECK (last_launch_failure_reason IN
        ('launch_unreachable', 'launch_rejected', 'launch_unknown')),
    last_launch_failure_at TIMESTAMPTZ,
    harness_exit_code INTEGER,  -- exit status of the external harness CLI child for this agent's most recent session: NULL = still running or never recorded (the built-in meiva loop has no child and records nothing), 0 = the child exited normally, non-zero = it exited abnormally. Written by the host's session retirement after the child was reaped (task #5616)
    harness_exit_at TIMESTAMPTZ,  -- when harness_exit_code was written: the moment the session was retired, after the child was reaped; NULL whenever harness_exit_code is NULL
    harness_configured_at TIMESTAMPTZ,  -- when a harness transition last wrote the runtime configuration
    display_to_user BOOLEAN NOT NULL DEFAULT TRUE,  -- whether the agent appears in the user's visible sidebar roster; independent of lifecycle status
    CONSTRAINT agents_meta_launch_failure_pair_check
        CHECK ((last_launch_failure_reason IS NULL) = (last_launch_failure_at IS NULL)),
    CONSTRAINT agents_meta_fork_source_check CHECK (
        (fork_source_kind IS NULL
         AND (fork_source_agent_id IS NULL) = (fork_source_checkpoint_id IS NULL)
         AND fork_source_harness IS NULL AND fork_source_machine IS NULL
         AND fork_source_locator IS NULL AND fork_clone_op_id IS NULL)
        OR
        (fork_source_kind IS NOT DISTINCT FROM 'native'
         AND fork_source_agent_id IS NOT NULL AND fork_source_checkpoint_id IS NOT NULL
         AND fork_source_harness IS NULL AND fork_source_machine IS NULL
         AND fork_source_locator IS NULL AND fork_clone_op_id IS NULL)
        OR
        (fork_source_kind IS NOT DISTINCT FROM 'external'
         AND fork_source_agent_id IS NOT NULL AND fork_source_checkpoint_id IS NULL
         AND fork_source_harness IS NOT NULL AND fork_source_harness IN ('claude_code', 'codex')
         AND fork_source_machine IS NOT NULL AND fork_source_machine <> ''
         AND fork_source_locator IS NOT NULL AND fork_source_locator <> ''
         AND fork_clone_op_id IS NOT NULL)
    )
) WITH (
    fillfactor = 85,
    autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_cost_limit = 1000,
    autovacuum_vacuum_cost_delay = 2
);

CREATE FUNCTION clear_invalid_runtime_write_lease() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.write_lease_id := NULL;
    RETURN NEW;
END;
$$;

CREATE TRIGGER agents_meta_clear_invalid_runtime_write_lease
BEFORE UPDATE OF status, machine, runtime_owner, runtime_generation, harness ON agents_meta
FOR EACH ROW
WHEN (
    OLD.write_lease_id IS NOT NULL AND (
        NEW.status = 'terminated' OR NEW.machine IS DISTINCT FROM OLD.machine
        OR NEW.runtime_owner IS DISTINCT FROM OLD.runtime_owner
        OR NEW.runtime_generation IS DISTINCT FROM OLD.runtime_generation
        OR NEW.harness IS DISTINCT FROM OLD.harness
    )
)
EXECUTE FUNCTION clear_invalid_runtime_write_lease();

-- Live roster scans exclude the retained terminated-agent history.
CREATE INDEX agents_meta_live_roster_idx ON agents_meta (id) WHERE status <> 'terminated';

COMMENT ON COLUMN agents_meta.born_spawner IS
    'Birth-time original spawner. Immutable and never rewritten by folding; '
    'forks use agent:<fork_source>, plain spawns use the birth trigger, and '
    'backfilled rows are best-known.';

COMMENT ON COLUMN agents_meta.harness_exit_code IS
    'Exit status of the external harness CLI child for this agent''s most recent '
    'session: NULL = still running or never recorded (the built-in meiva loop has '
    'no child and records nothing), 0 = the child exited normally, non-zero = it '
    'exited abnormally.';

COMMENT ON COLUMN agents_meta.harness_exit_at IS
    'When harness_exit_code was written: the moment the session was retired, after '
    'the child was reaped. NULL whenever harness_exit_code is NULL.';

COMMENT ON COLUMN agents_meta.harness IS
    'The agent loop runtime this agent currently runs on (meiva / claude_code / codex / antigravity / kimi_code). Set at birth (a fork inherits its source''s value) and changed only by a harness switch, which opens a new row in agent_harness_epochs in the same transaction.';

CREATE TABLE IF NOT EXISTS agent_harness_epochs (
    agent_id     BIGINT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL CHECK (seq >= 0),
    harness      TEXT NOT NULL CHECK (harness IN ('meiva', 'claude_code', 'codex', 'antigravity', 'kimi_code')),
    model        TEXT,
    session_id   TEXT,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    ended_at     TIMESTAMPTZ,
    source_start BIGINT CHECK (source_start >= 0),
    source_end   BIGINT CHECK (source_end >= 0),
    switched_by  TEXT NOT NULL CHECK (switched_by IN ('birth', 'user', 'self', 'operator', 'backfill')),
    reason       TEXT,
    PRIMARY KEY (agent_id, seq),
    CHECK (ended_at IS NULL OR ended_at >= started_at),
    CHECK (source_end IS NULL OR source_start IS NULL OR source_end >= source_start)
);

CREATE UNIQUE INDEX IF NOT EXISTS agent_harness_epochs_current_idx
    ON agent_harness_epochs (agent_id) WHERE ended_at IS NULL;

COMMENT ON TABLE agent_harness_epochs IS
    'Which harness an agent ran on, and when: one row per stretch of time on one harness, numbered from 0 per agent. Facts only, never conversation content; a timeline reader joins these rows to the record each harness keeps. The newest row (ended_at IS NULL) is the current one. A harness switch closes it and opens the next in the same transaction as the agents_meta.harness update; a restart that keeps the harness opens nothing.';

COMMENT ON COLUMN agent_harness_epochs.seq IS
    '0-based, per agent, monotonic: the order the stretches happened in.';

COMMENT ON COLUMN agent_harness_epochs.harness IS
    'The harness this stretch ran on; the same value set as agents_meta.harness.';

COMMENT ON COLUMN agent_harness_epochs.model IS
    'The model the agent was configured with when the stretch began; NULL when unknown (backfilled rows).';

COMMENT ON COLUMN agent_harness_epochs.session_id IS
    'The external CLI session the stretch ran in, once known; NULL for the built-in meiva harness and for rows written before the session was bound.';

COMMENT ON COLUMN agent_harness_epochs.started_at IS
    'When the stretch began: the birth, or the switch that opened it.';

COMMENT ON COLUMN agent_harness_epochs.ended_at IS
    'When the stretch ended; NULL for the current stretch.';

COMMENT ON COLUMN agent_harness_epochs.source_start IS
    'External harnesses only: the byte offset in the CLI record file where this stretch''s rows begin. The same file can serve two stretches of one harness (A, then B, then A again), so the offsets tell their rows apart. NULL when unknown; readers then fall back to started_at and ended_at.';

COMMENT ON COLUMN agent_harness_epochs.source_end IS
    'External harnesses only: the byte offset where this stretch''s rows end; NULL while the stretch is current, or when unknown.';

COMMENT ON COLUMN agent_harness_epochs.switched_by IS
    'What opened the stretch: birth, user (an operator request from a person), self (the agent restarted itself), operator (any other caller), or backfill (reconstructed from earlier notes by a migration, best effort).';

COMMENT ON COLUMN agent_harness_epochs.reason IS
    'The restart message that asked for the switch, truncated for display; NULL when none was given.';

-- Runtime record bindings and their independently sealed source watermarks
CREATE TABLE runtime_external_preparation (
    agent_id BIGINT NOT NULL REFERENCES public.agents_meta (id) ON DELETE CASCADE,
    epoch INTEGER NOT NULL CHECK (epoch >= 0),
    record_key TEXT NOT NULL,
    document JSONB NOT NULL CHECK (jsonb_typeof(document) = 'object'),
    PRIMARY KEY (agent_id, epoch, record_key)
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, UPDATE ON public.runtime_external_preparation TO meiva_runner;
    END IF;
END $$;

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

CREATE TABLE runtime_record_usage_pending (
    binding_id UUID NOT NULL REFERENCES public.runtime_record_bindings(binding_id) ON DELETE CASCADE,
    seal_id UUID NOT NULL,
    cut_position BIGINT NOT NULL CHECK (cut_position >= 0),
    fact_keys TEXT[] NOT NULL,
    fact_offsets BIGINT[] NOT NULL,
    fact_digests TEXT[] NOT NULL,
    PRIMARY KEY (binding_id, seal_id),
    CHECK (cardinality(fact_keys) = cardinality(fact_offsets)
           AND cardinality(fact_keys) = cardinality(fact_digests))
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
        GRANT SELECT, INSERT, DELETE ON public.runtime_record_usage_pending TO meiva_runner;
        GRANT SELECT, INSERT, UPDATE ON public.runtime_record_refresh_intents TO meiva_runner;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_gateway') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON
            public.runtime_record_bindings, public.runtime_source_watermarks,
            public.runtime_source_seals, public.runtime_source_facts,
            public.runtime_record_refresh_intents TO meiva_gateway;
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.runtime_record_usage_pending TO meiva_gateway;
    END IF;
END $$;

COMMENT ON COLUMN agents_meta.last_turn_fatal_reason IS
    'Sanitized, bounded summary of the most recent fatal turn error since the last '
    'completed turn, normal self-termination, or resurrect. Written alongside '
    'last_turn_fatal_at by stamp_turn_fatal; cleared on turn completion, self-terminate, '
    'and resurrect. NULL = no active fatal turn error.';

COMMENT ON COLUMN agents_meta.last_permanent_reject_reason IS
    'The reason class of the current consecutive permanent-reject streak '
    '(the _circuit_reason value of the latest permanent provider rejection: '
    '''billing'' for HTTP 402). Written with the streak increment and cleared '
    'with it by the completed-turn UPDATE. The billing batch-recovery entry '
    'reads ''billing'' here (task #3919). NULL = no permanent rejection on '
    'the current streak; never backfilled by guess.';

-- ─────────────── heartbeat_pause_log ───────────────
-- Append-only heartbeat-pause trail: one row per meiva.self.pause_heartbeat
-- call. The latest row supplies Inspector pause duration and the table retains
-- agent-side history independently of telemetry.
CREATE TABLE heartbeat_pause_log (
    id          BIGSERIAL PRIMARY KEY,
    agent_id    BIGINT NOT NULL REFERENCES agents(id),
    duration_s  DOUBLE PRECISION NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMENT ON TABLE heartbeat_pause_log IS
    'Append-only heartbeat-pause trail: one row per meiva.self.pause_heartbeat call. The latest row supplies Inspector pause duration without telemetry reads.';

-- Latest-first ordering supports pause-trail inspection.
CREATE INDEX heartbeat_pause_log_agent_created_idx
    ON heartbeat_pause_log (agent_id, created_at DESC, id DESC);

-- meiva_runner surface for the pause trail (task #1932): the runner process
-- (meiva.self.pause_heartbeat) INSERTs the new
-- row; the BIGSERIAL id draws from the owning sequence. UPDATE/DELETE stay
-- out — the trail is append-only and no runner path rewrites rows.
-- Gated on the role's existence: fresh bootstrap applies this baseline before
-- install birth creates meiva_runner, and base/cluster/authority/groups.py's
-- ensure_groups grants the audited surface at birth.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT ON heartbeat_pause_log TO meiva_runner;
        GRANT USAGE, SELECT ON SEQUENCE heartbeat_pause_log_id_seq TO meiva_runner;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.agent_runtime_streams (
    agent_id BIGINT PRIMARY KEY REFERENCES public.agents(id) ON DELETE CASCADE,
    last_seq BIGINT NOT NULL DEFAULT 0,
    retention_floor BIGINT NOT NULL DEFAULT 0,
    active BOOLEAN NOT NULL DEFAULT false,
    epoch INTEGER NOT NULL,
    context_id UUID NOT NULL,
    native_history_checkpoint_id TEXT,
    CHECK (retention_floor >= 0 AND last_seq >= retention_floor),
    FOREIGN KEY (agent_id, epoch) REFERENCES public.agent_harness_epochs(agent_id, seq)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS public.agent_runtime_events (
    agent_id BIGINT NOT NULL REFERENCES public.agent_runtime_streams(agent_id) ON DELETE CASCADE,
    seq BIGINT NOT NULL CHECK (seq > 0),
    epoch INTEGER NOT NULL,
    context_id UUID NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN (
        'input', 'prompt', 'standing_note', 'system_return', 'reply', 'reasoning',
        'tool_call', 'tool_result', 'attachment', 'timing_amendment', 'compact', 'harness_switch',
        'input_ack', 'turn_opened', 'turn_ended', 'context_membership',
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
    started_at TIMESTAMPTZ,
    ended_at TIMESTAMPTZ,
    turn_anchor JSONB,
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
    CONSTRAINT agent_runtime_events_turn_anchor_check CHECK (
        turn_anchor IS NULL OR (kind = 'turn_opened' AND jsonb_typeof(turn_anchor) = 'object')
    ),
    CHECK (
        CASE kind
            WHEN 'history_gap' THEN fact_code IS NOT NULL AND fact_code BETWEEN 0 AND 2
            WHEN 'fault' THEN fact_code IS NOT NULL AND fact_code BETWEEN 0 AND 5
            ELSE fact_code IS NULL
        END
    ),
    CHECK (kind NOT IN ('input_ack', 'timing_amendment', 'history_gap',
                       'fault', 'context_membership') OR (binding_id IS NULL AND checkpoint_id IS NULL))
);
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_constraint
                   WHERE conrelid = 'public.agent_runtime_events'::regclass
                     AND conname = 'agent_runtime_events_time_order_check') THEN
        ALTER TABLE public.agent_runtime_events
            ADD CONSTRAINT agent_runtime_events_time_order_check
            CHECK (
                (started_at IS NULL AND ended_at IS NULL)
                OR (started_at IS NOT NULL AND ended_at IS NOT NULL AND ended_at >= started_at)
            );
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS agent_runtime_events_context ON public.agent_runtime_events (agent_id, context_id, seq);
CREATE INDEX IF NOT EXISTS agent_runtime_events_turn ON public.agent_runtime_events (agent_id, turn_id, seq)
    WHERE block_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS public.agent_runtime_legacy_aliases (
    agent_id BIGINT NOT NULL,
    namespace SMALLINT NOT NULL CHECK (namespace >= 0),
    alias_digest BYTEA NOT NULL CHECK (octet_length(alias_digest) = 32),
    seq BIGINT NOT NULL,
    quote_eligible BOOLEAN NOT NULL,
    PRIMARY KEY (agent_id, namespace, alias_digest),
    FOREIGN KEY (agent_id, seq) REFERENCES public.agent_runtime_events(agent_id, seq) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS public.agent_runtime_import_proofs (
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

CREATE TABLE IF NOT EXISTS public.agent_runtime_effect_cursors (
    agent_id BIGINT NOT NULL REFERENCES public.agent_runtime_streams(agent_id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('usage', 'publication')),
    last_no BIGINT NOT NULL DEFAULT 0,
    contiguous_acked BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (agent_id, kind),
    CHECK (contiguous_acked >= 0 AND last_no >= contiguous_acked)
);

CREATE TABLE IF NOT EXISTS public.agent_runtime_effects (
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
CREATE INDEX IF NOT EXISTS agent_runtime_effects_pending ON public.agent_runtime_effects (agent_id, kind, effect_no)
    WHERE state <> 'acked';

CREATE TABLE IF NOT EXISTS public.agent_runtime_usage_receipts (
    receipt_id UUID PRIMARY KEY,
    agent_id BIGINT NOT NULL REFERENCES public.agent_runtime_streams(agent_id) ON DELETE CASCADE,
    epoch INTEGER NOT NULL CHECK (epoch >= 0),
    harness TEXT NOT NULL CHECK (harness IN ('meiva', 'codex', 'claude_code', 'antigravity')),
    session_id TEXT NOT NULL CHECK (length(session_id) BETWEEN 1 AND 512),
    generation TEXT NOT NULL CHECK (length(generation) BETWEEN 1 AND 64),
    turn_id TEXT NOT NULL CHECK (length(turn_id) BETWEEN 1 AND 512),
    business_key VARCHAR(512) NOT NULL CHECK (length(business_key) > 0),
    model TEXT NOT NULL CHECK (length(model) BETWEEN 1 AND 512),
    status TEXT NOT NULL CHECK (status IN ('complete', 'partial', 'faulted', 'interrupted', 'pending', 'missing')),
    payload BYTEA CHECK (octet_length(payload) BETWEEN 1 AND 8192),
    native_checkpoint_id VARCHAR(128),
    record_key TEXT CHECK (length(record_key) BETWEEN 1 AND 1024),
    pricing TEXT,
    record_start BIGINT CHECK (record_start >= 0),
    binding_id UUID,
    seal_id UUID,
    UNIQUE (agent_id, business_key),
    CHECK ((payload IS NULL) = (status IN ('pending', 'missing'))),
    CHECK ((binding_id IS NULL) = (seal_id IS NULL)),
    CHECK ((binding_id IS NULL) = (record_start IS NULL)),
    CHECK (
        (harness = 'meiva' AND native_checkpoint_id IS NOT NULL AND seal_id IS NULL)
        OR (harness <> 'meiva' AND native_checkpoint_id IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS agent_runtime_usage_unsealed
    ON public.agent_runtime_usage_receipts (agent_id, epoch, harness, session_id, generation, business_key)
    WHERE harness <> 'meiva' AND seal_id IS NULL;

CREATE FUNCTION public.guard_runtime_usage_receipt() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    IF (OLD.status, OLD.payload) IS DISTINCT FROM (NEW.status, NEW.payload)
       AND OLD.status <> 'pending' THEN
        RAISE EXCEPTION 'runtime usage evidence can be resolved once for its original call';
    END IF;
    IF OLD.seal_id IS NOT NULL
       AND (OLD.binding_id, OLD.seal_id, OLD.record_start)
           IS DISTINCT FROM (NEW.binding_id, NEW.seal_id, NEW.record_start) THEN
        RAISE EXCEPTION 'runtime usage evidence already belongs to a seal';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER runtime_usage_receipt_guard
    BEFORE UPDATE ON public.agent_runtime_usage_receipts
    FOR EACH ROW EXECUTE FUNCTION public.guard_runtime_usage_receipt();

REVOKE ALL ON public.agent_runtime_usage_receipts FROM PUBLIC;
DO $$
BEGIN
    IF to_regrole('meiva_gateway') IS NOT NULL THEN
        REVOKE ALL ON public.agent_runtime_usage_receipts FROM meiva_gateway;
    END IF;
    IF to_regrole('meiva_runner') IS NOT NULL THEN
        GRANT SELECT, INSERT ON public.agent_runtime_usage_receipts TO meiva_runner;
        GRANT UPDATE (binding_id, seal_id, record_start, status, payload) ON public.agent_runtime_usage_receipts TO meiva_runner;
    END IF;
END;
$$;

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
        REVOKE UPDATE, DELETE ON public.agent_runtime_streams FROM meiva_gateway;
        REVOKE INSERT, UPDATE, DELETE ON public.agent_runtime_events FROM meiva_gateway;
        REVOKE ALL ON public.agent_runtime_import_proofs, public.agent_runtime_legacy_aliases,
            public.agent_runtime_effect_cursors, public.agent_runtime_effects FROM meiva_gateway;
        GRANT SELECT, INSERT ON public.agent_runtime_streams TO meiva_gateway;
        GRANT SELECT ON public.agent_runtime_events, public.agent_runtime_effects TO meiva_gateway;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        REVOKE ALL ON public.agent_runtime_import_proofs, public.agent_runtime_legacy_aliases FROM meiva_runner;
        GRANT SELECT ON public.agent_runtime_streams TO meiva_runner;
        GRANT INSERT (agent_id, epoch, context_id, active, native_history_checkpoint_id)
            ON public.agent_runtime_streams TO meiva_runner;
        GRANT UPDATE (last_seq, epoch, context_id, active, native_history_checkpoint_id)
            ON public.agent_runtime_streams TO meiva_runner;
        GRANT SELECT, INSERT ON public.agent_runtime_events, public.agent_runtime_effect_cursors,
            public.agent_runtime_effects TO meiva_runner;
        GRANT UPDATE (last_no, contiguous_acked) ON public.agent_runtime_effect_cursors TO meiva_runner;
        GRANT UPDATE (state) ON public.agent_runtime_effects TO meiva_runner;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'meiva_timeline_staging') THEN
        GRANT USAGE ON SCHEMA public TO meiva_timeline_staging;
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

-- ─────────────── agent_publications ───────────────
CREATE TABLE IF NOT EXISTS agent_publications (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    source_key TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('naive', 'prefix', 'sdk')),
    content TEXT,
    suggestions JSONB NOT NULL CHECK (jsonb_typeof(suggestions) = 'array'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (agent_id, source_key),
    CHECK (content IS NULL OR length(btrim(content)) > 0),
    CHECK (content IS NOT NULL OR suggestions = '[]'::jsonb)
);
CREATE INDEX IF NOT EXISTS agent_publications_by_agent ON agent_publications (agent_id, id)
    WHERE content IS NOT NULL;
ALTER TABLE public.agent_publications ADD COLUMN IF NOT EXISTS runtime_source_key BYTEA;
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_constraint
                   WHERE conrelid = 'public.agent_publications'::regclass
                     AND conname = 'agent_publications_runtime_source_check') THEN
        ALTER TABLE public.agent_publications ADD CONSTRAINT agent_publications_runtime_source_check CHECK (
            runtime_source_key IS NULL OR (
                octet_length(runtime_source_key) = 32 AND content IS NULL AND mode IN ('naive', 'prefix')
            )
        ) NOT VALID;
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS agent_publications_visible_by_agent ON public.agent_publications
    (agent_id, id) WHERE content IS NOT NULL OR runtime_source_key IS NOT NULL;
-- Unread is the seen cursor below; deliveries carry no per-record read state.
CREATE TABLE IF NOT EXISTS agent_publication_seen (
    agent_id BIGINT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    seen_id BIGINT NOT NULL CHECK (seen_id >= 0)
);
COMMENT ON TABLE agent_publication_seen IS 'The user has seen publications (agent_publications.id) up to seen_id; no row means none.';

-- ─────────────── agent_questions ───────────────
-- The agent->user question queue: meiva.ui.ask() INSERTs one row per question and an agent may
-- hold several open questions at once. title = one-line headline; content = optional detail
-- body; question = the structured question payload. An unresolved row is an open question.
-- resolved_at + resolution + reply (+ answer) is the single close triple:
--   answered  -- the user answered (reply = the answer)
--   dismissed -- the user waved the question away without answering
--   withdrawn -- the agent closed its own question (meiva.ui.close_question)
-- reply caches the user's free-text reply for history/display; the live delivery to the agent
-- rides the chat-inbound path, not this column.
CREATE TABLE agent_questions (
    id              BIGSERIAL PRIMARY KEY,
    agent_id        BIGINT NOT NULL REFERENCES agents(id),
    title           TEXT NOT NULL,
    content         TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at     TIMESTAMPTZ,
    resolution      TEXT,
    reply           TEXT,
    question        JSONB NOT NULL,
    answer          JSONB,
    -- The credential fact the server verified for the request that wrote this
    -- row (see the 2026-11-02 migration of the same name): never a caller's
    -- claim, and `internal` for the in-process writers that present none.
    -- NULL = written before the column existed.
    source_verified_by TEXT,
    CONSTRAINT agent_questions_resolution_legal
        CHECK (resolution IN ('answered', 'dismissed', 'withdrawn')),
    CONSTRAINT agent_questions_question_is_object
        CHECK (jsonb_typeof(question) = 'object'),
    CONSTRAINT agent_questions_answer_is_answered
        CHECK (answer IS NULL OR (jsonb_typeof(answer) = 'object'
                                  AND resolution IS NOT DISTINCT FROM 'answered')),
    CONSTRAINT agent_questions_resolution_pair
        CHECK ((resolved_at IS NULL) = (resolution IS NULL)),
    CONSTRAINT agent_questions_answered_has_reply
        CHECK (resolution IS DISTINCT FROM 'answered' OR reply IS NOT NULL)
);

-- Open questions: serves the snapshot's questions_awaiting_response inline array and the
-- open-question feed. Every unresolved row is an open question.
CREATE INDEX agent_questions_open_idx
    ON agent_questions (agent_id, created_at)
    WHERE resolved_at IS NULL;

-- ─────────────── inbound_messages ───────────────
-- The agent's unified gateway — any "trigger" entering an agent goes through this table.
-- See decisions/2026-05-02-self-cycling-langgraph.md.
--
-- code_output does **not** enter this table — subprocess output is directly appended by the
-- graph's exec node as HumanMessage into state.messages, persisted by the LangGraph checkpointer.
CREATE TABLE inbound_messages (
    id         BIGSERIAL PRIMARY KEY,
    agent_id   BIGINT NOT NULL REFERENCES agents(id),
    content    TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'chat'
               CONSTRAINT inbound_messages_kind_check CHECK (kind IN (
                   'chat',              -- conversation message from user / peer agent
                   'system_note',       -- framework system notification; claim renders as a system note
                   'compact_summary',   -- written by agent meiva.compact(summary); on claim, directly replaces messages
                   'compact_request',   -- triggered by UI "/compact" / admin; on claim, runs the backend LLM to generate a summary, then replaces
                   'interrupt',         -- an external harness's interrupt request (the history note and the message are their own rows); claim halts to idle (agent stays alive, resumable)
                   'terminate',         -- meiva.terminate() / admin terminate; claim appends lifecycle marker + goto END
                   'restart',           -- meiva.restart() / admin restart; applied as a hosted lifecycle command (no message appended)
                   'resurrect',         -- INSERTed by resurrect_agent; after the new process is up, claim appends lifecycle marker
                   'fork',              -- INSERTed by spawn_agent on a fork; the new process's first claim appends an identity marker (you are now agent N, forked from agent:M)
                   'heartbeat'          -- INSERTed by heartbeat daemon; idle-agent nudge delivered as a system note
               )),
    -- 'web' / 'terminal' / 'telegram' / 'wechat' / 'eval' / 'cli' / 'system' / 'kernel'
    -- / 'unknown'. 'system' / 'kernel' means the kernel injected it itself, no envelope wrap.
    source     TEXT NOT NULL DEFAULT 'system',
    -- claim Node: UPDATE pending → claimed when grabbing a batch. After the
    -- agent process commits the corresponding HumanMessage into LangGraph
    -- state.messages, startup reconciliation flips claimed → done; if the
    -- inbound id is missing from state.messages on the next startup (commit
    -- was lost — agent 57 class of incident), reconciliation flips
    -- claimed → pending so the same inbound is re-claimed and re-delivered.
    status     TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'claimed', 'done')),
    -- Optional JSONB. restart kind carries {"config_overlay": {...}}. Other kinds leave NULL.
    -- See future/plugin-system-redesign.md PR-E section.
    payload    JSONB,
    -- Server-owned ingress facts. Gateway writers fill these from the
    -- authenticated request/transport boundary; agent-side and legacy writers
    -- leave them NULL. The assertion comparison is informational and never
    -- rejects delivery.
    source_verified_by VARCHAR(120),
    source_transport VARCHAR(80),
    content_hash VARCHAR(64),
    source_assertion_match BOOLEAN,
    -- Caller-generated identity for one logical chat delivery. NULL keeps
    -- internal / legacy writers unchanged; non-NULL keys are cluster-wide
    -- unique so a timeout retry can reconcile at the same transaction that
    -- owns the inbound INSERT (not in a later response cache).
    client_message_id TEXT
               CONSTRAINT inbound_messages_client_message_id_check CHECK (
                   client_message_id IS NULL
                   OR char_length(client_message_id) BETWEEN 1 AND 128
               ),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- When the claim node grabbed this row (pending -> claimed for chat,
    -- pending -> done for lifecycle kinds); NULL = never claimed. Lets the
    -- gateway compute creation -> pickup latency (claimed_at - created_at),
    -- e.g. for the delivery watchdog / degraded-wake alerts.
    claimed_at TIMESTAMPTZ,
    -- Stamped atomically when a recovery halt records pre-halt pending/claimed rows
    -- so post-halt commits (even from earlier-started transactions) remain eligible.
    recovery_held_at TIMESTAMPTZ,
    trace_context JSONB,
    CONSTRAINT inbound_agent_command_unique UNIQUE(agent_id,id)
) WITH (
    fillfactor = 85,
    autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_cost_limit = 1000,
    autovacuum_vacuum_cost_delay = 2
);

-- Every new system_note inbound must carry a non-blank string note_tag so claim
-- dispatch never crashes on a poison-pill row; NOT VALID preserves legacy done rows.
ALTER TABLE inbound_messages
    ADD CONSTRAINT inbound_messages_system_note_tag_check
    CHECK (
        kind <> 'system_note'
        OR (
            payload IS NOT NULL
            AND jsonb_typeof(payload) = 'object'
            AND (payload -> 'note_tag') IS NOT NULL
            AND jsonb_typeof(payload -> 'note_tag') = 'string'
            AND btrim(payload ->> 'note_tag') <> ''
        )
    ) NOT VALID;

COMMENT ON COLUMN inbound_messages.claimed_at IS
    'When the claim node grabbed this row (pending -> claimed for chat on the built-in harness, pending -> done for lifecycle kinds), or when an external harness was handed it (pending -> claimed for chat, system_note and heartbeat; it leaves claimed only when the harness reports it in context, or back to pending with this column NULL when it refused or lost it). NULL = never claimed. Pickup latency = claimed_at - created_at.';

COMMENT ON COLUMN inbound_messages.client_message_id IS
    'Caller-generated id for one logical chat delivery. Non-NULL values are cluster-wide unique; same-id retries must match the original agent, content, source, kind, and payload.';

CREATE TABLE maintenance_state (
    kind        TEXT PRIMARY KEY,
    last_run_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

COMMENT ON TABLE maintenance_state IS
    'ttl-reaper cadence clocks, one row per slow maintenance phase (kind): last_run_at is when the phase was last claimed. Survives service restarts.';

-- Full (non-partial) (agent_id, created_at DESC): select_all's LATERAL
-- MAX(created_at) per agent is an index-only scan on it (the partial
-- active index below cannot serve MAX over all kinds; audit P1-1).
CREATE INDEX inbound_messages_agent_id_created_at_idx
    ON inbound_messages (agent_id, created_at DESC);

-- Cover active (pending + claimed) per-agent inbox scans (`claim_inbound_batch`,
-- `wait_for_inbound`, `_claim_lifecycle_command`, `peek_head_batch`,
-- `claimed_deliverable`, `reserve_head_batch`) so `status = 'pending'`,
-- `status = 'claimed'`, and `status IN ('pending', 'claimed')` never heap-scan
-- historical `done` rows. Replaces the subsumed `idx_inbound_per_agent_pending`.
CREATE INDEX idx_inbound_per_agent_active ON inbound_messages (agent_id, created_at, id)
    WHERE status IN ('pending', 'claimed');

-- Cover Timeline V2 external-harness chats that have been accepted by the
-- provider (`status = 'done'`) and await `RecordTimeline` sealing into
-- `agent_runtime_events`, so `list_pending_inbounds` never scans historical
-- `done` rows.
CREATE INDEX idx_inbound_per_agent_timeline_pending ON inbound_messages (agent_id, created_at, id)
    WHERE status = 'done' AND (payload ? 'external_timeline_pending');

-- Watchdog scan: order pending inbounds across all agents by created_at.
CREATE INDEX idx_inbound_pending_created_at ON inbound_messages (created_at)
    WHERE status = 'pending';

CREATE UNIQUE INDEX idx_inbound_messages_client_message_id
    ON inbound_messages (client_message_id)
    WHERE client_message_id IS NOT NULL;

-- ─────────────── completion_notice_events ───────────────
-- Restart-safe hourly completion-notice buffer. Its rows are also the
-- authoritative platform-side source for canary count-conservation checks.
CREATE TABLE completion_notice_events (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    digest_inbound_id BIGINT REFERENCES inbound_messages(id)
);

CREATE UNIQUE INDEX completion_notice_events_agent_source_unique
    ON completion_notice_events (agent_id, source);

CREATE INDEX completion_notice_events_pending_idx
    ON completion_notice_events (agent_id, created_at, id)
    WHERE digest_inbound_id IS NULL;

CREATE INDEX completion_notice_events_delivered_idx
    ON completion_notice_events (created_at)
    WHERE digest_inbound_id IS NOT NULL;

COMMENT ON TABLE completion_notice_events IS
    'Restart-safe hourly completion-notice buffer and canary conservation source. One row records each platform completion event admitted under an agent hourly policy.';

COMMENT ON COLUMN inbound_messages.source_verified_by IS
    'Server-owned credential identity that admitted the gateway inbound; NULL is unauthenticated or legacy.';

COMMENT ON COLUMN inbound_messages.source_transport IS
    'Server-owned ingress transport for a gateway inbound; NULL is legacy.';

COMMENT ON COLUMN inbound_messages.content_hash IS
    'Lowercase SHA-256 of inbound content at gateway persistence time; NULL is legacy.';

COMMENT ON COLUMN inbound_messages.source_assertion_match IS
    'Whether an agent:N source assertion matches a verified agent_token:M credential; NULL when either side is unknown. Informational only.';

-- Actual metadata transitions define nonterminated time from this epoch onward.
-- No reconstruction from lossy lifecycle telemetry, nor invented pre-cutover time.
CREATE TABLE agent_lifecycle_intervals (
    agent_id BIGINT NOT NULL REFERENCES agents(id),
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    PRIMARY KEY (agent_id, started_at),
    CHECK (ended_at IS NULL OR ended_at >= started_at)
);
CREATE UNIQUE INDEX agent_lifecycle_intervals_open_idx
    ON agent_lifecycle_intervals (agent_id) WHERE ended_at IS NULL;

CREATE FUNCTION record_agent_lifecycle_interval() RETURNS TRIGGER
LANGUAGE plpgsql AS $$
DECLARE transitioned_at TIMESTAMPTZ := clock_timestamp();
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'terminated' THEN
            INSERT INTO agent_lifecycle_intervals (agent_id, started_at)
            VALUES (NEW.id, transitioned_at);
        END IF;
    ELSIF OLD.status = 'terminated' AND NEW.status <> 'terminated' THEN
        INSERT INTO agent_lifecycle_intervals (agent_id, started_at)
        VALUES (NEW.id, transitioned_at);
    ELSIF OLD.status <> 'terminated' AND NEW.status = 'terminated' THEN
        UPDATE agent_lifecycle_intervals SET ended_at = transitioned_at
        WHERE agent_id = NEW.id AND ended_at IS NULL;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER agents_meta_lifecycle_interval
    AFTER INSERT OR UPDATE OF status ON agents_meta
    FOR EACH ROW EXECUTE FUNCTION record_agent_lifecycle_interval();

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, UPDATE ON agent_lifecycle_intervals TO meiva_runner;
    END IF;
END $$;

ALTER TABLE agents_meta ADD COLUMN creation_key TEXT;
ALTER TABLE agents_meta ADD COLUMN creation_request_hash TEXT;
ALTER TABLE agents_meta ADD CONSTRAINT agents_meta_creation_identity_check CHECK (
    (creation_key IS NULL AND creation_request_hash IS NULL) OR
    (creation_key IS NOT NULL AND char_length(creation_key) BETWEEN 1 AND 128
     AND creation_request_hash IS NOT NULL AND creation_request_hash ~ '^[0-9a-f]{64}$')
);
CREATE UNIQUE INDEX agents_meta_creation_key ON agents_meta (creation_key)
    WHERE creation_key IS NOT NULL;
COMMENT ON COLUMN agents_meta.creation_key IS
    'Immutable creation intent; retained with agent identity so lost-response retries cannot create another agent.';

-- ─────────────── api_idempotency ───────────────
-- Generic AtLeastOnceWithKey dedup (R3 doorplate ①): routes whose contract
-- declares Idempotency.AT_LEAST_ONCE_WITH_KEY (POST /api/agents/{id}/messages)
-- dedup by the Idempotency-Key header — the first request with a key
-- executes and its response is stored here; same-key retries (an SDK
-- retrying one logical request) replay it instead of re-executing.
-- The cluster_rpc mechanism generalized into one shared table (migration
-- 20260808T200000_unify-ops-idempotency merged the former
-- cluster_ops_idempotency in): the /ops dispatch channel (agent_ops daemon)
-- stores method='ops' rows with their outcome in `op_status`, the HTTP
-- middleware stores HTTP-code rows in `status`.
-- key = caller-generated per logical request; status/completed_at are NULL
-- while the owning request executes. HTTP cache rows live 7 days. Ops rows
-- retain immutable request hashes and are not expired into fresh executions;
-- domain recovery must establish safe retirement before pruning them.
CREATE TABLE api_idempotency (
    key TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    status INTEGER,
    op_status TEXT,
    request_hash TEXT,
    response_body JSONB,
    response_headers JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ
);

COMMENT ON TABLE api_idempotency IS
    'AtLeastOnceWithKey dedup for routes declaring Idempotency.AT_LEAST_ONCE_WITH_KEY (R3 doorplate 1): the first request with an Idempotency-Key header stores its response; same-key retries replay it instead of re-executing.';
COMMENT ON COLUMN api_idempotency.status IS
    'HTTP status of the stored response; NULL while the owning request is still executing.';
COMMENT ON COLUMN api_idempotency.request_hash IS
    'SHA-256 of the immutable ops kind/payload; NULL on legacy/HTTP records. Unknown identity fails closed on ops replay.';
COMMENT ON COLUMN api_idempotency.op_status IS
    'Ops-channel outcome status (''completed''/''failed''); NULL for HTTP middleware rows. The HTTP channel stores its HTTP code in `status` instead.';

CREATE TABLE agent_shell_ttls (
    agent_id        BIGINT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    session_id      BIGINT NOT NULL,
    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    renewals        INTEGER NOT NULL DEFAULT 0,
    last_renewed_at TIMESTAMPTZ,
    PRIMARY KEY (agent_id, session_id)
);

CREATE INDEX agent_shell_ttls_expiry_idx ON agent_shell_ttls (expires_at);

COMMENT ON TABLE agent_shell_ttls IS 'Persistent shell sessions whose agent declared a TTL at creation (meiva.shell.sessions.new/run_background ttl=). Reaped by the gateway TTL reaper; rows are removed when reaped or when the session dies (the reaper self-cleans).';

CREATE TABLE agent_shell_ttl_renewals (
    id                    BIGSERIAL PRIMARY KEY,
    agent_id              BIGINT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    session_id            BIGINT NOT NULL,
    requested_ttl_seconds DOUBLE PRECISION NOT NULL,
    prev_expires_at       TIMESTAMPTZ NOT NULL,
    new_expires_at        TIMESTAMPTZ NOT NULL,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX agent_shell_ttl_renewals_agent_session_idx
    ON agent_shell_ttl_renewals (agent_id, session_id, created_at, id);

COMMENT ON TABLE agent_shell_ttl_renewals IS
    'Append-only shell-TTL renewal trail: one row per meiva.shell.sessions.renew call, in the same transaction as the deadline UPDATE. prev/new_expires_at carry the before/after deadlines. No FK to agent_shell_ttls — the reaper deletes that row on reclamation while the audit history must survive.';

-- Stamp status_changed_at on every real status transition. BEFORE UPDATE so the
-- value lands in the same row write; the WHEN guard keeps pid/index-only updates
-- and no-op status rewrites from bumping the clock.
CREATE OR REPLACE FUNCTION set_agents_meta_status_changed_at() RETURNS TRIGGER AS $$
BEGIN
    NEW.status_changed_at := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER agents_meta_status_changed_at
    BEFORE UPDATE OF status ON agents_meta
    FOR EACH ROW
    WHEN (OLD.status IS DISTINCT FROM NEW.status)
    EXECUTE FUNCTION set_agents_meta_status_changed_at();

CREATE OR REPLACE FUNCTION reject_agents_meta_born_spawner_update() RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'agents_meta.born_spawner is append-only';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER agents_meta_born_spawner_append_only
    BEFORE UPDATE OF born_spawner ON agents_meta
    FOR EACH ROW
    EXECUTE FUNCTION reject_agents_meta_born_spawner_update();

-- ─────────────── events archive (DROPPED — Loki archive stream) ───────────────
-- The frozen PG `events` archive was dropped with the task #1281/#1823 cleanup
-- Every pre-cutover event row
-- lives in the Loki archive stream (parity-verified import, 365d retention),
-- and the cold pg_dump archive is the long-term copy. The baseline omits the
-- table so fresh databases contain only the current read models.

-- ─────────────── user_settings ───────────────
-- Key-value store for frontend preferences (force-graph layout, view state).
-- Each key maps to an opaque JSONB value; the frontend owns its shape.
CREATE TABLE user_settings (
    key         TEXT PRIMARY KEY,
    value       JSONB NOT NULL DEFAULT '{}',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ─────────────── neighbor traversal (derived from the events stream) ───────
-- Recency-weighted "who is this agent connected to" used by the agent inspector relationship graph.
-- Agent tie weights (spawn/fork/resurrect + send_message) and the neighbor walk moved to
-- the event stream in Python (gateway/neighbors.py) when the unified `events` table froze
-- at the LGTM cutover (task #180).
-- ─────────────── machines ───────────────
-- Machine → inbound base URL registry for multi-machine deployment. At the tail of `meiva start` on
-- each machine, UPSERT its own (name, role, url) here. gateway_url is the machine's inbound base URL
-- the rest of the cluster dials: the gateway URL, or an agent-runner's ops server URL
-- `http://<reachable-host>:<ops_port>`. Cross-machine RPC (spawn / lifecycle / status / config /
-- inventory) is a direct POST to that URL's /ops endpoint (gateway/cluster_rpc.py -> services/agent_runner/agent_ops).
-- description is free-text machine metadata surfaced to agents (meiva.self.MACHINE / meiva.agents.list_machines); the framework does not dispatch on it.
-- stopped_at marks an intentional `meiva stop` (best-effort POST /api/cluster/stopping just before local
-- teardown); register_self() clears it back to NULL on `meiva start`. The cluster view is a live probe, so a
-- stopped host and a crashed host both read online=False; stopped_at lets the UI tell them apart.
CREATE TABLE machines (
    name           TEXT PRIMARY KEY,
    gateway_url    TEXT,
    -- capability SET: a host carries 'gateway', 'agent-runner', and/or
    -- 'observability-station' (a single box carries gateway+agent-runner)
    role           TEXT[] NOT NULL DEFAULT '{agent-runner}'
                       CHECK (role <@ ARRAY['gateway', 'agent-runner', 'observability-station']::text[]
                              AND cardinality(role) >= 1),
    -- The last time a process owning one of this machine's units announced the
    -- unit was up (max over its live units) — a boot/announce stamp, NOT a
    -- heartbeat: nothing refreshes it while a host merely keeps running.
    up_since_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    description    TEXT,
    stopped_at     TIMESTAMPTZ,
    -- A planned window around an intentional stop (meiva stop --maintenance-for):
    -- maintenance_until is when the operator says this host returns, and
    -- maintenance_reason the sentence they gave. Both NULL on an open-ended stop,
    -- and cleared by register_self on the next start. A "stopped too long" rule
    -- reads them to tell maintenance from a forgotten stop (task #5464).
    maintenance_until  TIMESTAMPTZ,
    maintenance_reason TEXT,
    -- operator-set staging latch (migration 20260812T000000): a staging host
    -- is registered + visible in the roster but excluded from the rollout
    -- target set (`list_agent_runners`). Never written by register_self or
    -- the ops daemon.
    is_staging     BOOLEAN NOT NULL DEFAULT false,
    -- operator-set pause latch (migration 20260814T182039): paused_at NOT NULL
    -- = the machine is temporarily pulled from the cluster (user scenario:
    -- disconnect for a week, then resume). Excluded from the roster/cluster
    -- panel/agents' list_machines, from `list_agent_runners()` (no probe -> no
    -- offline alert; rollout skips it) and from spawn targets; pause_reason is
    -- the operator's recorded why. register_self NEVER clears the latch — only
    -- `meiva cluster resume` does — so the pause survives the machine's own
    -- re-registrations while it is away. The row (gateway_url/role) is kept:
    -- resume needs it.
    paused_at      TIMESTAMPTZ,
    pause_reason   TEXT
);

COMMENT ON COLUMN machines.maintenance_until IS
    'When the operator says this host returns (meiva stop --maintenance-for); NULL on an open-ended stop';
COMMENT ON COLUMN machines.maintenance_reason IS
    'The operator''s one-line reason for the window, as typed';

-- machine_probe — per-machine status_probe results, written by the gateway
-- heartbeat daemon's liveness pass (Task #1174). Raw probe outcome plus the
-- consecutive-failure count (the anti-jitter gate: a machine is judged offline
-- only after 2 consecutive failed probes). Deliberately NOT a machines-table
-- column: the machines row is a recomputed composition of machine_units
-- (base/cluster/machines.py _recompute_machine_row) and any column there would be
-- clobbered by register_self.
CREATE TABLE machine_probe (
    machine_name         TEXT PRIMARY KEY,
    online               BOOLEAN NOT NULL,
    agent_host_online    BOOLEAN, -- status_probe's existing host-alive verdict; NULL if the probe failed or lacked it
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_probe_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- machine_status_snapshot — the roster's read model: the last status_probe of every
-- roster-visible agent-runner (rollout targets, staging and intentionally stopped
-- hosts), written by the heartbeat liveness pass. `status` is the last ClusterStatus
-- payload (kept across one failed attempt), `status_at` when it was probed; NULL
-- status with reachable = the host answered with a body that is not a ClusterStatus.
CREATE TABLE machine_status_snapshot (
    machine_name         TEXT PRIMARY KEY,
    observed_at          TIMESTAMPTZ NOT NULL,
    reachable            BOOLEAN NOT NULL,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    status               JSONB,
    status_at            TIMESTAMPTZ
);

COMMENT ON TABLE machine_status_snapshot IS
    'Roster read model: the last status_probe per roster-visible agent-runner, written by the heartbeat liveness pass. status holds the last ClusterStatus payload and status_at when it was probed.';

-- machine_units: per-unit capability contributions that COMPOSE the machines row
-- above. One row per (machine_name, home) — `home` is the unit's $MEIVA_HOME. Two
-- co-located units (e.g. a gateway-only unit under ~/.meiva_gateway + an
-- agent-runner-only unit under ~/.meiva) share machine_name but differ by home, so
-- each UPSERTs only its own row instead of clobbering the shared machines row.
-- register_self recomputes the machines row as the union over a machine's
-- non-stopped units; every machines reader is unchanged.
CREATE TABLE machine_units (
    machine_name                 TEXT NOT NULL,
    home                         TEXT NOT NULL,
    serve_gateway                BOOLEAN NOT NULL DEFAULT false,
    serve_agent_runner           BOOLEAN NOT NULL DEFAULT false,
    serve_observability_station  BOOLEAN NOT NULL DEFAULT false,
    url                          TEXT,
    up_since_at        TIMESTAMPTZ,
    stopped_at         TIMESTAMPTZ,
    PRIMARY KEY (machine_name, home)
);

-- (runtime_config_overrides was the API-writable config override layer; config is
-- now single-source in each unit's `.env` and the table was dropped — migration
-- 0047. The other 0010 table, plugins_config_overrides, was dropped in 0035.)

-- ─────────────── deployment_state (R1 — Task #1021) ───────────────
-- Cluster singleton row (id=1 CHECK). It holds the client-side code-version
-- gate's minimum (base/db/code_version_gate.py); the deploy lease, the last
-- update's outcome and the publication evidence it once carried are retired
-- (decisions/2026-10-01-contract-the-retired-deploy-storage.md).
CREATE TABLE deployment_state (
    id           INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    -- The lowest code version allowed to write (client-side gate,
    -- base/db/code_version_gate.py): raised to the gateway's own version at every
    -- gateway start, read by every pooled session. 0 = nothing recorded yet.
    min_code_version BIGINT NOT NULL DEFAULT 0
);

INSERT INTO deployment_state (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

COMMENT ON TABLE deployment_state IS
    'Cluster singleton row (id=1) holding the code-version gate''s minimum, min_code_version. The deploy lease, last-update outcome and publication evidence it once carried were retired (decisions/2026-10-01-contract-the-retired-deploy-storage.md).';

COMMENT ON COLUMN deployment_state.min_code_version IS
    'Lowest code version (first-parent commit count of the process''s loaded commit) allowed to write; every gateway start raises it with GREATEST, every pooled session reads it and a lower process exits (decisions/2026-09-30-client-side-code-version-gate.md). Lowered only by hand after a rollback.';

-- ─────────────── cluster_defaults ───────────────
-- Cluster-level defaults a NEW agent's birth stamp reads. Singleton row; today it
-- carries exactly one value, the default model, edited through
-- GET/PUT /api/config/default-model.
--
-- Not a revival of `runtime_config_overrides` (dropped in 0047 — see the note
-- above this section's neighbours: config is single-source in each unit's `.env`).
-- Nothing reads this into `settings` and no process consults it for its own
-- behavior; it is an input to exactly one event — resolving a `lifecycle="frozen"`
-- field at agent birth (base/agents/model/birth_config.py) — whose output is written onto the
-- agent's own `agents_meta.birth_config`.
--
-- llm_model NULL = no cluster choice; birth resolution falls through to the
-- ordinary config chain (`.env` MEIVA_MODEL, then the code default). A non-NULL
-- value wins over `.env` at that boundary.
-- See migrations/20260731T071500_cluster-defaults.sql.
CREATE TABLE cluster_defaults (
    id         INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    llm_model  TEXT,
    updated_at TIMESTAMPTZ,
    updated_by TEXT
);
-- A fresh baseline resolves the same default as an upgraded database.
INSERT INTO cluster_defaults (id, llm_model) VALUES (1, 'deepseek-flash');

-- ─────────────── schedules ───────────────
-- Gateway-hosted schedules. Declarative at/cron/every rows run one ordinary
-- script process per fire.
CREATE TABLE schedules (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    description TEXT,
    script      TEXT NOT NULL,
    command     TEXT NOT NULL,
    enabled     BOOLEAN NOT NULL DEFAULT true,
    status      TEXT NOT NULL DEFAULT 'stopped'
                CHECK (status IN ('scheduled', 'running', 'stopped', 'error', 'completed', 'cancelled')),
    last_error  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    launch_count     INT NOT NULL DEFAULT 0,  -- crash-backoff launch counter (schedule-manager)
    next_launch_at   TIMESTAMPTZ,
    not_live_since   TIMESTAMPTZ,             -- first sessionless observation of the current outage
    stall_alerted_at TIMESTAMPTZ,             -- the two-hour no-session alert fired for this outage
    desired_revision BIGINT NOT NULL DEFAULT 0,
    applied_revision BIGINT NOT NULL DEFAULT 0,
    launch_generation     TEXT,                    -- session-host generation the current attempt was launched into (NULL = unknown)
    machine               TEXT NOT NULL CONSTRAINT schedules_machine_nonempty CHECK (btrim(machine) <> ''),
    owner_plugin          TEXT CONSTRAINT schedules_owner_plugin_nonempty CHECK (owner_plugin IS NULL OR btrim(owner_plugin) <> ''),
    owner_agent_id        BIGINT REFERENCES agents(id),  -- the agent this schedule speaks as; NULL = command-only (task #6102)
    created_by_agent_id   BIGINT REFERENCES agents(id) ON DELETE SET NULL,
    secret_env_vars       TEXT[] NOT NULL DEFAULT '{}',
    trigger_kind          TEXT NOT NULL
                          CHECK (trigger_kind IN ('at', 'cron', 'every')),
    run_at                TIMESTAMPTZ,
    cron_expr             TEXT,
    interval_seconds      INTEGER CHECK (interval_seconds IS NULL OR interval_seconds >= 30),
    timezone              TEXT NOT NULL DEFAULT 'UTC',
    timeout_seconds       INTEGER NOT NULL DEFAULT 600 CHECK (timeout_seconds > 0),
    on_owner_terminate    TEXT NOT NULL DEFAULT 'cancel'
                          CHECK (on_owner_terminate IN ('cancel', 'keep')),
    CONSTRAINT schedules_trigger_payload_check CHECK (
        (trigger_kind = 'at' AND run_at IS NOT NULL AND cron_expr IS NULL AND interval_seconds IS NULL)
        OR (trigger_kind = 'cron' AND run_at IS NULL AND cron_expr IS NOT NULL AND interval_seconds IS NULL)
        OR (trigger_kind = 'every' AND run_at IS NULL AND cron_expr IS NULL AND interval_seconds IS NOT NULL)
    )
);
COMMENT ON COLUMN schedules.launch_generation IS
    'Session-host generation (the pty-sessions service epoch) the current execution attempt was launched into; NULL when the attempt predates this column or the host could not name itself. A live epoch that differs from this value means the host was replaced and the attempt died with it, which authorizes one automatic relaunch (services/wake/schedule_manager/docs/host-replacement.meiva.okf.md#host-replacement-restart).';
COMMENT ON COLUMN schedules.machine IS
    'Name of the machine assigned to execute this schedule. A machine''s local schedule-manager executes only schedules matching its machine name.';
COMMENT ON COLUMN schedules.owner_plugin IS
    'Plugin directory name that owns and declared this schedule; NULL for operator-created and core builtin schedules.';
COMMENT ON COLUMN schedules.owner_agent_id IS
    'Agent this schedule speaks as and whose workspace contains its declarative run files; NULL means a system-level schedule. The SDK/API may assign it and default placement to that agent''s machine. Written into MEIVA_AGENT_ID and schedule_runs.agent_id; it controls attribution and locality, not additional authority.';
COMMENT ON COLUMN schedules.created_by_agent_id IS
    'Agent that created this schedule (provenance only). Does not affect execution identity, workspace, machine placement, or on_owner_terminate lifecycle cancellation.';
COMMENT ON COLUMN schedules.secret_env_vars IS
    'Environment variable names injected into this schedule''s session at launch.';
COMMENT ON COLUMN schedules.trigger_kind IS
    'Execution model: at/cron/every are declarative single-round triggers.';
COMMENT ON COLUMN schedules.next_launch_at IS
    'The next declarative slot eligible to launch; NULL for completed/cancelled/disabled schedules.';
COMMENT ON COLUMN schedules.on_owner_terminate IS
    'cancel disables unfinished work when its owner agent terminates; keep leaves it independent of owner lifecycle.';
CREATE INDEX ON schedules (enabled);
CREATE INDEX schedules_machine_enabled_idx ON schedules (machine, enabled);
CREATE INDEX schedules_owner_plugin_idx ON schedules (owner_plugin) WHERE owner_plugin IS NOT NULL;
CREATE INDEX schedules_declarative_due_idx ON schedules (machine, next_launch_at)
    WHERE enabled;
CREATE INDEX idx_schedules_created_by_agent_id ON schedules (created_by_agent_id)
    WHERE created_by_agent_id IS NOT NULL;
CREATE INDEX idx_schedules_owner_agent_id ON schedules (owner_agent_id)
    WHERE owner_agent_id IS NOT NULL;

CREATE TABLE resource_creation_receipts (
    operation_key TEXT PRIMARY KEY,
    request_fingerprint TEXT NOT NULL,
    resource_id BIGINT,
    resource_created_at TIMESTAMPTZ,
    resource_updated_at TIMESTAMPTZ,
    accepted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE resource_creation_receipts IS
    'Schedule creation acceptance identities. Only request fingerprint and original resource identity/timestamps are retained, without raw request/config/secret copies or expiry.';

CREATE TABLE schedule_operation_receipts (
    operation_key TEXT PRIMARY KEY,
    request JSONB NOT NULL,
    response JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE schedule_operation_receipts IS
    'Immutable schedule mutation receipts, committed with desired state and sync work; retained without expiry so old retries cannot become new restart intents.';

CREATE TABLE schedule_sync_requests (
    schedule_id  BIGINT NOT NULL,
    machine      TEXT NOT NULL CONSTRAINT schedule_sync_requests_machine_nonempty CHECK (btrim(machine) <> ''),
    requested_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (schedule_id, machine)
);

COMMENT ON TABLE schedule_sync_requests IS
    'Pending desired-state convergence. Matching revision/session provenance is adopted. The consumer deletes a row after convergence, only if requested_at is unchanged.';
COMMENT ON COLUMN schedule_sync_requests.machine IS
    'Target machine where the schedule convergence or session reaping should be performed.';

CREATE TABLE schedule_owner_changes (
    id           BIGSERIAL PRIMARY KEY,
    schedule_id  BIGINT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    old_owner_id BIGINT REFERENCES agents(id),
    new_owner_id BIGINT REFERENCES agents(id),
    source       TEXT NOT NULL CONSTRAINT schedule_owner_changes_source_nonempty CHECK (btrim(source) <> ''),
    reason       TEXT NOT NULL CONSTRAINT schedule_owner_changes_reason_nonempty CHECK (btrim(reason) <> ''),
    changed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX schedule_owner_changes_schedule_idx ON schedule_owner_changes (schedule_id, changed_at DESC);
COMMENT ON TABLE schedule_owner_changes IS
    'Append-only record of owner assignments made through scripts/host_ops/set_schedule_owner.py: old and new owner, the operator host that ran it, the reason typed, and when. The API cannot change an owner, so this is the only audit surface for one.';
COMMENT ON COLUMN schedule_owner_changes.source IS
    'Who made the assignment: `ops:<hostname>` from the machine that ran the provisioning tool.';

CREATE TABLE schedule_versions (
    id          BIGSERIAL PRIMARY KEY,
    schedule_id BIGINT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    script      TEXT NOT NULL,
    command     TEXT NOT NULL,
    note        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ON schedule_versions (schedule_id, created_at DESC);

-- Run history: append-only log of a schedule's runs, for the UI's "last run" +
-- history drawer. The schedule runner appends one row per process execution —
-- ok = NULL while in-progress, closed with the outcome on exit. Severable
-- observability: a write failure never affects the schedule itself.
CREATE TABLE schedule_runs (
    id          BIGSERIAL PRIMARY KEY,
    schedule_id BIGINT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    ran_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    ok          BOOLEAN,
    agent_id    BIGINT REFERENCES agents(id),  -- reserved: a future script self-report could set it; the runner never does, so NULL today (FK since 20260810T224356)
    note        TEXT,
    scheduled_for TIMESTAMPTZ
);
CREATE INDEX ON schedule_runs (schedule_id, ran_at DESC);
COMMENT ON COLUMN schedule_runs.scheduled_for IS
    'Declarative slot claimed by this run; NULL for legacy resident-process runs.';

CREATE OR REPLACE FUNCTION cancel_agent_schedules_on_termination()
RETURNS TRIGGER AS $$
DECLARE
    cancelled_schedules TEXT;
BEGIN
    IF NEW.status = 'terminated' AND OLD.status IS DISTINCT FROM 'terminated' THEN
        -- Restart intent is local to the releasing transaction, including
        -- savepoints; the terminate command remains the auto-resurrection fence.
        IF NEW.termination_source = 'user'
           AND current_setting('meiva.lifecycle_release', true) = 'restart' THEN
            RETURN NEW;
        END IF;

        WITH cancelled AS (
            UPDATE schedules
            SET enabled = FALSE,
                status = 'cancelled',
                next_launch_at = NULL,
                updated_at = now()
            WHERE owner_agent_id = NEW.id
              AND on_owner_terminate = 'cancel'
              AND status NOT IN ('completed', 'cancelled')
            RETURNING id, name
        )
        SELECT string_agg(format('- #%s: %s', id, name), E'\n' ORDER BY id)
        INTO cancelled_schedules FROM cancelled;

        IF cancelled_schedules IS NOT NULL THEN
            INSERT INTO inbound_messages (agent_id, content, kind, source, payload)
            VALUES (
                NEW.id,
                'Owner termination cancelled these schedules '
                || '(on_owner_terminate=cancel):' || E'\n' || cancelled_schedules,
                'system_note', 'system:schedules',
                '{"note_tag": "lifecycle_terminate", "passive": true}'::jsonb
            );
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER agents_meta_cancel_schedules
    AFTER UPDATE OF status ON agents_meta
    FOR EACH ROW
    EXECUTE FUNCTION cancel_agent_schedules_on_termination();

-- Per-cron-slot at-most-once claims for resident schedules. Both startup
-- catch-up and normal online fires claim through this table before invoking a
-- schedule's fire function. A claim intentionally survives callback failure:
-- this is at-most-once, not at-least-once delivery.
CREATE TABLE schedule_fire_log (
    id           BIGSERIAL PRIMARY KEY,
    schedule_id  BIGINT NOT NULL REFERENCES schedules(id) ON DELETE CASCADE,
    slot_fire_at TIMESTAMPTZ NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (schedule_id, slot_fire_at)
);

-- meiva_runner surface for schedules (Slice 1): schedule-manager runs as meiva_runner on every machine
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, UPDATE ON schedules TO meiva_runner;
        GRANT SELECT, INSERT, UPDATE ON schedule_runs TO meiva_runner;
        GRANT SELECT, DELETE ON schedule_sync_requests TO meiva_runner;
        GRANT SELECT, INSERT ON schedule_fire_log TO meiva_runner;
        GRANT USAGE, SELECT ON SEQUENCE schedule_runs_id_seq TO meiva_runner;
        GRANT USAGE, SELECT ON SEQUENCE schedule_fire_log_id_seq TO meiva_runner;
    END IF;
END $$;

-- ─────────────── extension registry ───────────────
-- The cluster owns which extensions exist and their default enablement; the
-- machine owns only capabilities. Slice S2 of
-- future/infra/extensions/extension-ownership.md (issue #39); the ownership model is
-- decisions/2026-08-21-extension-ownership-three-tiers.md.

CREATE TABLE extension_blobs (
    content_hash TEXT PRIMARY KEY,      -- base.packages.extensions.install_registry.tree_hash of the landed tree
    archive      BYTEA NOT NULL,        -- tar of that tree, IGNORED_NAMES excluded
    size_bytes   INTEGER NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- The cap is a CONSTRAINT, not a convention. Extension content is source
    -- trees (markdown, a little Python); large artifacts are host provisioning
    -- and do not belong in the cluster's data plane. 8 MiB is far above any
    -- real package and far below "someone put a model checkpoint in Postgres".
    -- base/packages/extensions/registry.py:MAX_BLOB_BYTES carries the same number and
    -- base/packages/extensions/tests/test_extensions_registry.py pins the two together by writing
    -- exactly the cap and exactly one byte over.
    CONSTRAINT extension_blobs_size_cap CHECK (size_bytes > 0 AND size_bytes <= 8388608),
    -- The declared size must BE the archive's size — otherwise the cap is
    -- checked against a number the writer chose rather than the bytes stored.
    CONSTRAINT extension_blobs_size_is_real CHECK (size_bytes = octet_length(archive))
);

CREATE TABLE extensions (
    name            TEXT PRIMARY KEY,   -- match_key-folded (dash/underscore are one name)
    kind            TEXT NOT NULL CHECK (kind IN ('skill', 'plugin', 'mcp')),
    source          TEXT NOT NULL,      -- 'repo' | git URL | 'local:<machine>'
    source_ref      TEXT,               -- commit/tag as installed, when source is git
    version         TEXT,               -- manifest version, when the package declares one
    content_hash    TEXT REFERENCES extension_blobs(content_hash),
    manifest        JSONB,              -- meiva-plugin.json as landed
    default_enabled BOOLEAN NOT NULL DEFAULT true,
    installed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Repo-shipped content does NOT ride the data plane: it is already
    -- cluster-consistent via commit-pinned rollout, and its trust story is the
    -- checkout. A 'repo' row exists only to carry `default_enabled`, so it must
    -- have no blob; everything that arrived by INSTALL must have one. Encoding
    -- it here makes "the registry owns what arrives by install, not by release"
    -- a schema fact rather than a sentence in a design doc.
    CONSTRAINT extensions_blob_iff_installed CHECK (
        (source = 'repo' AND content_hash IS NULL)
        OR (source <> 'repo' AND content_hash IS NOT NULL)
    )
);

-- The materialization query is "what should this machine have", which reads the
-- enabled rows; kind narrows it per slice (S2 materializes only skills).
CREATE INDEX idx_extensions_enabled_kind ON extensions (kind) WHERE default_enabled;

-- ─────────────── web sessions ───────────────
-- Opaque browser credentials with server-side expiry and revocation. The
-- gateway keeps only short positive cache entries; this table is authoritative.
CREATE TABLE IF NOT EXISTS web_sessions (
    id TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_agent TEXT NOT NULL DEFAULT '',
    ip TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS web_sessions_expires_idx ON web_sessions (expires_at);

-- ─────────────── plugin_stats ───────────────
-- Runtime values behind declared statistics-panel cards
-- (`contributions.ui.stats`): one upsert-only row per (plugin, id), written by
-- the plugin's own refresh code through base/packages/plugins/stats.py and read into
-- GET /api/stats/dashboard. A declared card with no row is the console's
-- empty state; a failed refresh writes status=error with the reason in detail,
-- and a value that stops being refreshed keeps its row so staleness is visible.
CREATE TABLE plugin_stats (
    plugin      TEXT        NOT NULL,
    id          TEXT        NOT NULL,
    value       TEXT        NOT NULL,
    detail      TEXT,
    status      TEXT        NOT NULL DEFAULT 'ok'
                            CHECK (status IN ('ok', 'warn', 'error')),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by  TEXT,
    PRIMARY KEY (plugin, id),
    resets JSONB NOT NULL DEFAULT '[]'::jsonb
);

COMMENT ON TABLE plugin_stats IS
    'Runtime values behind declared statistics-panel cards (contributions.ui.stats): one upsert-only row per (plugin, id). A declared card with no row is the console''s empty state; a failed refresh writes status=error with the reason in detail.';

-- meiva_runner surface: a plugin's refresh code runs in the runner process
-- (agent-process hook or daemon) and upserts its own cards — INSERT, UPDATE,
-- SELECT; no DELETE (a card that stops being reported keeps its last value and
-- updated_at, which is what makes staleness visible). Gated on the role's
-- existence: fresh bootstrap applies this baseline before install birth
-- creates meiva_runner, and base/cluster/authority/groups.py's ensure_groups
-- grants the same surface at birth.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, UPDATE ON plugin_stats TO meiva_runner;
    END IF;
END $$;

-- ─────────────── understanding_nodes ───────────────
-- The understanding tree behind the run-timeline narrative layers. One row per
-- node, keyed by the deterministic message span: depth 1 is written by a chunk
-- call (a group of message units and its summary), each level above by an
-- upper-level grouping check. The node's single text plus the hashes that make
-- writes idempotent (text_hash). Boundaries are never trimmed (#1125), so the
-- span identity is stable across runs.
CREATE TABLE understanding_nodes (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL,
    depth INTEGER NOT NULL CHECK (depth >= 1),
    span_start INTEGER NOT NULL,
    span_end INTEGER NOT NULL,
    start_ts TIMESTAMPTZ,
    end_ts TIMESTAMPTZ,
    segment_key TEXT NOT NULL,
    text TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    children_count INTEGER NOT NULL,
    parent_id BIGINT REFERENCES understanding_nodes(id) ON DELETE SET NULL,
    -- What produced the node, so its generation cost joins by id: a level-1 node names its chunk
    -- job (understanding_chunk_jobs.id), a node above names its grouping check
    -- (understanding_group_calls.check_key). NULL on rows written before the link existed.
    job_id BIGINT,
    check_key TEXT,
    model TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    -- Every written node is final (its text is a pure function of its input
    -- hash); a rebuild reconciles superseded provisional cuts away rather
    -- than rewriting them (store.write_tree). Kept explicit for a future
    -- structure-ahead-of-text pass; today every row is TRUE.
    sealed BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX understanding_nodes_identity
    ON understanding_nodes (agent_id, depth, span_start, span_end);
CREATE INDEX understanding_nodes_window
    ON understanding_nodes (agent_id, start_ts, end_ts);
CREATE INDEX understanding_nodes_reuse
    ON understanding_nodes (agent_id, input_hash);

COMMENT ON TABLE understanding_nodes IS
    'The understanding tree: one text per (agent_id, depth, message span) — depth 1 written by a chunk call, each level above by an upper-level grouping check; hashes make rewrites idempotent.';

-- meiva_runner surface: the generation pass ships as a gateway-side worker, but
-- the operational first-run / ad-hoc regeneration path executes from the
-- agent/runner side (task #3704) — SELECT, INSERT, UPDATE, and DELETE for the
-- write-side reconciliation that removes rows of a superseded earlier cut
-- when a rebuild re-cuts the same stretch. Gated on the role's existence:
-- fresh bootstrap applies this baseline before install birth creates
-- meiva_runner, and
-- base/cluster/authority/groups.py's ensure_groups grants the same surface at
-- birth.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON understanding_nodes TO meiva_runner;
        GRANT USAGE, SELECT ON SEQUENCE understanding_nodes_id_seq TO meiva_runner;
    END IF;
END $$;

-- ─────────────── understanding_chunk_jobs ───────────────
-- Chunk-triggered understanding queue (see migrations/20261007T045501_understanding-chunk-tree.sql):
-- one row per context stretch the understanding layer must describe; claimed
-- with SKIP LOCKED by the agent-host loop. Gated grant: fresh bootstrap applies
-- this baseline before install birth creates meiva_runner.
CREATE TABLE IF NOT EXISTS understanding_chunk_jobs (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL,
    compact_version INTEGER NOT NULL,
    start_index INTEGER NOT NULL,
    end_index INTEGER NOT NULL,
    end_msg_id TEXT NOT NULL,
    boundary_checkpoint_id TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'done', 'failed', 'skipped')),
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at TIMESTAMPTZ,
    -- When the job first waited for something outside it (a checkpoint that has not caught up, a
    -- database blink); the give-up clock. NULL while it has never waited, so a job queued while
    -- the feature is off is not timed.
    waiting_since TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS understanding_chunk_jobs_identity
    ON understanding_chunk_jobs (agent_id, compact_version, start_index, end_index);
CREATE INDEX IF NOT EXISTS understanding_chunk_jobs_live
    ON understanding_chunk_jobs (id) WHERE status IN ('pending', 'running');

COMMENT ON TABLE understanding_chunk_jobs IS
    'Chunk-triggered understanding queue: one row per context stretch to describe; claimed with SKIP LOCKED by the agent-host loop, result lands as a depth-1 understanding_nodes row.';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, UPDATE ON understanding_chunk_jobs TO meiva_runner;
        GRANT USAGE, SELECT ON SEQUENCE understanding_chunk_jobs_id_seq TO meiva_runner;
    END IF;
END $$;

-- ─────────────── understanding_chunk_calls ───────────────
-- Raw record of each provider call of chunk-triggered understanding (see
-- migrations/20261007T045501_understanding-chunk-tree.sql): the instruction, the reply as
-- returned, usage, timing; failed calls included. Gated grant, like the queue.
CREATE TABLE IF NOT EXISTS understanding_chunk_calls (
    id BIGSERIAL PRIMARY KEY,
    job_id BIGINT NOT NULL,
    agent_id BIGINT NOT NULL,
    attempt INTEGER NOT NULL,
    round INTEGER NOT NULL,
    model TEXT NOT NULL,
    instruction TEXT NOT NULL,
    prefix_len INTEGER NOT NULL,
    start_offset INTEGER NOT NULL,
    content JSONB,
    tool_calls JSONB,
    additional_kwargs JSONB,
    usage_metadata JSONB,
    response_metadata JSONB,
    duration_ms DOUBLE PRECISION NOT NULL,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind TEXT NOT NULL DEFAULT 'leaf',
    problem TEXT
);
CREATE INDEX IF NOT EXISTS understanding_chunk_calls_job
    ON understanding_chunk_calls (job_id, attempt, round);
CREATE INDEX IF NOT EXISTS understanding_chunk_calls_agent
    ON understanding_chunk_calls (agent_id, created_at);

COMMENT ON TABLE understanding_chunk_calls IS
    'Raw record of each provider call of chunk-triggered understanding (instruction, reply as returned, usage, timing, error); failed calls included.';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT INSERT ON understanding_chunk_calls TO meiva_runner;
        GRANT USAGE, SELECT ON SEQUENCE understanding_chunk_calls_id_seq TO meiva_runner;
    END IF;
END $$;

-- ─────────────── understanding_group_state / understanding_group_calls ───────────────
-- Upper-level grouping of the understanding tree (see migrations/20261007T045501_understanding-chunk-tree.sql):
-- the per-(agent, level) check cursor with its lease, and the raw record of each grouping provider call.
CREATE TABLE IF NOT EXISTS understanding_group_state (
    agent_id BIGINT NOT NULL,
    level INTEGER NOT NULL,
    last_checked_open INTEGER NOT NULL DEFAULT 0,
    claimed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, level)
);

COMMENT ON TABLE understanding_group_state IS
    'Upper-level grouping cursor per (agent, level): open-node count at the last check, and the lease of the runner checking it.';

CREATE TABLE IF NOT EXISTS understanding_group_calls (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL,
    level INTEGER NOT NULL,
    check_key TEXT NOT NULL,
    round INTEGER NOT NULL,
    model TEXT NOT NULL,
    mode TEXT,
    open_ids BIGINT[] NOT NULL,
    request TEXT NOT NULL,
    content JSONB,
    additional_kwargs JSONB,
    usage_metadata JSONB,
    response_metadata JSONB,
    duration_ms DOUBLE PRECISION NOT NULL,
    problem TEXT,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS understanding_group_calls_check
    ON understanding_group_calls (check_key, round);
CREATE INDEX IF NOT EXISTS understanding_group_calls_agent
    ON understanding_group_calls (agent_id, created_at);

COMMENT ON TABLE understanding_group_calls IS
    'Raw record of each provider call of an upper-level grouping check (request, reply as returned, usage, timing, refusal reason, error); failed calls included.';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, UPDATE ON understanding_group_state TO meiva_runner;
        GRANT INSERT ON understanding_group_calls TO meiva_runner;
        GRANT USAGE, SELECT ON SEQUENCE understanding_group_calls_id_seq TO meiva_runner;
    END IF;
END $$;

-- ─────────────── understanding_rebuilds / understanding_builds ───────────────
-- Manual build of the understanding tree (see migrations/2026/10/07/20261007T114500_understanding-manual-build.sql).
--
-- understanding_rebuilds: the queue of upper-level rebuilds. A build enqueues one per agent (builds
-- of one agent merge into the agent's pending row); the agent-host loop claims it once the agent
-- has no chunk job pending or running, drops every node above level 1 and the grouping cursor, and
-- replays the leaves in message order (base/agents/history/hierarchy/rebuild.py).
--
-- understanding_builds: one row per build request that was executed (not a dry run): the sessions
-- asked for, the chunk jobs it enqueued or merged into ([{job_id, session}]) and its rebuild, so
-- GET .../understanding/builds/{id} can report progress and cost.

CREATE TABLE IF NOT EXISTS understanding_rebuilds (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'done', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    leaves INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    claimed_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    error TEXT
);
CREATE INDEX IF NOT EXISTS understanding_rebuilds_live
    ON understanding_rebuilds (agent_id, id) WHERE status IN ('pending', 'running');

COMMENT ON TABLE understanding_rebuilds IS
    'Queue of upper-level rebuilds of the understanding tree: one pending row per agent absorbs concurrent builds; claimed by the agent-host loop once the agent has no live chunk job.';

CREATE TABLE IF NOT EXISTS understanding_builds (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL,
    sessions INTEGER[] NOT NULL,
    jobs JSONB NOT NULL,
    rebuild_id BIGINT NOT NULL REFERENCES understanding_rebuilds (id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS understanding_builds_agent
    ON understanding_builds (agent_id, id);

COMMENT ON TABLE understanding_builds IS
    'One executed manual build of the understanding tree: the sessions asked for, the chunk jobs it owns ([{job_id, session}]) and its upper-level rebuild.';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, UPDATE ON understanding_rebuilds TO meiva_runner;
        GRANT DELETE ON understanding_group_state TO meiva_runner;
    END IF;
END $$;

-- ─────────────── audit_events ───────────────
-- The system of record for category=audit events: who did what to whom, kept
-- permanently. Rows are written by the producer, in the business transaction
-- that made the fact (or in its own short transaction when the producer owns
-- none); Loki receives the same event afterwards as an observation copy.
--
-- Columns follow the unified event model (decisions/2026-08-04-event-system-design.md).
-- event_uid is the surrogate id the event stream already carries for the same
-- event (base.telemetry.emitter.event_id, a 64-bit blake2b) reinterpreted as a
-- signed 64-bit integer, so a redelivered event is idempotent. id only orders
-- ties; identity order is not commit order, so nothing may tail by it.
-- imported_from is set on rows backfilled from the pre-cutover stores and is
-- NULL on every live row.
CREATE TABLE audit_events (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_uid       BIGINT NOT NULL UNIQUE,
    ts              TIMESTAMPTZ NOT NULL,
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    trace_id        TEXT,
    span_id         TEXT,
    agent_id        BIGINT,
    machine         TEXT NOT NULL,
    machine_hostname TEXT,
    process         TEXT NOT NULL,
    event_name      TEXT NOT NULL,
    level           TEXT NOT NULL CHECK (level IN ('debug', 'info', 'warning', 'error', 'critical')),
    source          TEXT NOT NULL,
    target_agent_id BIGINT,
    attributes      JSONB NOT NULL DEFAULT '{}'::jsonb,
    imported_from   TEXT
);

-- meiva:note
-- The single read path for the machine dimension (task #6089): readers select this view
-- instead of the column, so exactly one place knows the historical hostnames. A row keeps the
-- `machine` value it was written with; `machine_canonical` adds the mapped name and
-- `machine_mapped` says whether the mapping recognized it.
CREATE VIEW audit_events_canonical AS
SELECT
    a.*,
    CASE a.machine
        WHEN 'Zyons-Mac-mini.local' THEN 'macmini'
        WHEN 'zhangzhiyuandeMac-mini.local' THEN 'company-mini'
        WHEN 'Zhiyuans-MacBook-Air-606.local' THEN 'macbook-air'
        WHEN 'zhiyuanzhangs-MacBook-Air.local' THEN 'company-air'
        ELSE a.machine
    END AS machine_canonical,
    COALESCE(a.machine IN (
        'Zyons-Mac-mini.local',
        'zhangzhiyuandeMac-mini.local',
        'Zhiyuans-MacBook-Air-606.local',
        'zhiyuanzhangs-MacBook-Air.local'
    ), false) AS machine_mapped
FROM audit_events a;

CREATE INDEX audit_events_ts ON audit_events (ts);
CREATE INDEX audit_events_agent_ts ON audit_events (agent_id, ts);
CREATE INDEX audit_events_name_ts ON audit_events (event_name, ts);
CREATE INDEX audit_events_target_ts ON audit_events (target_agent_id, ts)
    WHERE target_agent_id IS NOT NULL;

COMMENT ON TABLE audit_events IS
    'Append-only record of category=audit events; Loki holds only a projection. Permanent: no UPDATE, DELETE or TRUNCATE.';

CREATE FUNCTION reject_audit_events_rewrite() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_events is append-only; % is forbidden', TG_OP;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_events_append_only
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION reject_audit_events_rewrite();
CREATE TRIGGER audit_events_no_truncate
    BEFORE TRUNCATE ON audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION reject_audit_events_rewrite();

-- Application surface: both groups read and append. The gateway group's blanket
-- DML grant (and the default privileges for new tables) would also give it
-- UPDATE and DELETE, so those are revoked here and again wherever
-- base/cluster/authority/groups.py converges the grants; the triggers above
-- stay the guarantee for every other role. Gated on the roles' existence: fresh
-- bootstrap applies this before install birth creates them.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT ON audit_events TO meiva_runner;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_gateway') THEN
        REVOKE UPDATE, DELETE ON audit_events FROM meiva_gateway;
    END IF;
END $$;

CREATE TABLE llm_usage_ledger (
    call_id text PRIMARY KEY CHECK (call_id <> ''),
    occurred_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    agent_id bigint,
    machine text NOT NULL,
    cluster text NOT NULL,
    source text,
    billing text NOT NULL CHECK (billing IN ('api', 'subscription')),
    usage_kind text NOT NULL,
    model text NOT NULL,
    requested_model text,
    provider text,
    provider_request_id text,
    calls bigint NOT NULL CHECK (calls > 0),
    complete boolean NOT NULL,
    tokens_in bigint CHECK (tokens_in >= 0),
    tokens_out bigint CHECK (tokens_out >= 0),
    tokens_reasoning bigint CHECK (tokens_reasoning >= 0),
    cache_read bigint CHECK (cache_read >= 0),
    cache_write_5m bigint CHECK (cache_write_5m >= 0),
    cache_write_1h bigint CHECK (cache_write_1h >= 0),
    cache_write_30m bigint CHECK (cache_write_30m >= 0),
    cost_usd numeric CHECK (cost_usd >= 0 AND cost_usd < 'Infinity'::numeric),
    price_snapshot jsonb NOT NULL,
    price_source text CHECK (price_source IN ('live', 'legacy', 'historical_catalog')),
    CHECK ((cost_usd IS NULL) = (price_source IS NULL))
);

CREATE INDEX llm_usage_ledger_occurred_at ON llm_usage_ledger (occurred_at);
CREATE INDEX llm_usage_ledger_agent_occurred_at ON llm_usage_ledger (agent_id, occurred_at);

COMMENT ON TABLE llm_usage_ledger IS
    'One usage report per source identity. API and subscription sums are disjoint. Rows have no retention expiry.';
COMMENT ON COLUMN llm_usage_ledger.complete IS
    'Whether the usage source considers its reported token counts complete.';
COMMENT ON COLUMN llm_usage_ledger.cost_usd IS
    'Usage-time USD list price, virtual for subscription calls. NULL means no known price.';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT ON llm_usage_ledger TO meiva_runner;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_gateway') THEN
        REVOKE UPDATE, DELETE ON llm_usage_ledger FROM meiva_gateway;
    END IF;
END
$$;

CREATE INDEX llm_usage_ledger_unpriced
    ON llm_usage_ledger (occurred_at, call_id) WHERE cost_usd IS NULL;

CREATE FUNCTION llm_usage_ledger_price_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.cost_usd IS NOT NULL
       OR NEW.cost_usd IS NULL
       OR (to_jsonb(NEW) - 'cost_usd' - 'price_snapshot' - 'price_source')
          IS DISTINCT FROM (to_jsonb(OLD) - 'cost_usd' - 'price_snapshot' - 'price_source') THEN
        RAISE EXCEPTION 'llm_usage_ledger: a row changes only from unpriced to priced (call %)', OLD.call_id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER llm_usage_ledger_price_only
    BEFORE UPDATE ON llm_usage_ledger
    FOR EACH ROW EXECUTE FUNCTION llm_usage_ledger_price_only();

COMMENT ON INDEX llm_usage_ledger_unpriced IS
    'The rows the events-maintenance pass still has to price; empty when every row has a cost.';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_gateway') THEN
        GRANT UPDATE (cost_usd, price_snapshot, price_source) ON llm_usage_ledger TO meiva_gateway;
    END IF;
END
$$;

-- ─────────────── schema_migrations ───────────────
-- Applied-migration registry — maintained by `base.deploy.schema.migrations`. Keyed by
-- migration NAME (an applied SET, not a high-water integer). This whole file is
-- the squashed baseline, so a fresh DB stamps the baseline sentinel and any
-- non-idempotent deltas already folded into this schema instead of replaying
-- them. Post-baseline deltas live in
-- `migrations/YYYYMMDDTHHMMSS_*.sql`; after a successful apply the runner INSERTs
-- the new name. Keep `_BASELINE_NAME` in `base/deploy/schema/migrations.py` in sync with the
-- sentinel below (CI lint checks it).
CREATE TABLE schema_migrations (
    name       TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Seed: stamp the squashed baseline (this file IS the baseline). A fresh DB is
-- "already at the baseline"; `apply_pending_migrations` then applies only the
-- post-baseline files in migrations/ that are not folded below.
INSERT INTO schema_migrations (name) VALUES ('00000000T000000_baseline');

-- Current reset anchor: the previous 8 migration names are folded into this schema.
INSERT INTO schema_migrations (name) VALUES ('20261101T170000_schema-baseline');
INSERT INTO schema_migrations (name) VALUES ('20261130T042900_harness-auth-retirement');
INSERT INTO schema_migrations (name) VALUES ('20261130T043400_agent-display-to-user');
INSERT INTO schema_migrations (name) VALUES ('20261129T221343_runtime-write-lease');
INSERT INTO schema_migrations (name) VALUES ('20261204T115350_runtime-stream-admission');
INSERT INTO schema_migrations (name) VALUES ('20261128T155000_external-fork-birth');

-- The eight deltas the 2026-11-01 reset folded into this file, stamped so a fresh
-- database never replays them. Three of them also ship as post-baseline files: the
-- deployments that predate the reset never ran them, and a file is the only thing
-- that can apply their effects there. A stamped name is skipped, so the files are
-- inert on a fresh database and the whole 8-name generation is present either way.
INSERT INTO schema_migrations (name) VALUES ('20261026T091500_schema-baseline');
INSERT INTO schema_migrations (name) VALUES ('20261027T191344_task-reminders-pause');
INSERT INTO schema_migrations (name) VALUES ('20261029T101641_drop-impersonation-capability-columns');
INSERT INTO schema_migrations (name) VALUES ('20261101T223334_drop-impersonation-capability-columns');
INSERT INTO schema_migrations (name) VALUES ('20261029T224800_signal-state');
INSERT INTO schema_migrations (name) VALUES ('20261031T172218_machine-placed-schedules');
INSERT INTO schema_migrations (name) VALUES ('20261101T050900_unified-file-upload');
INSERT INTO schema_migrations (name) VALUES ('20261101T081023_harness-switch-and-external-messages');
INSERT INTO schema_migrations (name) VALUES ('20261101T091332_retire-display-and-timeline-settings');
INSERT INTO schema_migrations (name) VALUES ('20261102T140800_add-notice-source-verified-by');
INSERT INTO schema_migrations (name) VALUES ('20261106T032125_user-delivery-messages');
INSERT INTO schema_migrations (name) VALUES ('20261107T080823_drop-agent-pages');
INSERT INTO schema_migrations (name) VALUES ('20261107T103459_delete-inbound-reminders');
INSERT INTO schema_migrations (name) VALUES ('20261107T103500_drop-agent-impersonations');
-- The cost split's columns are already in this file's table definitions above, so a
-- fresh database never replays the migration that adds them to an older one.
INSERT INTO schema_migrations (name) VALUES ('20261108T122000_split-llm-cost-by-billing-mode');
-- Two older migrations read or alter the observation projection and `telemetry_events`, which
-- this file no longer has (dropped by 20261124T180256_drop-telemetry-event-tables); a fresh
-- database has neither the tables nor rows to backfill, so it must not replay them.
INSERT INTO schema_migrations (name) VALUES ('20261107T100700_backfill-agent-model-and-birth-config');
INSERT INTO schema_migrations (name) VALUES ('20261122T042800_drop-event-dismissals-and-add-telemetry-deployed-sha');
-- The seen-cursor migration backfills from the publications' read_at, which this file no
-- longer has, so a fresh database must not replay it.
INSERT INTO schema_migrations (name) VALUES ('20261110T153500_agent-user-seen');
-- The legacy-notice resolution reads the questions table's expire_at, which this file no longer has;
-- a fresh database has no legacy rows to resolve, so it must not replay it either.
INSERT INTO schema_migrations (name) VALUES ('20261111T023500_resolve-legacy-notices');
-- The expand step of the notice storage rework alters the questions table's local_id, which this file no
-- longer has; everything else it did is already in the table above.
INSERT INTO schema_migrations (name) VALUES ('20261111T080521_drop-dead-notice-storage');
-- These two migrations add and then remove columns of the question table under its old name;
-- a fresh database has neither the old name nor the columns, so it must not replay them.
INSERT INTO schema_migrations (name) VALUES ('20261108T211435_add-notice-schedule-id');
INSERT INTO schema_migrations (name) VALUES ('20261111T144830_drop-agent-notices-legacy-columns');
-- The rename and tightening of the question and publication tables is already in the definitions
-- above (new names, narrowed constraints); a fresh database has nothing to rename.
INSERT INTO schema_migrations (name) VALUES ('20261111T193000_split-questions-and-publications');
-- The external harness timeline table and the stored-transcript tables are dropped from this
-- baseline; a fresh database has none of them, so it must not replay the migrations that altered
-- or dropped them.
INSERT INTO schema_migrations (name) VALUES ('20261112T101810_harness-timeline-source-key');
INSERT INTO schema_migrations (name) VALUES ('20261112T124500_harness-call-item-index');
INSERT INTO schema_migrations (name) VALUES ('20261112T192342_drop-harness-transcript-tables');
INSERT INTO schema_migrations (name) VALUES ('20261114T165000_drop-agent-harness-messages');
-- The declarative schedule baseline supersedes the provisioning-only owner comment; its table
-- and append-only protections are already defined above, so a fresh database skips that delta.
INSERT INTO schema_migrations (name) VALUES ('20261103T105346_schedule-owner-agent');
INSERT INTO schema_migrations (name) VALUES ('20261103T142200_schedule-owner-provisioning');
INSERT INTO schema_migrations (name) VALUES ('20261116T190521_declarative-schedules');
INSERT INTO schema_migrations (name) VALUES ('20261117T100900_drop-schedule-daemon-trigger');
INSERT INTO schema_migrations (name) VALUES ('20261123T184513_llm-usage-ledger');
INSERT INTO schema_migrations (name) VALUES ('20261124T094903_llm-usage-ledger-price-only');
INSERT INTO schema_migrations (name) VALUES ('20261125T062000_agent-harness-epochs');
INSERT INTO schema_migrations (name) VALUES ('20261129T225515_runtime-record-bindings');
INSERT INTO schema_migrations (name) VALUES ('20261130T012445_external-preparation');

-- Keyed-operation receipts never expire into fresh effects (questions, publications' seen cursor,
-- reply-suggestion feedback).
CREATE TABLE keyed_operation_receipts (
    path TEXT NOT NULL,
    operation_key TEXT NOT NULL CHECK (char_length(operation_key) BETWEEN 1 AND 128),
    request JSONB NOT NULL,
    receipt JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (path, operation_key)
);

-- Acceptance snapshots survive queue retention without pinning its rows.
CREATE TABLE agent_control_receipts (
    path TEXT NOT NULL,
    operation_key TEXT NOT NULL CHECK (char_length(operation_key) BETWEEN 1 AND 128),
    agent_id BIGINT NOT NULL CHECK (agent_id > 0),
    kind TEXT NOT NULL CHECK (kind IN ('cancel','compact_request')),
    result TEXT NOT NULL CHECK (result IN ('enqueued','already_terminated')),
    inbound_id BIGINT CHECK (inbound_id > 0),
    accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (path, operation_key),
    CONSTRAINT agent_control_receipt_shape_check CHECK (
        (result = 'enqueued' AND inbound_id IS NOT NULL)
        OR (result = 'already_terminated' AND kind = 'cancel' AND inbound_id IS NULL)
    )
);
COMMENT ON TABLE agent_control_receipts IS
    'Immutable cancel/compact acceptance snapshots, not execution receipts or a queue; no expiry or foreign key may turn a retained retry into fresh work or pin queue retention.';

CREATE TABLE agent_upload_batches (
    operation_key text PRIMARY KEY,
    agent_id bigint NOT NULL,
    request_fingerprint text NOT NULL,
    manifest jsonb NOT NULL,
    receipt jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    ready_at timestamptz,
    CHECK ((receipt IS NULL) = (ready_at IS NULL))
);
CREATE INDEX agent_upload_batches_receiving_agent_idx
    ON agent_upload_batches (agent_id) WHERE receipt IS NULL;
COMMENT ON TABLE agent_upload_batches IS
    'Historical silent native-image upload identities (nothing writes one now); receiving manifests keep reserving quota without expiry, ready receipts replay acceptance.';

CREATE TABLE agent_launch_retry_receipts (
    operation_key text PRIMARY KEY,
    agent_id bigint NOT NULL,
    prior_attempt_id uuid NOT NULL,
    launch_attempt_id uuid NOT NULL UNIQUE,
    machine text NOT NULL,
    config_overlay jsonb,
    birth_config jsonb,
    acceptance jsonb NOT NULL
);
COMMENT ON TABLE agent_launch_retry_receipts IS
'Immutable guarded retry-launch intents; retain after target deletion, no TTL.';

CREATE TABLE upload_delivery_batches (
    batch_id text PRIMARY KEY CHECK (batch_id ~ '^[0-9a-f]{32}$'),
    operation_key text NOT NULL UNIQUE,
    agent_id bigint NOT NULL CHECK (agent_id > 0),
    request_hash text NOT NULL CHECK (length(request_hash)=64),
    manifest jsonb NOT NULL,
    source_unit jsonb NOT NULL,
    target_unit jsonb NOT NULL,
    storage_machine text NOT NULL,
    storage_directory text NOT NULL,
    provenance jsonb NOT NULL,
    acceptance jsonb,
    ready_at timestamptz,
    state text NOT NULL DEFAULT 'receiving' CHECK (state IN ('receiving','pending','accepted','hold')),
    reason text,
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    copy_proof jsonb,
    inbound_id bigint,
    outcome jsonb,
    protocol smallint NOT NULL DEFAULT 1,
    send_directory text,
    message jsonb,
    CHECK ((state='accepted') = (inbound_id IS NOT NULL AND outcome IS NOT NULL)),
    CHECK ((ready_at IS NULL) = (acceptance IS NULL)),
    CONSTRAINT upload_delivery_batches_protocol_check CHECK (
        protocol IN (1, 2)
        AND (protocol = 1 OR (send_directory IS NOT NULL AND message IS NOT NULL))
    )
);
CREATE INDEX upload_delivery_due ON upload_delivery_batches (next_attempt_at, batch_id) WHERE state='pending';
CREATE UNIQUE INDEX upload_delivery_send_directory
    ON upload_delivery_batches (agent_id, send_directory) WHERE send_directory IS NOT NULL;
CREATE TABLE upload_delivery_copies (
    batch_id text NOT NULL,
    unit_home text NOT NULL,
    agent_id bigint NOT NULL CHECK (agent_id > 0),
    request jsonb NOT NULL,
    manifest jsonb NOT NULL,
    storage_machine text NOT NULL,
    storage_directory text NOT NULL,
    ready_at timestamptz,
    PRIMARY KEY (batch_id, storage_machine, unit_home)
);
COMMENT ON TABLE upload_delivery_batches IS 'Retained source acceptance, physical receiving quota and original inbound outcome; no TTL or mutable target FK.';
COMMENT ON COLUMN upload_delivery_batches.protocol IS '1: the earlier multipart-upload layout, never copied by the current code. 2: a send of staged files with its frozen message and send directory.';
CREATE TABLE upload_staged_files (
    file_id text PRIMARY KEY CHECK (file_id ~ '^[0-9a-f]{32}$'),
    operation_key text NOT NULL UNIQUE,
    agent_id bigint NOT NULL CHECK (agent_id > 0),
    request_hash text NOT NULL CHECK (length(request_hash) = 64),
    name text NOT NULL,
    size bigint NOT NULL CHECK (size >= 0),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    content_type text NOT NULL,
    source_unit jsonb NOT NULL,
    storage_machine text NOT NULL,
    storage_directory text NOT NULL,
    state text NOT NULL DEFAULT 'receiving' CHECK (state IN ('receiving', 'ready', 'released')),
    batch_id text REFERENCES upload_delivery_batches (batch_id),
    created_at timestamptz NOT NULL DEFAULT now(),
    released_at timestamptz,
    CHECK ((state = 'released') = (released_at IS NOT NULL)),
    CHECK (state <> 'released' OR batch_id IS NOT NULL)
);
CREATE INDEX upload_staged_unsent ON upload_staged_files (created_at) WHERE batch_id IS NULL;
CREATE INDEX upload_staged_batch ON upload_staged_files (batch_id) WHERE batch_id IS NOT NULL;
COMMENT ON TABLE upload_staged_files IS 'Files a person picked for their next send: bytes staged on the gateway, taken by at most one live batch. An untaken row and its bytes are swept after the staged-file TTL; a taken one keeps its row as evidence after the accepted batch''s bytes are deleted.';
COMMENT ON TABLE upload_delivery_copies IS 'Retained immutable copy intent and physical-root reservation; MEIVA_HOME is target identity, not quota partition.';

-- Only new guarded drafts opt in; no guessed backfill of mutable birth history.
CREATE TABLE agent_creation_snapshots (
    creation_key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    agent_id BIGINT NOT NULL,
    machine TEXT NOT NULL,
    config_overlay JSONB,
    birth_config JSONB NOT NULL,
    launch_attempt_id UUID NOT NULL,
    prompt_inbound_id BIGINT,
    prompt_content TEXT,
    prompt_source TEXT,
    accepted_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

-- Reproducible read models; source checkpoint rows and blobs stay untouched.
CREATE TABLE IF NOT EXISTS run_timeline_segments (
    agent_id BIGINT NOT NULL,
    version INTEGER NOT NULL,
    session INTEGER NOT NULL CHECK (session >= 0),
    checkpoint_id TEXT NOT NULL,
    message_start INTEGER NOT NULL CHECK (message_start >= 0),
    message_end INTEGER NOT NULL CHECK (message_end >= message_start),
    local_start INTEGER NOT NULL CHECK (local_start IN (0, 1)),
    read_before TIMESTAMPTZ,
    read_after TIMESTAMPTZ,
    start_ts TIMESTAMPTZ,
    end_ts TIMESTAMPTZ,
    totals JSONB NOT NULL,
    PRIMARY KEY (agent_id, version, session),
    UNIQUE (agent_id, version, checkpoint_id)
);
CREATE INDEX IF NOT EXISTS run_timeline_segments_message_idx
    ON run_timeline_segments (agent_id, version, message_end);

CREATE TABLE IF NOT EXISTS run_timeline_message_facts (
    agent_id BIGINT NOT NULL,
    version INTEGER NOT NULL,
    session INTEGER NOT NULL,
    idx INTEGER NOT NULL CHECK (idx >= 0),
    start_ts TIMESTAMPTZ,
    end_ts TIMESTAMPTZ,
    request_ts TIMESTAMPTZ,
    before_totals JSONB NOT NULL,
    after_totals JSONB NOT NULL,
    PRIMARY KEY (agent_id, version, idx),
    FOREIGN KEY (agent_id, version, session)
        REFERENCES run_timeline_segments (agent_id, version, session) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS run_timeline_message_request_idx
    ON run_timeline_message_facts (agent_id, version, idx) WHERE request_ts IS NOT NULL;
CREATE INDEX IF NOT EXISTS run_timeline_message_start_idx
    ON run_timeline_message_facts (agent_id, version, start_ts, idx);
CREATE INDEX IF NOT EXISTS run_timeline_message_end_idx
    ON run_timeline_message_facts (agent_id, version, end_ts, idx);
CREATE INDEX IF NOT EXISTS understanding_nodes_span_end_idx
    ON understanding_nodes (agent_id, span_end);

CREATE TABLE IF NOT EXISTS run_timeline_blocks (
    agent_id BIGINT NOT NULL,
    version INTEGER NOT NULL,
    session INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    start_ts TIMESTAMPTZ NOT NULL,
    end_ts TIMESTAMPTZ NOT NULL,
    payload BYTEA NOT NULL,
    PRIMARY KEY (agent_id, version, session, ordinal),
    FOREIGN KEY (agent_id, version, session)
        REFERENCES run_timeline_segments (agent_id, version, session) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS run_timeline_blocks_start_idx
    ON run_timeline_blocks (agent_id, version, start_ts);
CREATE INDEX IF NOT EXISTS run_timeline_blocks_end_idx
    ON run_timeline_blocks (agent_id, version, end_ts);

DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, DELETE ON run_timeline_segments,
            run_timeline_message_facts, run_timeline_blocks TO meiva_runner;
    END IF;
END $$;


-- ─────────────── notification_events ───────────────
-- The notification spine's delivery log: one row per system push, staged in the
-- transaction of the write that caused it (an Ask, a delivery to the user, a
-- cursor move). A push is an `alert`, a silent `replace` or a `retract` of the
-- on-screen notification named by `tag`. Rows are never answered or resolved;
-- the delivery log is the history, the client keeps one notification per tag.
-- Every transport renders from these rows and the matching live `notification`
-- event, so no client derives its own trigger.
CREATE TABLE IF NOT EXISTS notification_events (
    id              BIGSERIAL PRIMARY KEY,
    category        TEXT NOT NULL,
    subject         TEXT NOT NULL,
    body            TEXT,
    href            TEXT,
    importance      TEXT NOT NULL CHECK (importance IN ('low', 'normal', 'high')),
    -- Producing agent, or 0 for a system-level notification.
    agent_id        BIGINT NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- When the live notification event was published; NULL means the delivery
    -- is still owed and the outbox sweep retries it.
    announced_at    TIMESTAMPTZ,
    action          TEXT NOT NULL DEFAULT 'alert'
        CHECK (action IN ('alert', 'replace', 'retract')),
    tag             TEXT NOT NULL DEFAULT ''
);

COMMENT ON COLUMN notification_events.announced_at IS
    'When the live notification event was published; NULL means the delivery is still owed and the outbox sweep retries it.';
COMMENT ON COLUMN notification_events.action IS
    'What a client does with the delivery: alert (raise it), replace (swap the content of the shown notification without a sound) or retract (take it away).';
COMMENT ON COLUMN notification_events.tag IS
    'Stable identity of the on-screen notification this delivery concerns: unread:<agent id> or question:<notice id>. Empty on rows written before tags existed.';

CREATE INDEX IF NOT EXISTS notification_events_created_idx
    ON notification_events (created_at DESC);

-- The outbox sweep: the oldest deliveries still owed a live event.
CREATE INDEX IF NOT EXISTS notification_events_pending_idx
    ON notification_events (created_at)
    WHERE announced_at IS NULL;

-- meiva_runner surface: the hosted runtime settles a turn and records the
-- delivery itself. Append-only apart from the one mark that says its live event
-- was published: `announced_at` is the only column the runner may update, and
-- DELETE stays out. Gated on the role's existence for the fresh-bootstrap path;
-- base/cluster/authority/groups.py::ensure_groups re-affirms it at birth.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT ON notification_events TO meiva_runner;
        GRANT UPDATE (announced_at) ON notification_events TO meiva_runner;
        GRANT USAGE, SELECT ON SEQUENCE notification_events_id_seq TO meiva_runner;
    END IF;
END $$;

-- ─────────────── signal_state ───────────────
-- The state of a condition, as opposed to the record of a check. One row per open
-- episode of `(source, subject, condition)`: a detector that sees the same thing
-- again touches the open row instead of appending another event, and a reconciler
-- closes it when the condition stops. This table only answers "is it still happening";
-- the reports themselves are in the event stream. Written through
-- `base/events/signals` (`open_or_touch` / `resolve`), which exists so the two
-- writes have one home; nothing else in the code base writes these rows.
CREATE TABLE IF NOT EXISTS signal_state (
    id              BIGSERIAL PRIMARY KEY,
    source          TEXT NOT NULL,
    subject         TEXT NOT NULL,
    condition       TEXT NOT NULL,
    severity        TEXT NOT NULL CHECK (severity IN ('info', 'warning', 'error')),
    opened_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- The newest report; a resolver judges staleness from here, never from `opened_at`.
    last_seen       TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- How many reports this episode absorbed.
    count           BIGINT NOT NULL DEFAULT 1,
    -- NULL means open. Closing is what makes the next report a new episode, not a touch.
    resolved_at     TIMESTAMPTZ,
    resolve_reason  TEXT,
    evidence_ref    TEXT,
    -- A human read it. An acknowledgement is not a close: the condition still stands.
    acked_by        BIGINT,
    acked_at        TIMESTAMPTZ
);

COMMENT ON TABLE signal_state IS
    'One row per open episode of a condition, touched while it persists and closed when it stops. The reports themselves are in the event stream; this table answers whether the condition is still true.';

COMMENT ON COLUMN signal_state.condition IS
    'Stable name of the condition within (source, subject). Unique among the open rows of that pair, so a repeated report touches this episode instead of adding another.';

COMMENT ON COLUMN signal_state.last_seen IS
    'The newest report; staleness is judged from here, never from opened_at.';

COMMENT ON COLUMN signal_state.resolved_at IS
    'NULL means open. A closed row is history: the next report of the same condition opens a new episode.';

COMMENT ON COLUMN signal_state.resolve_reason IS
    'Why the episode closed. Free text so a condition can name its own reason without a migration; the write path accepts base/events/signals/state.py:ResolveReason.';

COMMENT ON COLUMN signal_state.evidence_ref IS
    'What convinced the closer: a log line, an event id, a sample.';

COMMENT ON COLUMN signal_state.acked_by IS
    'Agent id that acknowledged the episode. An acknowledgement is not a close.';

-- One open episode per condition. Partial, because a resolved row must not block the
-- next episode of the same condition.
CREATE UNIQUE INDEX IF NOT EXISTS signal_state_open_key_idx
    ON signal_state (source, subject, condition)
    WHERE resolved_at IS NULL;

-- The reconciler's scan: the open episodes that have not reported in longest.
CREATE INDEX IF NOT EXISTS signal_state_open_last_seen_idx
    ON signal_state (last_seen)
    WHERE resolved_at IS NULL;

CREATE TABLE reply_suggestion_offers (
    id BIGSERIAL PRIMARY KEY,
    agent_id BIGINT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    context TEXT NOT NULL,
    suggestions JSONB NOT NULL CHECK (jsonb_typeof(suggestions)='array'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE reply_suggestion_feedback (
    id BIGSERIAL PRIMARY KEY,
    offer_id BIGINT NOT NULL REFERENCES reply_suggestion_offers(id) ON DELETE CASCADE,
    candidate TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('accepted','edited','rejected')),
    sent_text TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((outcome='rejected') = (sent_text IS NULL))
);

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'meiva_timeline_staging') THEN
        GRANT SELECT ON public.schema_migrations TO meiva_timeline_staging;
    END IF;
END $$;
INSERT INTO schema_migrations (name) VALUES ('20261130T064808_runtime-timeline-index');
INSERT INTO schema_migrations (name) VALUES ('20261130T064809_runtime-publication-reference');
INSERT INTO schema_migrations (name) VALUES ('20261130T064810_runtime-publication-reference-feed-index');
INSERT INTO schema_migrations (name) VALUES ('20261130T113100_runtime-usage-receipts');

-- The human user's attention, one row per change of what the web console shows them: the agent
-- they are looking at while the page is visible, focused and not idle, or NULL when they look at
-- no agent. A tab re-posts its current state as a heartbeat while it attends, so a stream whose
-- rows stop (a closed laptop) ends by itself. Rows are permanent history: switching, glancing and
-- late-night use are read back over days and weeks, and nothing expires them.
CREATE TABLE user_attention_events (
    id          BIGSERIAL PRIMARY KEY,
    client_id   TEXT NOT NULL CHECK (char_length(client_id) BETWEEN 1 AND 64),
    agent_id    BIGINT REFERENCES agents(id) ON DELETE CASCADE,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX user_attention_events_recorded_at_idx ON user_attention_events (recorded_at, id);

-- The user's own chat messages by time, for the attention summaries that set looking against
-- writing; the other inbound indexes are per agent or per pending status.
CREATE INDEX inbound_messages_user_chat_created_at_idx
    ON inbound_messages (created_at)
    WHERE kind = 'chat' AND source = 'user';
INSERT INTO schema_migrations (name) VALUES ('20261204T052113_runtime-event-timestamps');

CREATE TABLE public.runtime_harness_session_facts (
    agent_id BIGINT NOT NULL REFERENCES public.agents(id) ON DELETE CASCADE,
    harness TEXT NOT NULL,
    session_id TEXT NOT NULL,
    created_epoch INTEGER CHECK (created_epoch >= 0),
    blocked_epoch INTEGER CHECK (blocked_epoch >= 0),
    PRIMARY KEY (agent_id, harness, session_id),
    CHECK (created_epoch IS NOT NULL OR blocked_epoch IS NOT NULL)
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'meiva_runner') THEN
        GRANT SELECT, INSERT, UPDATE ON public.runtime_harness_session_facts TO meiva_runner;
    END IF;
END $$;

INSERT INTO schema_migrations (name) VALUES ('20261204T135300_runtime-harness-session-facts');
INSERT INTO schema_migrations (name) VALUES ('20261204T125900_runtime-record-usage-pending');
ALTER TABLE public.runtime_harness_session_facts ADD COLUMN released_at TIMESTAMPTZ;
INSERT INTO schema_migrations (name) VALUES ('20261204T143800_runtime-harness-resume-release');
