# meiva:link base/deploy/schema/docs/migrations.md

import re
from dataclasses import dataclass
from typing import LiteralString

from base.deploy.schema.migration_errors import MigrationLayoutError
from base.deploy.schema.migration_history import RESET_ANCHOR, RESET_INVENTORY
from base.deploy.schema.migration_layout import STEM_RE


@dataclass(frozen=True)
class ConcurrentIndex:
    schema: str
    name: str
    definition: str
    lock_timeout_ms: int


@dataclass(frozen=True)
class ForwardMigration:
    name: str
    dependencies: frozenset[str]
    sql_sha256: str
    compatible_release: str | None
    verify: LiteralString
    index: ConcurrentIndex | None = None


EXTERNAL_FORK_BIRTH = "20261128T155000_external-fork-birth"

RUNTIME_TRANSFER_MARKER = "20261129T221252_runtime-transfer-fence"
RUNTIME_WRITE_LEASE_MARKER = "20261129T221343_runtime-write-lease"
EXTERNAL_PREPARATION_MARKER = "20261130T012445_external-preparation"

_RUNTIME_RECORD_BINDINGS_CONTRACT: LiteralString = """
WITH columns(relation, expected) AS (
    VALUES
        ('public.runtime_record_bindings', ARRAY[
            'binding_id:uuid!', 'agent_id:bigint!', 'epoch:integer!', 'session_id:text',
            'harness:text!', 'machine:text!', 'placement_revision:bigint!',
            'process_generation:bigint!', 'state:text!', 'clone_floor_ref:text',
            'interest:boolean!', 'next_check_at:timestamp with time zone!', 'revision:bigint!'
        ]),
        ('public.runtime_source_watermarks', ARRAY[
            'binding_id:uuid!', 'source_kind:text!', 'source_identity:text!', 'locator:text!',
            'record_revision:text!', 'epoch_start:bigint!', 'legacy_settled_cut:bigint!',
            'handoff_end:bigint!', 'range_end:bigint', 'start_anchor_digest:text!',
            'handoff_anchor_digest:text!', 'end_anchor_digest:text',
            'complete_position:bigint!', 'ordinal:bigint!', 'anchor_digest:text!',
            'pending_refs:text[]!', 'settled_keys:text[]!', 'seal_id:uuid', 'observation:text'
        ]),
        ('public.runtime_source_seals', ARRAY[
            'binding_id:uuid!', 'source_kind:text!', 'seal_id:uuid!', 'batch_digest:text!'
        ]),
        ('public.runtime_source_facts', ARRAY[
            'binding_id:uuid!', 'source_kind:text!', 'fact_key:text!',
            'content_digest:text!', 'source_offset:bigint!'
        ]),
        ('public.runtime_record_refresh_intents', ARRAY[
            'binding_id:uuid!', 'source_kind:text!', 'source_key:text!'
        ])
), indexes(index_name, definition) AS (
    VALUES
        ('runtime_record_bindings_pkey',
         'CREATE UNIQUE INDEX runtime_record_bindings_pkey ON public.runtime_record_bindings USING btree (binding_id)'),
        ('runtime_record_bindings_active_idx',
         'CREATE UNIQUE INDEX runtime_record_bindings_active_idx ON public.runtime_record_bindings USING btree (agent_id, epoch) '
         'WHERE (state = ANY (ARRAY[''launch_pending''::text, ''active''::text]))'),
        ('runtime_record_bindings_interest_idx',
         'CREATE INDEX runtime_record_bindings_interest_idx ON public.runtime_record_bindings '
         'USING btree (machine, interest, next_check_at, binding_id)'),
        ('runtime_source_watermarks_identity_idx',
         'CREATE INDEX runtime_source_watermarks_identity_idx ON public.runtime_source_watermarks '
         'USING btree (source_identity, record_revision)'),
        ('runtime_source_watermarks_pkey',
         'CREATE UNIQUE INDEX runtime_source_watermarks_pkey ON public.runtime_source_watermarks '
         'USING btree (binding_id, source_kind)'),
        ('runtime_source_seals_pkey',
         'CREATE UNIQUE INDEX runtime_source_seals_pkey ON public.runtime_source_seals '
         'USING btree (binding_id, source_kind, seal_id)'),
        ('runtime_source_facts_pkey',
         'CREATE UNIQUE INDEX runtime_source_facts_pkey ON public.runtime_source_facts '
         'USING btree (binding_id, source_kind, fact_key)'),
        ('runtime_record_refresh_intents_pkey',
         'CREATE UNIQUE INDEX runtime_record_refresh_intents_pkey ON public.runtime_record_refresh_intents '
         'USING btree (binding_id, source_kind, source_key)')
)
SELECT NOT EXISTS (
    SELECT FROM columns c
    WHERE NOT c.expected <@ ARRAY(
        SELECT a.attname || ':' || pg_catalog.format_type(a.atttypid, a.atttypmod)
               || CASE WHEN a.attnotnull THEN '!' ELSE '' END
        FROM pg_catalog.pg_attribute a
        JOIN pg_catalog.pg_class t ON t.oid = a.attrelid
        WHERE t.oid = pg_catalog.to_regclass(c.relation) AND t.relkind = 'r'
            AND a.attnum > 0 AND NOT a.attisdropped
    )
) AND NOT EXISTS (
    SELECT FROM indexes x
    WHERE NOT EXISTS (
        SELECT FROM pg_catalog.pg_index i
        WHERE i.indexrelid = pg_catalog.to_regclass('public.' || x.index_name)
            AND i.indisvalid AND pg_catalog.pg_get_indexdef(i.indexrelid) = x.definition
    )
)
"""

