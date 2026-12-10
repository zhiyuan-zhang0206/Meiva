"""Generation logins on real PostgreSQL 17: birth, authentication, privilege
equality with the group, denials, and crash-safe exact-retry minting."""

from __future__ import annotations

import random
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import sql

from base.cluster.authority import check_invariant, ensure_groups, mint_generation
from base.cluster.authority import groups as groups_module
from base.cluster.authority import roles as roles_module
from base.deploy.tests.db_authority_tests import OWNER, AuthorityCluster
from base.host.db_authority.ledger import (
    activate,
    begin_mint,
    create_ledger,
    read_secret,
    require_ledger,
)
from base.host.db_authority.model import CatalogRefusedError, LedgerRefusedError

_LOGIN_ATTRIBUTES = (
    "SELECT rolcanlogin, rolsuper, rolinherit, rolcreaterole, rolcreatedb, rolreplication,"
    " rolbypassrls FROM pg_roles WHERE rolname = %s"
)


def _generation_roles(conn: psycopg.Connection[Any]) -> list[str]:
    rows = conn.execute(
        "SELECT rolname FROM pg_roles WHERE rolname ~ '^meiva_g[0-9]+_(gateway|runner)$' ORDER BY 1"
    ).fetchall()
    return [row[0] for row in rows]


