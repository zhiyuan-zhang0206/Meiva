# meiva:note
# Group convergence is idempotent, does not change LOGIN, covers future tables and fails a VACUUM skip instead of reporting successful maintenance.
# meiva:link base/cluster/authority/docs/group-grants.md
from __future__ import annotations

from typing import LiteralString

from psycopg import sql
from psycopg.errors import Diagnostic

from base.cluster.authority.catalog import (
    Conn,
    group_members,
    memberships,
    require_admin,
    role_facts,
)
from base.cluster.authority.checks import check_group_facts
from base.host.db_authority.model import AuthorityRefusedError, CatalogRefusedError, Groups

CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")


GATEWAY_APPEND_ONLY_TABLES = ("audit_events", "llm_usage_ledger")

# meiva:link base/cluster/authority/docs/group-grants.md
GATEWAY_LEDGER_PRICE_COLUMNS = "cost_usd, price_snapshot, price_source"


_RUNNER_TABLE_GRANTS: tuple[tuple[LiteralString, tuple[str, ...]], ...] = (
    ("SELECT, UPDATE", ("inbound_messages", "agents_meta")),
    ("INSERT", ("agent_publications",)),
    ("INSERT, UPDATE", ("upload_delivery_copies",)),
    ("INSERT", ("inbound_messages",)),
    ("INSERT, UPDATE, SELECT", ("machine_units",)),
    ("INSERT, UPDATE", ("machines",)),
    ("INSERT, UPDATE, DELETE", ("api_idempotency",)),
    ("SELECT, INSERT, UPDATE, DELETE", ("understanding_nodes",)),
    (
        "SELECT, INSERT, DELETE",
        ("run_timeline_segments", "run_timeline_message_facts", "run_timeline_blocks"),
    ),
    ("SELECT, INSERT, UPDATE", ("understanding_chunk_jobs",)),
    ("INSERT", ("understanding_chunk_calls",)),
    ("SELECT, INSERT, UPDATE, DELETE", ("understanding_group_state",)),
    ("INSERT", ("understanding_group_calls",)),
    ("SELECT, UPDATE", ("understanding_rebuilds",)),
    ("INSERT, UPDATE, DELETE", ("agent_shell_ttls",)),
    ("SELECT, INSERT", ("agent_shell_ttl_renewals",)),
    ("SELECT, INSERT", ("heartbeat_pause_log",)),
    ("SELECT, INSERT, UPDATE", ("agent_harness_epochs",)),
    ("SELECT, INSERT", ("notification_events",)),
    ("SELECT, INSERT", ("audit_events",)),
    ("SELECT, INSERT", ("llm_usage_ledger",)),
    ("SELECT, INSERT, UPDATE", ("plugin_stats",)),
    ("SELECT, INSERT, UPDATE", ("agent_lifecycle_intervals",)),
    ("SELECT, UPDATE", ("schedules",)),
    ("SELECT, INSERT, UPDATE", ("schedule_runs",)),
    ("SELECT, DELETE", ("schedule_sync_requests",)),
    ("SELECT, INSERT", ("schedule_fire_log",)),
    ("ALL", CHECKPOINT_TABLES),
)


def group_violations(conn: Conn, groups: Groups) -> list[str]:
    names = (groups.gateway, groups.runner)
    return check_group_facts(names, role_facts(conn, names), memberships(conn, names))


def _create_missing(conn: Conn, groups: Groups) -> None:
    existing = role_facts(conn, (groups.gateway, groups.runner))
    for name in (groups.gateway, groups.runner):
        if name not in existing:
            conn.execute(
                sql.SQL(
                    "CREATE ROLE {} NOLOGIN NOSUPERUSER INHERIT NOCREATEDB NOCREATEROLE"
                    " NOREPLICATION NOBYPASSRLS"
                ).format(sql.Identifier(name))
            )


def _grant(conn: Conn, template: LiteralString, *identifiers: str) -> None:
    conn.execute(sql.SQL(template).format(*(sql.Identifier(name) for name in identifiers)))