RUNTIME_STREAM_ADMISSION = "20261204T115350_runtime-stream-admission"
RUNTIME_TIMELINE_INDEX = "20261130T064808_runtime-timeline-index"
RUNTIME_RECORD_USAGE_PENDING = "20261204T125900_runtime-record-usage-pending"
RUNTIME_PUBLICATION_REFERENCE = "20261130T064809_runtime-publication-reference"
RUNTIME_PUBLICATION_FEED_INDEX = "20261130T064810_runtime-publication-reference-feed-index"

# meiva:link base/deploy/schema/docs/migrations.md
_RUNTIME_TIMELINE_CONTRACT: LiteralString = """
WITH objects AS (
    SELECT oid, relname, relrowsecurity FROM pg_class
    WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'
      AND relname IN ('agent_runtime_streams', 'agent_runtime_events',
                      'agent_runtime_legacy_aliases', 'agent_runtime_import_proofs',
                      'agent_runtime_effect_cursors', 'agent_runtime_effects')
), definition AS (
    SELECT o.relname, 0 AS part, o.relrowsecurity::text AS value FROM objects o
    UNION ALL
    SELECT o.relname, 1, a.attname || ':' || format_type(a.atttypid, a.atttypmod)
           || ':' || a.attnotnull || ':' || COALESCE(pg_get_expr(d.adbin, d.adrelid), '')
    FROM objects o JOIN pg_attribute a ON a.attrelid = o.oid
    LEFT JOIN pg_attrdef d ON d.adrelid = o.oid AND d.adnum = a.attnum
    WHERE a.attnum > 0 AND NOT a.attisdropped
      AND NOT (o.relname = 'agent_runtime_streams' AND a.attname = 'native_history_checkpoint_id')
      AND NOT (o.relname = 'agent_runtime_events' AND a.attname = 'record_body_unavailable'
               AND a.atttypid = 'boolean'::regtype AND a.attnotnull
               AND pg_get_expr(d.adbin, d.adrelid) = 'false')
    UNION ALL
    SELECT o.relname, 2, pg_get_constraintdef(c.oid)
    FROM objects o JOIN pg_constraint c ON c.conrelid = o.oid
    UNION ALL
    SELECT o.relname, 3, pg_get_indexdef(i.indexrelid) || ':' || i.indisvalid
    FROM objects o JOIN pg_index i ON i.indrelid = o.oid
    UNION ALL
    SELECT o.relname, 4, p.polname || ':' || p.polcmd::text || ':'
           || pg_get_expr(p.polqual, p.polrelid) || ':'
           || COALESCE(pg_get_expr(p.polwithcheck, p.polrelid), '')
    FROM objects o JOIN pg_policy p ON p.polrelid = o.oid
)
SELECT encode(sha256(convert_to(
    string_agg(relname || ':' || part || ':' || value, E'\n' ORDER BY relname, part, value COLLATE "C"),
    'UTF8'
)), 'hex') IN (
    'fdde388202b3b2f28ca5e61f7b8f2a7f113e6d098f5d1da7d8908133256e4e60',
    '098f329b76538db1a0c92ff036a0ae61c3f2d149410a481ef30bb49f883f8e5f'
)
FROM definition
"""
_RUNTIME_PUBLICATION_CONTRACT: LiteralString = """
SELECT EXISTS (
        SELECT FROM pg_attribute
        WHERE attrelid='public.agent_publications'::regclass
          AND attname='runtime_source_key' AND atttypid='bytea'::regtype
          AND NOT attnotnull AND NOT atthasdef AND NOT attisdropped
    ) AND EXISTS (
        SELECT FROM pg_constraint
        WHERE conrelid='public.agent_publications'::regclass
          AND conname='agent_publications_runtime_source_check' AND contype='c'
          AND encode(sha256(convert_to(replace(pg_get_constraintdef(oid), ' NOT VALID', ''), 'UTF8')), 'hex')
              = '6bb1c36c2c8d6c8016b94c0b267d5f28179bb8481b1261176ce71e4593e7cd2c'
    )
"""