def test_birth_creates_exactly_generation_zero(authority_postgres: AuthorityCluster) -> None:
    cluster = authority_postgres
    ledger = require_ledger(cluster.home)
    assert ledger.pending is None
    assert ledger.active is not None and ledger.active.roles == (
        "meiva_g0_gateway",
        "meiva_g0_runner",
    )
    assert ledger.active.origin.kind == "birth"
    with cluster.admin() as conn:
        verified = check_invariant(conn, cluster.home, database=cluster.database)
        assert verified is not None and verified.number == 0
        for login in ledger.active.roles:
            row = conn.execute(_LOGIN_ATTRIBUTES, (login,)).fetchone()
            assert row == (True, False, True, False, False, False, False)
        for role in (OWNER, "meiva_gateway", "meiva_runner"):
            row = conn.execute(_LOGIN_ATTRIBUTES, (role,)).fetchone()
            assert row is not None and row[0] is False and row[1] is False
        members = conn.execute(
            "SELECT g.rolname, m.rolname, am.admin_option, am.inherit_option, am.set_option"
            " FROM pg_auth_members am JOIN pg_roles g ON g.oid = am.roleid"
            " JOIN pg_roles m ON m.oid = am.member WHERE m.rolname ~ '^meiva_g' ORDER BY 1"
        ).fetchall()
        assert members == [
            ("meiva_gateway", "meiva_g0_gateway", False, True, False),
            ("meiva_runner", "meiva_g0_runner", False, True, False),
        ]
    store = cluster.home / "db-authority"
    assert store.stat().st_mode & 0o777 == 0o700
    assert (store / "ledger.json").stat().st_mode & 0o777 == 0o600
    assert (store / "generations" / "0.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("via", ["tcp", "socket"])
def test_logins_authenticate_only_with_their_secret(
    authority_postgres: AuthorityCluster, via: str
) -> None:
    cluster = authority_postgres
    secret = cluster.active_secret()
    for cls in ("gateway", "runner"):
        role = secret.roles.of(cls)
        with cluster.login(role.name, role.password, via=via) as conn:  # type: ignore[arg-type]
            row = conn.execute("SELECT session_user, current_user").fetchone()
            assert row == (role.name, role.name)
        with pytest.raises(psycopg.OperationalError, match="password authentication failed"):
            cluster.login(role.name, role.password + "x", via=via)  # type: ignore[arg-type]
    for nologin in (OWNER, "meiva_gateway", "meiva_runner"):
        with pytest.raises(psycopg.OperationalError):
            cluster.login(nologin, "anything", via=via)  # type: ignore[arg-type]


_PRIVILEGE_MATRIX = """
SELECT 'table', c.oid::regclass::text, p.priv,
       has_table_privilege(%(login)s, c.oid, p.priv), has_table_privilege(%(group)s, c.oid, p.priv)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES',
                        'TRIGGER','MAINTAIN']) p(priv)
WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm')
UNION ALL
SELECT 'sequence', c.oid::regclass::text, p.priv,
       has_sequence_privilege(%(login)s, c.oid, p.priv),
       has_sequence_privilege(%(group)s, c.oid, p.priv)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN unnest(ARRAY['USAGE','SELECT','UPDATE']) p(priv)
WHERE n.nspname = 'public' AND c.relkind = 'S'
UNION ALL
SELECT 'routine', p.oid::regprocedure::text, 'EXECUTE',
       has_function_privilege(%(login)s, p.oid, 'EXECUTE'),
       has_function_privilege(%(group)s, p.oid, 'EXECUTE')
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'public'
"""


@pytest.mark.parametrize(
    ("login", "group"), [("meiva_g0_gateway", "meiva_gateway"), ("meiva_g0_runner", "meiva_runner")]
)
def test_login_privileges_equal_its_group(
    authority_postgres: AuthorityCluster, login: str, group: str
) -> None:
    with authority_postgres.admin() as conn:
        rows = conn.execute(_PRIVILEGE_MATRIX, {"login": login, "group": group}).fetchall()
        owned = conn.execute(
            "SELECT count(*) FROM pg_shdepend WHERE refclassid = 'pg_authid'::regclass"
            " AND refobjid = %s::regrole",
            (login,),
        ).fetchone()
    assert len(rows) > 300
    assert [row for row in rows if row[3] != row[4]] == []
    assert owned == (0,)


def test_gateway_group_holds_the_full_dml_surface(authority_postgres: AuthorityCluster) -> None:
    with authority_postgres.admin() as conn:
        rows = conn.execute(
            _PRIVILEGE_MATRIX, {"login": "meiva_g0_gateway", "group": "meiva_gateway"}
        ).fetchall()
    required = {
        "table": {"SELECT", "INSERT", "UPDATE", "DELETE"},
        "sequence": {"USAGE", "SELECT", "UPDATE"},
        "routine": {"EXECUTE"},
    }
    restricted = {table: {"UPDATE", "DELETE"} for table in groups_module.GATEWAY_APPEND_ONLY_TABLES}
    restricted.update(
        {
            "schema_migrations": {"INSERT", "UPDATE", "DELETE"},
            "agent_runtime_events": {"INSERT", "UPDATE", "DELETE"},
            "agent_runtime_streams": {"UPDATE", "DELETE"},
            "agent_runtime_legacy_aliases": required["table"],
            "agent_runtime_import_proofs": required["table"],
            "agent_runtime_effect_cursors": required["table"],
            "agent_runtime_effects": {"INSERT", "UPDATE", "DELETE"},
            "agent_runtime_usage_receipts": required["table"],
            "runtime_record_input_bindings": {"INSERT", "UPDATE", "DELETE"},
        }
    )
    missing = [
        row[:3]
        for row in rows
        if row[2] in required[row[0]]
        and not row[3]
        and not (row[0] == "table" and row[2] in restricted.get(row[1], set()))
    ]
    assert missing == []
    assert [
        row[:3]
        for row in rows
        if row[0] == "table" and row[2] in restricted.get(row[1], set()) and row[3]
    ] == []
    forbidden = {"TRUNCATE", "REFERENCES", "TRIGGER"}
    assert [row[:3] for row in rows if row[2] in forbidden and row[3]] == []
    maintained = {row[1] for row in rows if row[2] == "MAINTAIN" and row[3]}
    assert maintained == {"checkpoints", "checkpoint_blobs", "checkpoint_writes"}


@pytest.mark.parametrize(
    ("login", "group"), [("meiva_g0_gateway", "meiva_gateway"), ("meiva_g0_runner", "meiva_runner")]
)
@pytest.mark.parametrize("table", ["audit_events"])
def test_both_groups_append_event_tables_but_cannot_rewrite_them(
    authority_postgres: AuthorityCluster, login: str, group: str, table: str
) -> None:
    with authority_postgres.admin() as conn:
        rows = conn.execute(_PRIVILEGE_MATRIX, {"login": login, "group": group}).fetchall()
    held = {row[2] for row in rows if row[:2] == ("table", table) and row[3]}
    assert held == {"SELECT", "INSERT"}


def test_convergence_keeps_the_migration_ledger_read_only(
    authority_postgres: AuthorityCluster,
) -> None:
    cluster = authority_postgres
    with cluster.admin() as conn:
        conn.execute("ALTER TABLE public.schema_migrations ADD COLUMN proof_probe boolean")
        conn.execute("GRANT INSERT, UPDATE, DELETE ON public.schema_migrations TO meiva_gateway")
        conn.execute("GRANT UPDATE (proof_probe) ON public.schema_migrations TO meiva_runner")
        ensure_groups(conn, owner=cluster.owner, database=cluster.database, groups=cluster.groups)
        for role in (cluster.groups.gateway, cluster.groups.runner):
            rows = conn.execute(
                "SELECT priv FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE',"
                " 'REFERENCES','TRIGGER','MAINTAIN']) AS p(priv)"
                " WHERE has_table_privilege(%s, 'public.schema_migrations', priv)",
                (role,),
            ).fetchall()
            assert rows == [("SELECT",)]
            assert conn.execute(
                "SELECT has_any_column_privilege(%s, 'public.schema_migrations',"
                " 'INSERT, UPDATE, REFERENCES')",
                (role,),
            ).fetchone() == (False,)

    for cls in ("gateway", "runner"):
        with cluster.connect_class(cls) as conn:
            assert conn.execute(
                "SELECT count(proof_probe) FROM public.schema_migrations"
            ).fetchone() == (0,)


@pytest.mark.parametrize(
    ("role", "privilege"),
    [
        ("meiva_g0_gateway", "UPDATE (proof_probe)"),
        ("meiva_g0_runner", "INSERT (proof_probe)"),
        ("meiva_gateway", "TRIGGER"),
        ("meiva_runner", "REFERENCES (proof_probe)"),
    ],
)
def test_startup_refuses_ledger_writes_until_convergence_removes_them(
    authority_postgres: AuthorityCluster, role: str, privilege: LiteralString
) -> None:
    cluster = authority_postgres
    with cluster.admin() as conn:
        conn.execute("ALTER TABLE public.schema_migrations ADD COLUMN proof_probe boolean")
        conn.execute(
            sql.SQL("GRANT {} ON public.schema_migrations TO {}").format(
                sql.SQL(privilege), sql.Identifier(role)
            )
        )
        with pytest.raises(CatalogRefusedError, match=rf"{role}.*SELECT.*schema_migrations"):
            check_invariant(conn, cluster.home, database=cluster.database)
        ensure_groups(conn, owner=cluster.owner, database=cluster.database, groups=cluster.groups)
        assert check_invariant(conn, cluster.home, database=cluster.database) is not None


@pytest.mark.parametrize("cls", ["gateway", "runner"])
def test_login_is_denied_ddl_and_identity_changes(
    authority_postgres: AuthorityCluster, cls: str
) -> None:
    denials = (
        "CREATE TABLE denied_probe (x int)",
        "ALTER TABLE agents ADD COLUMN denied_probe int",
        "SET ROLE meiva_gateway",
        "SET ROLE meiva_runner",
        f"SET ROLE {OWNER}",
        f"SET SESSION AUTHORIZATION {OWNER}",
        "CREATE SCHEMA denied_probe",
    )
    with authority_postgres.connect_class(cls, autocommit=True) as conn:  # type: ignore[arg-type]
        for statement in denials:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)  # type: ignore[arg-type]
        row = conn.execute("SELECT session_user = current_user").fetchone()
        assert row == (True,)