def _grant_common(conn: Conn, database: str, groups: Groups) -> None:
    for group in (groups.gateway, groups.runner):
        _grant(conn, "GRANT CONNECT ON DATABASE {} TO {}", database, group)
        _grant(conn, "GRANT USAGE ON SCHEMA public TO {}", group)
    _grant(conn, "REVOKE CONNECT ON DATABASE {} FROM PUBLIC", database)


def _grant_gateway(conn: Conn, owner: str, gateway: str) -> None:
    _grant(
        conn, "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}", gateway
    )
    _grant(conn, "GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {}", gateway)
    _grant(conn, "GRANT EXECUTE ON ALL ROUTINES IN SCHEMA public TO {}", gateway)
    for table in CHECKPOINT_TABLES:
        _grant(conn, "GRANT MAINTAIN ON {} TO {}", table, gateway)
    for table in GATEWAY_APPEND_ONLY_TABLES:
        _grant(conn, "REVOKE UPDATE, DELETE ON {} FROM {}", table, gateway)
    _grant(
        conn,
        f"GRANT UPDATE ({GATEWAY_LEDGER_PRICE_COLUMNS}) ON {{}} TO {{}}",
        "llm_usage_ledger",
        gateway,
    )
    if _timeline_exists(conn):
        _grant(conn, "REVOKE UPDATE, DELETE ON {} FROM {}", "agent_runtime_streams", gateway)
        _grant(conn, "REVOKE INSERT, UPDATE, DELETE ON {} FROM {}", "agent_runtime_events", gateway)
        for table in (
            "agent_runtime_legacy_aliases",
            "agent_runtime_import_proofs",
            "agent_runtime_effect_cursors",
            "agent_runtime_effects",
        ):
            _grant(conn, "REVOKE ALL ON {} FROM {}", table, gateway)
        _grant(conn, "GRANT SELECT ON {} TO {}", "agent_runtime_effects", gateway)
    if _usage_receipts_exist(conn):
        _grant(conn, "REVOKE ALL ON {} FROM {}", "agent_runtime_usage_receipts", gateway)
    if _input_locations_exist(conn):
        _grant(
            conn,
            "REVOKE INSERT, UPDATE, DELETE ON {} FROM {}",
            "runtime_record_input_bindings",
            gateway,
        )
    default = "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT "
    _grant(conn, default + "SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}", owner, gateway)
    _grant(conn, default + "USAGE, SELECT, UPDATE ON SEQUENCES TO {}", owner, gateway)
    _grant(conn, default + "EXECUTE ON ROUTINES TO {}", owner, gateway)


