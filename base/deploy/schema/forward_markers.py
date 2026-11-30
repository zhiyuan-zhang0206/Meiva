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

FORWARD_MIGRATIONS: tuple[ForwardMigration, ...] = (
    ForwardMigration(
        name="20261129T221252_runtime-transfer-fence",
        dependencies=frozenset({RESET_ANCHOR}),
        sql_sha256="e1b18402003b9bd2a716c36940a26986a143d3c57787bca80739850ce5e4ec87",
        compatible_release=None,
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
        compatible_release=None,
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
        compatible_release=None,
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