_BOUNDARIES = ["secret-published", "pending-recorded", "roles-created", "verified"]


def _advance_to_boundary(conn: psycopg.Connection[Any], home: Path, boundary: str) -> None:
    ledger_path = home / "db-authority" / "ledger.json"
    initial_ledger = ledger_path.read_bytes()
    pending = begin_mint(
        home, encrypt=partial(roles_module.scram_verifier, conn), rng=random.SystemRandom()
    )
    if boundary == "secret-published":
        ledger_path.write_bytes(initial_ledger)
        return
    if boundary == "pending-recorded":
        return
    roles_module.create_missing(conn, require_ledger(home), read_secret(home, pending))
    if boundary == "roles-created":
        return
    roles_module.verify_generation(conn, home)


def _begin_birth(cluster: AuthorityCluster) -> None:
    """The birth steps before the generation: groups and the empty ledger."""
    with cluster.admin() as conn:
        ensure_groups(conn, owner=cluster.owner, database=cluster.database, groups=cluster.groups)
    create_ledger(cluster.home, owner=cluster.owner, groups=cluster.groups)


@pytest.mark.parametrize("boundary", _BOUNDARIES)
def test_mint_retry_after_crash_reconciles_the_same_generation(
    authority_unborn: AuthorityCluster, boundary: str
) -> None:
    cluster = authority_unborn
    _begin_birth(cluster)
    with cluster.admin() as conn:
        _advance_to_boundary(conn, cluster.home, boundary)
    ledger = require_ledger(cluster.home)
    assert (ledger.pending is None) == (boundary == "secret-published")
    with cluster.admin() as conn:
        verified = mint_generation(conn, cluster.home, rng=random.SystemRandom())
        again = mint_generation(conn, cluster.home, rng=random.SystemRandom())
        assert again == verified and verified.number == 0
        activate(cluster.home, verified)
        assert mint_generation(conn, cluster.home, rng=random.SystemRandom()) == verified
        assert _generation_roles(conn) == ["meiva_g0_gateway", "meiva_g0_runner"]
        check_invariant(conn, cluster.home, database=cluster.database)
    ledger = require_ledger(cluster.home)
    assert ledger.active is not None and ledger.pending is None
    assert sorted(p.name for p in (cluster.home / "db-authority" / "generations").iterdir()) == [
        "0.json"
    ]
    with cluster.connect_class("gateway") as conn:
        assert conn.execute("SELECT current_user").fetchone() == ("meiva_g0_gateway",)