def _grant_runtime_tables(conn: Conn, runner: str) -> None:
    if conn.execute(
        "SELECT to_regclass('public.runtime_harness_session_facts') IS NOT NULL"
    ).fetchone() == (True,):
        _grant(
            conn,
            "GRANT SELECT, INSERT, UPDATE ON {} TO {}",
            "runtime_harness_session_facts",
            runner,
        )

    if conn.execute(
        "SELECT to_regclass('public.runtime_record_usage_pending') IS NOT NULL"
    ).fetchone() == (True,):
        _grant(
            conn, "GRANT SELECT, INSERT, DELETE ON {} TO {}", "runtime_record_usage_pending", runner
        )
        _grant(
            conn,
            "GRANT UPDATE (cut_position, fact_offsets) ON {} TO {}",
            "runtime_record_usage_pending",
            runner,
        )

    if _input_locations_exist(conn):
        _grant(
            conn,
            "GRANT SELECT, INSERT, UPDATE ON {} TO {}",
            "runtime_record_input_bindings",
            runner,
        )

    if conn.execute(
        "SELECT to_regclass('public.runtime_external_preparation') IS NOT NULL"
    ).fetchone() == (True,):
        _grant(
            conn, "GRANT SELECT, INSERT, UPDATE ON {} TO {}", "runtime_external_preparation", runner
        )

    if conn.execute(
        "SELECT to_regclass('public.runtime_record_bindings') IS NOT NULL"
    ).fetchone() == (True,):
        for table in (
            "runtime_record_bindings",
            "runtime_source_watermarks",
        ):
            _grant(conn, "GRANT SELECT, INSERT, UPDATE ON {} TO {}", table, runner)
        _grant(
            conn,
            "GRANT SELECT, INSERT, DELETE ON {} TO {}",
            "runtime_record_refresh_intents",
            runner,
        )
        if conn.execute(
            "SELECT EXISTS (SELECT FROM pg_attribute "
            "WHERE attrelid='public.runtime_source_facts'::regclass "
            "AND attname='retired_record_witness' AND NOT attisdropped)"
        ).fetchone() == (True,):
            _grant(
                conn,
                "GRANT UPDATE (source_offset, retired_record_witness) ON {} TO {}",
                "runtime_source_facts",
                runner,
            )
        for table in ("runtime_source_seals", "runtime_source_facts"):
            _grant(conn, "GRANT SELECT, INSERT ON {} TO {}", table, runner)
        _grant(
            conn,
            "GRANT UPDATE (content_digest) ON {} TO {}",
            "runtime_source_facts",
            runner,
        )


def _timeline_exists(conn: Conn) -> bool:
    return conn.execute(
        "SELECT to_regclass('public.agent_runtime_streams') IS NOT NULL"
    ).fetchone() == (True,)


def _usage_receipts_exist(conn: Conn) -> bool:
    return conn.execute(
        "SELECT to_regclass('public.agent_runtime_usage_receipts') IS NOT NULL"
    ).fetchone() == (True,)


def _input_locations_exist(conn: Conn) -> bool:
    return conn.execute(
        "SELECT to_regclass('public.runtime_record_input_bindings') IS NOT NULL"
    ).fetchone() == (True,)


def _grant_timeline_runner(conn: Conn, runner: str) -> None:
    if not _timeline_exists(conn):
        return
    for table in ("agent_runtime_legacy_aliases", "agent_runtime_import_proofs"):
        _grant(conn, "REVOKE ALL ON {} FROM {}", table, runner)
    for table in ("agent_runtime_events", "agent_runtime_effect_cursors", "agent_runtime_effects"):
        _grant(conn, "GRANT INSERT ON {} TO {}", table, runner)
    if conn.execute(
        "SELECT EXISTS (SELECT FROM pg_attribute "
        "WHERE attrelid='public.agent_runtime_events'::regclass "
        "AND attname='record_body_unavailable' AND NOT attisdropped)"
    ).fetchone() == (True,):
        _grant(
            conn,
            "GRANT UPDATE (start_pos, end_pos, record_body_unavailable, turn_anchor) ON {} TO {}",
            "agent_runtime_events",
            runner,
        )
    _grant(
        conn,
        "GRANT UPDATE (last_seq, epoch, context_id) ON {} TO {}",
        "agent_runtime_streams",
        runner,
    )
    if conn.execute(
        "SELECT EXISTS (SELECT FROM pg_attribute WHERE "
        "attrelid='public.agent_runtime_streams'::regclass "
        "AND attname='native_history_checkpoint_id' AND NOT attisdropped)"
    ).fetchone() == (True,):
        _grant(
            conn,
            "GRANT INSERT (agent_id, epoch, context_id, active, native_history_checkpoint_id)"
            " ON {} TO {}",
            "agent_runtime_streams",
            runner,
        )
        _grant(
            conn,
            "GRANT UPDATE (active, native_history_checkpoint_id) ON {} TO {}",
            "agent_runtime_streams",
            runner,
        )
    _grant(
        conn,
        "GRANT UPDATE (last_no, contiguous_acked) ON {} TO {}",
        "agent_runtime_effect_cursors",
        runner,
    )
    _grant(conn, "GRANT UPDATE (state) ON {} TO {}", "agent_runtime_effects", runner)
    if _usage_receipts_exist(conn):
        _grant(conn, "GRANT INSERT ON {} TO {}", "agent_runtime_usage_receipts", runner)
        _grant(
            conn,
            "GRANT UPDATE (binding_id, seal_id, record_start, status, payload) ON {} TO {}",
            "agent_runtime_usage_receipts",
            runner,
        )