HARNESS_AUTH_RETIREMENT = "20261130T042900_harness-auth-retirement"

RUNTIME_USAGE_RECEIPTS = "20261130T113100_runtime-usage-receipts"

RETIRE_LIFECYCLE_INTERVAL_TRIGGER = "20261201T000001_retire-lifecycle-interval-trigger"
AGENT_STATUS_NORMALIZATION = "20261201T000000_agent-status-normalization"
RETIRE_LEGACY_AGENT_SETTINGS = "20261201T010000_retire-legacy-agent-settings"

FORWARD_MIGRATIONS: tuple[ForwardMigration, ...] = (
    ForwardMigration(
        name="20261211T110358_runtime-source-facts-offset-index",
        dependencies=frozenset({"20261129T225515_runtime-record-bindings"}),
        sql_sha256="ef2e44e0f3cda321686db016f308af2a2f60f5c3141611722e8dcafb8cdbb730",
        compatible_release="4f2fd332a6360894e98c04d1fc51a8cdf79e1ce2",
        verify="SELECT to_regclass('public.runtime_source_facts') IS NOT NULL",
        index=ConcurrentIndex(
            schema="public",
            name="runtime_source_facts_binding_offset_idx",
            definition="CREATE INDEX runtime_source_facts_binding_offset_idx ON public.runtime_source_facts USING btree (binding_id, source_offset)",
            lock_timeout_ms=500,
        ),
    ),
    ForwardMigration(
        name="20261210T224342_notification-outbox-pending-index",
        dependencies=frozenset({RESET_ANCHOR}),
        sql_sha256="78d53a9e94d1dc1529c6166d9df6e9e25b0da5123f0c2646cc7accacdd12c06b",
        compatible_release="db2f5027c382b767b64f2cc67cefd03342f0e143",
        verify="SELECT to_regclass('public.notification_events') IS NOT NULL",
        index=ConcurrentIndex(
            schema="public",
            name="notification_events_pending_id_idx",
            definition="CREATE INDEX notification_events_pending_id_idx ON public.notification_events USING btree (id) WHERE (announced_at IS NULL)",
            lock_timeout_ms=500,
        ),
    ),
    ForwardMigration(
        name="20261204T135300_runtime-harness-session-facts",
        dependencies=frozenset(
            {RUNTIME_WRITE_LEASE_MARKER, "20261125T062000_agent-harness-epochs"}
        ),
        sql_sha256="30628ecef4e43a4c2fe22e1c9576d82ba37e58b82698b59675658f326d3861a0",
        compatible_release="1857ff97e1c952477e7422ffc4c33d276b4f38a6",
        verify="""
            SELECT EXISTS (
                SELECT FROM pg_constraint
                WHERE conrelid = to_regclass('public.runtime_harness_session_facts')
                  AND contype = 'p'
                  AND pg_get_constraintdef(oid) = 'PRIMARY KEY (agent_id, harness, session_id)'
            ) AND EXISTS (
                SELECT FROM pg_index
                WHERE indrelid = to_regclass('public.runtime_harness_session_facts')
                  AND indisprimary AND indisvalid
            ) AND (
                SELECT array_agg(attname || ':' || format_type(atttypid, atttypmod) ||
                                 CASE WHEN attnotnull THEN '!' ELSE '' END ORDER BY attnum)
                FROM pg_attribute
                WHERE attrelid = to_regclass('public.runtime_harness_session_facts')
                  AND attnum > 0 AND NOT attisdropped
                  AND attname <> 'released_at'
            ) IS NOT DISTINCT FROM ARRAY[
                'agent_id:bigint!', 'harness:text!', 'session_id:text!',
                'created_epoch:integer', 'blocked_epoch:integer'
            ]
        """,
    ),
    ForwardMigration(
        name="20261204T143800_runtime-harness-resume-release",
        dependencies=frozenset({"20261204T135300_runtime-harness-session-facts"}),
        sql_sha256="35da92095f509778a0a4a4da8027af3e106345f2385f5a6518a4cbc1f55840e1",
        compatible_release="1857ff97e1c952477e7422ffc4c33d276b4f38a6",
        verify="""
            SELECT EXISTS (
                SELECT FROM pg_attribute
                WHERE attrelid = to_regclass('public.runtime_harness_session_facts')
                  AND attname = 'released_at' AND atttypid = 'timestamptz'::regtype
                  AND NOT attnotnull AND NOT atthasdef AND NOT attisdropped
            )
        """,
    ),
    ForwardMigration(
        name="20261204T125900_runtime-record-usage-pending",
        dependencies=frozenset({RUNTIME_USAGE_RECEIPTS, "20261129T225515_runtime-record-bindings"}),
        sql_sha256="28bb92999490628576d35d696f5ae25def1a26724d5859a3fae5592e26ea725b",
        compatible_release="1857ff97e1c952477e7422ffc4c33d276b4f38a6",
        verify="""
            SELECT EXISTS (
                SELECT FROM pg_constraint
                WHERE conrelid = to_regclass('public.runtime_record_usage_pending')
                  AND contype = 'p'
                  AND pg_get_constraintdef(oid) = 'PRIMARY KEY (binding_id, seal_id)'
            ) AND EXISTS (
                SELECT FROM pg_index
                WHERE indrelid = to_regclass('public.runtime_record_usage_pending')
                  AND indisprimary AND indisvalid
            ) AND (
                SELECT array_agg(attname || ':' || format_type(atttypid, atttypmod) ||
                                 CASE WHEN attnotnull THEN '!' ELSE '' END ORDER BY attnum)
                FROM pg_attribute
                WHERE attrelid = to_regclass('public.runtime_record_usage_pending')
                  AND attnum > 0 AND NOT attisdropped
            ) IS NOT DISTINCT FROM ARRAY[
                'binding_id:uuid!', 'seal_id:uuid!', 'cut_position:bigint!',
                'fact_keys:text[]!', 'fact_offsets:bigint[]!', 'fact_digests:text[]!'
            ]
        """,
    ),
    ForwardMigration(
        name="20261201T000001_retire-lifecycle-interval-trigger",
        dependencies=frozenset(),
        sql_sha256="6e1785179519e557ce26c671a90c9a932e3272c3fc3e9fb9f7bb8fbd8eeff7d2",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify="""
            SELECT to_regprocedure('public.record_agent_lifecycle_interval()') IS NULL
                AND NOT EXISTS (
                    SELECT FROM pg_trigger
                    WHERE tgrelid = 'public.agents_meta'::regclass
                        AND tgname = 'agents_meta_lifecycle_interval'
                )
        """,
    ),
    ForwardMigration(
        name="20261201T010000_retire-legacy-agent-settings",
        dependencies=frozenset({AGENT_STATUS_NORMALIZATION}),
        sql_sha256="0e5f156fc30523badb7722fd36998320593583f5e821b5ae8bfa0e0ae53c95b9",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify="""
            SELECT CASE WHEN EXISTS (
                SELECT FROM pg_attribute
                WHERE attrelid = 'public.agents_meta'::regclass
                  AND attname = 'termination_source' AND NOT attisdropped
            ) THEN NOT EXISTS (
                SELECT FROM public.agents_meta AS m
                WHERE to_jsonb(m)->>'termination_source' IS NOT NULL
            ) ELSE TRUE END
        """,
    ),
    ForwardMigration(
        name="20261201T000000_agent-status-normalization",
        dependencies=frozenset(
            {"20261130T043400_agent-display-to-user", RETIRE_LIFECYCLE_INTERVAL_TRIGGER}
        ),
        sql_sha256="e9d37c2be2e64081d222d543b5c1171bb0059ee78cc989d66198834e7c589dc1",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify="SELECT NOT EXISTS (SELECT FROM public.agents_meta WHERE status = 'terminated')",
    ),
    ForwardMigration(
        name="20261130T113100_runtime-usage-receipts",
        dependencies=frozenset({RUNTIME_TIMELINE_INDEX}),
        sql_sha256="f1596a95d07de15d72dc6d790331f95d8c54ac47de3f24f4b1a6405421966541",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify="""
            SELECT
                (SELECT array_agg(attname || ':' || format_type(atttypid, atttypmod)
                                  ORDER BY attnum)
                 FROM pg_attribute
                 WHERE attrelid = to_regclass('public.agent_runtime_usage_receipts')
                   AND attnum > 0 AND NOT attisdropped)
                = ARRAY['receipt_id:uuid', 'agent_id:bigint', 'epoch:integer', 'harness:text',
                        'session_id:text', 'generation:text', 'turn_id:text',
                        'business_key:character varying(512)', 'model:text', 'status:text',
                        'payload:bytea', 'native_checkpoint_id:character varying(128)',
                        'record_key:text', 'pricing:text', 'record_start:bigint',
                        'binding_id:uuid', 'seal_id:uuid']
                AND EXISTS (
                    SELECT FROM pg_constraint
                    WHERE conrelid = to_regclass('public.agent_runtime_usage_receipts')
                      AND contype = 'u'
                      AND pg_get_constraintdef(oid) = 'UNIQUE (agent_id, business_key)'
                )
                AND EXISTS (
                    SELECT FROM pg_index
                    WHERE indexrelid = to_regclass('public.agent_runtime_usage_unsealed')
                      AND indisvalid
                )
                AND EXISTS (
                    SELECT FROM pg_trigger
                    WHERE tgrelid = to_regclass('public.agent_runtime_usage_receipts')
                      AND tgname = 'runtime_usage_receipt_guard' AND tgenabled = 'O'
                )
        """,
    ),
    ForwardMigration(
        name="20261130T064808_runtime-timeline-index",
        dependencies=frozenset({"20261129T225515_runtime-record-bindings"}),
        sql_sha256="4cf71286c4dc079c9cf150966537496d15aeb9927f57ed739c3ee8ede1bdee36",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify=_RUNTIME_TIMELINE_CONTRACT,
    ),
    ForwardMigration(
        name="20261130T064809_runtime-publication-reference",
        dependencies=frozenset({RUNTIME_TIMELINE_INDEX}),
        sql_sha256="c8dd9fcb3002a6a68ef43fed4230f8528d9bbdb65e16f1e208bae3884cf1bdff",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify=_RUNTIME_PUBLICATION_CONTRACT,
    ),
    ForwardMigration(
        name="20261130T064810_runtime-publication-reference-feed-index",
        dependencies=frozenset({RUNTIME_PUBLICATION_REFERENCE}),
        sql_sha256="05cc23911f803092d72f4298019e3f18d736421e27bcd9c0d84289dc1e2efdd2",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify=_RUNTIME_PUBLICATION_CONTRACT,
        index=ConcurrentIndex(
            schema="public",
            name="agent_publications_visible_by_agent",
            definition="CREATE INDEX agent_publications_visible_by_agent ON public.agent_publications USING btree (agent_id, id) WHERE ((content IS NOT NULL) OR (runtime_source_key IS NOT NULL))",
            lock_timeout_ms=500,
        ),
    ),
    ForwardMigration(
        name="20261130T042900_harness-auth-retirement",
        dependencies=frozenset({RESET_ANCHOR}),
        sql_sha256="b8b7467247bbf935799958ad65ae027df5d6819603e00e33072fa846fe274fe1",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify="""
            SELECT EXISTS (
                SELECT 1 FROM pg_attribute
                WHERE attrelid = 'public.agents_meta'::regclass
                  AND attname = 'harness_auth_retirement' AND atttypid = 'jsonb'::regtype
                  AND NOT attnotnull AND NOT atthasdef AND NOT attisdropped
            )
        """,
    ),
    ForwardMigration(
        name="20261130T043400_agent-display-to-user",
        dependencies=frozenset({RESET_ANCHOR}),
        sql_sha256="ccaa34776a2b48278f35c605703ed09589ef3f576f79b733052185ad7a23b427",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify="""
            SELECT EXISTS (
                SELECT 1 FROM pg_attribute a JOIN pg_attrdef d
                    ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                WHERE a.attrelid = 'public.agents_meta'::regclass
                    AND a.attname = 'display_to_user' AND a.attnotnull AND NOT a.attisdropped
                    AND a.atttypid = 'boolean'::regtype
                    AND pg_get_expr(d.adbin, d.adrelid) = 'true'
            )
        """,
    ),
    ForwardMigration(
        name="20261129T221252_runtime-transfer-fence",
        dependencies=frozenset({RESET_ANCHOR}),
        sql_sha256="e1b18402003b9bd2a716c36940a26986a143d3c57787bca80739850ce5e4ec87",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify=(
            "SELECT to_regclass('public.runtime_transfer_results') IS NOT NULL "
            "AND to_regclass('public.runtime_transfer_one_prepared') IS NOT NULL "
            "AND to_regclass('public.runtime_transfer_one_claim') IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.agents_meta'::regclass "
            "AND attname = 'transfer_revision' AND atttypid = 'int8'::regtype AND attnotnull) "
            "AND EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.agents_meta'::regclass "
            "AND attname = 'workspace_generation' AND atttypid = 'text'::regtype) "
            "AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.agents_meta'::regclass "
            "AND tgname = 'guard_runtime_transfer_placement' AND tgenabled = 'O')"
        ),
    ),
    ForwardMigration(
        name="20261129T221343_runtime-write-lease",
        dependencies=frozenset(),
        sql_sha256="dcfb06dac5e909e557aa1786f116d9ed2f7ce2c6fbcd3b8c61915d8771e29fe3",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify="""
            SELECT EXISTS (
                SELECT 1 FROM pg_attribute
                WHERE attrelid = 'public.agents_meta'::regclass AND attname = 'write_lease_id'
                  AND atttypid = 'uuid'::regtype AND NOT attnotnull AND NOT atthasdef
                  AND NOT attisdropped
            ) AND EXISTS (
                SELECT 1 FROM pg_attribute
                WHERE attrelid = 'public.agents_meta'::regclass
                  AND attname = 'runtime_activation_version'
                  AND atttypid = 'integer'::regtype AND NOT attnotnull AND NOT atthasdef
                  AND NOT attisdropped
            ) AND EXISTS (
                SELECT 1 FROM pg_trigger
                WHERE tgrelid = 'public.agents_meta'::regclass
                  AND tgname = 'agents_meta_clear_invalid_runtime_write_lease'
                  AND tgfoid = 'public.clear_invalid_runtime_write_lease()'::regprocedure
                  AND tgenabled = 'O' AND NOT tgisinternal
            )
        """,
    ),
    ForwardMigration(
        name="20261128T155000_external-fork-birth",
        dependencies=frozenset({RESET_ANCHOR}),
        sql_sha256="3e71fe1cd68227d4a00dbaf493e49a91b34def42b3657ef61cdbb9543dc59ec8",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify="""
        SELECT
            (SELECT array_agg(attname::text || ':' || atttypid::regtype::text ORDER BY attname)
             FROM pg_attribute
             WHERE attrelid = 'public.agents_meta'::regclass AND attnum > 0
               AND NOT attisdropped AND NOT attnotnull AND NOT atthasdef
               AND attname IN ('fork_source_kind', 'fork_source_harness', 'fork_source_machine',
                               'fork_source_locator', 'fork_clone_op_id'))
                = ARRAY['fork_clone_op_id:uuid', 'fork_source_harness:text',
                        'fork_source_kind:text', 'fork_source_locator:text',
                        'fork_source_machine:text']
            AND EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'public.agents_meta'::regclass AND convalidated
                  AND conname = 'agents_meta_fork_source_check'
                  AND contype = 'c'
                  AND encode(sha256(convert_to(pg_get_constraintdef(oid), 'UTF8')), 'hex')
                    = '12f5ea2fee7b04c4070264507dca0bd5ceacb22816d55acf48450953b22815fb'
            )
            AND EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'public.agents_meta'::regclass AND convalidated
                  AND conname = 'agents_meta_fork_clone_op_id_key'
                  AND pg_get_constraintdef(oid) = 'UNIQUE (fork_clone_op_id)'
            )
            AND NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'public.agents_meta'::regclass
                  AND conname = 'agents_meta_fork_pair_check'
            )
        """,
    ),
    ForwardMigration(
        name="20261129T225515_runtime-record-bindings",
        dependencies=frozenset({"20261125T062000_agent-harness-epochs"}),
        sql_sha256="165e6551a85d7fce8dcd8f8324a15ba3e2293dd785e9de92eb02aa03f9e2837b",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify=_RUNTIME_RECORD_BINDINGS_CONTRACT,
    ),
    ForwardMigration(
        name="20261130T012445_external-preparation",
        dependencies=frozenset(
            {"20261125T062000_agent-harness-epochs", RUNTIME_WRITE_LEASE_MARKER}
        ),
        sql_sha256="ba9e4fe49b9f6e31042beb84576615b3ab717d3cbc372d58b831f4299294cded",
        compatible_release="8ff7f242b82ac8ff172a3026a637f1d13b2463af",
        verify="""
            SELECT
                (SELECT array_agg(attname || ':' || format_type(atttypid, atttypmod)
                                  ORDER BY attname)
                 FROM pg_attribute
                 WHERE attrelid = to_regclass('public.runtime_external_preparation')
                   AND attnum > 0 AND attnotnull AND NOT attisdropped)
                    = ARRAY['agent_id:bigint', 'document:jsonb', 'epoch:integer', 'record_key:text']
                AND EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conrelid = to_regclass('public.runtime_external_preparation')
                      AND contype = 'p'
                      AND pg_get_constraintdef(oid) = 'PRIMARY KEY (agent_id, epoch, record_key)'
                )
        """,
    ),
)


def forward_by_name(manifest: tuple[ForwardMigration, ...]) -> dict[str, ForwardMigration]:
    markers: dict[str, ForwardMigration] = {}
    for entry in manifest:
        if not re.fullmatch(STEM_RE, entry.name) or entry.name in markers:
            raise MigrationLayoutError(f"Invalid or duplicate forward marker: {entry.name}")
        if not re.fullmatch(r"[0-9a-f]{64}", entry.sql_sha256):
            raise MigrationLayoutError(f"Invalid SQL digest for {entry.name}")
        if entry.compatible_release is not None and not re.fullmatch(
            r"[0-9a-f]{40}", entry.compatible_release
        ):
            raise MigrationLayoutError(f"Invalid compatible release for {entry.name}")
        if entry.name in RESET_INVENTORY or entry.name == RESET_ANCHOR:
            raise MigrationLayoutError(f"Reset history cannot contain forward marker {entry.name}")
        if entry.name in entry.dependencies:
            raise MigrationLayoutError(f"Forward marker {entry.name} cannot depend on itself")
        if entry.index is not None and entry.index.lock_timeout_ms <= 0:
            raise MigrationLayoutError(f"Index lock timeout must be positive for {entry.name}")
        markers[entry.name] = entry
    return markers