def test_retry_holds_when_the_stored_verifier_differs(
    authority_unborn: AuthorityCluster,
) -> None:
    cluster = authority_unborn
    _begin_birth(cluster)
    with cluster.admin() as conn:
        _advance_to_boundary(conn, cluster.home, "roles-created")
    with cluster.admin() as conn:
        conn.execute("ALTER ROLE meiva_g0_gateway PASSWORD 'foreign-credential-value'")
        with pytest.raises(CatalogRefusedError, match="stored verifier differs"):
            mint_generation(conn, cluster.home, rng=random.SystemRandom())
        assert _generation_roles(conn) == ["meiva_g0_gateway", "meiva_g0_runner"]
    ledger = require_ledger(cluster.home)
    assert ledger.pending is not None and ledger.active is None


def test_mint_holds_when_the_names_already_exist(authority_unborn: AuthorityCluster) -> None:
    cluster = authority_unborn
    _begin_birth(cluster)
    with cluster.admin() as conn:
        conn.execute("CREATE ROLE meiva_g0_runner NOLOGIN")
        with pytest.raises(CatalogRefusedError, match="already exist before their mint"):
            mint_generation(conn, cluster.home, rng=random.SystemRandom())
    assert require_ledger(cluster.home).pending is None
    assert not (cluster.home / "db-authority" / "generations" / "0.json").exists()


def test_mint_holds_while_another_login_holds_group_membership(
    authority_unborn: AuthorityCluster,
) -> None:
    cluster = authority_unborn
    _begin_birth(cluster)
    with cluster.admin() as conn:
        conn.execute("CREATE ROLE stray_writer LOGIN PASSWORD 'stray-writer-password'")
        conn.execute("GRANT meiva_runner TO stray_writer")
        with pytest.raises(CatalogRefusedError, match="stray_writer"):
            mint_generation(conn, cluster.home, rng=random.SystemRandom())
    assert require_ledger(cluster.home).pending is None


def test_activation_names_the_exact_pending_generation(
    authority_unborn: AuthorityCluster,
) -> None:
    cluster = authority_unborn
    _begin_birth(cluster)
    with cluster.admin() as conn:
        _advance_to_boundary(conn, cluster.home, "verified")
        verified = mint_generation(conn, cluster.home, rng=random.SystemRandom())
    with pytest.raises(LedgerRefusedError, match="exact pending generation"):
        activate(cluster.home, replace(verified, number=1))
    assert require_ledger(cluster.home).active is None


def test_mint_refuses_a_non_admin_session(authority_postgres: AuthorityCluster) -> None:
    cluster = authority_postgres
    with (
        cluster.connect_class("gateway", autocommit=True) as conn,
        pytest.raises(Exception, match="superuser session"),
    ):
        mint_generation(conn, cluster.home, rng=random.SystemRandom())
    with cluster.admin() as conn:
        conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(OWNER)))
        with pytest.raises(Exception, match="superuser session"):
            mint_generation(conn, cluster.home, rng=random.SystemRandom())
    with cluster.instance.admin(cluster.database) as conn:
        conn.autocommit = False
        with pytest.raises(Exception, match="autocommit"):
            mint_generation(conn, cluster.home, rng=random.SystemRandom())