def _grant_runner(conn: Conn, owner: str, runner: str) -> None:
    _grant(conn, "GRANT SELECT ON ALL TABLES IN SCHEMA public TO {}", runner)

    _grant(conn, "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}", runner)
    default = "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public GRANT "
    _grant(conn, default + "SELECT ON TABLES TO {}", owner, runner)
    _grant(conn, default + "USAGE, SELECT ON SEQUENCES TO {}", owner, runner)
    for privileges, tables in _RUNNER_TABLE_GRANTS:
        for table in tables:
            _grant(conn, f"GRANT {privileges} ON {{}} TO {{}}", table, runner)
    _grant_runtime_tables(conn, runner)
    _grant_timeline_runner(conn, runner)
    # meiva:note
    # The runner writes one column of the delivery log — the mark that its live
    # event was published — so that write is granted by column. A table-wide
    # UPDATE would also let the role rewrite a delivery's subject or body, which
    # no runner path does. The table-level UPDATE is revoked first so convergence
    # narrows a cluster that already carries the wide grant.
    # meiva:link base/cluster/authority/docs/group-grants.md
    _grant(conn, "REVOKE UPDATE ON {} FROM {}", "notification_events", runner)
    _grant(conn, "GRANT UPDATE (announced_at) ON {} TO {}", "notification_events", runner)
    _grant(conn, "GRANT USAGE, SELECT ON SEQUENCE agent_shell_ttl_renewals_id_seq TO {}", runner)


def apply_group_grants(conn: Conn, *, owner: str, database: str, groups: Groups) -> None:
    require_admin(conn)
    row = conn.execute("SELECT current_database()").fetchone()
    if row is None or row[0] != database:
        raise AuthorityRefusedError("group grants must run connected to the cluster database")
    with conn.transaction():
        _grant_common(conn, database, groups)
        _grant_gateway(conn, owner, groups.gateway)
        _grant_runner(conn, owner, groups.runner)
        _ = conn.execute("REVOKE ALL ON public.schema_migrations FROM PUBLIC")
        consumers = {groups.gateway, groups.runner, *group_members(conn, groups)} - {owner}
        for role in sorted(consumers):
            _grant(conn, "REVOKE ALL ON public.schema_migrations FROM {}", role)
        for group in (groups.gateway, groups.runner):
            _grant(conn, "GRANT SELECT ON public.schema_migrations TO {}", group)


def ensure_groups(conn: Conn, *, owner: str, database: str, groups: Groups) -> None:
    require_admin(conn)
    with conn.transaction():
        violations = group_violations(conn, groups)
        if violations:
            raise CatalogRefusedError(tuple(violations))
        _create_missing(conn, groups)
        apply_group_grants(conn, owner=owner, database=database, groups=groups)


class VacuumSkippedError(RuntimeError):
    pass


def vacuum_or_fail(conn: Conn, table: str) -> None:
    if not conn.autocommit:
        raise VacuumSkippedError("VACUUM requires an autocommit connection")
    warnings: list[str] = []

    def on_notice(diagnostic: Diagnostic) -> None:
        if diagnostic.severity_nonlocalized == "WARNING":
            warnings.append(diagnostic.message_primary or "")

    conn.add_notice_handler(on_notice)
    try:
        conn.execute(sql.SQL("VACUUM (ANALYZE) {}").format(sql.Identifier(table)))
    finally:
        conn.remove_notice_handler(on_notice)
    if warnings:
        raise VacuumSkippedError(f"VACUUM {table} did not run: {warnings}")
