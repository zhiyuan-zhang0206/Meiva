import pytest

from scripts.content_lint.rollback_proofs import additive_sql
from scripts.content_lint.sql_row_shapes import shape_issues


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE public.new_data (id bigint PRIMARY KEY, message text NOT NULL)",
        "ALTER TABLE public.events ADD COLUMN note text, ADD COLUMN copied_at timestamptz",
        "ALTER TABLE public.events ADD COLUMN IF NOT EXISTS request_id uuid",
        "CREATE INDEX events_agent_idx ON public.events (agent_id, ts DESC)",
    ],
)
def test_rollback_proofs_accept_independent_expansions(sql: str) -> None:
    assert additive_sql(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE public.new_data (id int REFERENCES public.events(id))",
        "CREATE TABLE public.new_data AS SELECT id FROM public.events",
        "CREATE TABLE public.new_data (LIKE public.events INCLUDING ALL)",
        "CREATE INDEX events_idx ON public.events (lower(name))",
        "CREATE INDEX events_idx ON public.events (name text_pattern_ops)",
        "CREATE UNIQUE INDEX events_idx ON public.events (name)",
        "CREATE INDEX CONCURRENTLY events_idx ON public.events (name)",
        "ALTER TABLE public.events ADD COLUMN note text DEFAULT 'old'",
        "ALTER TABLE public.events ADD COLUMN note text NOT NULL",
        "ALTER TABLE public.events ADD COLUMN IF NOT EXISTS request_id uuid NOT NULL",
        'ALTER TABLE public.events ADD COLUMN note text COLLATE "C"',
        "ALTER TABLE public.events ADD COLUMN note text; DELETE FROM public.events",
        "ALTER TABLE public.events ADD COLUMN note text, DROP COLUMN body",
        "DO $$ BEGIN EXECUTE 'SELECT 1'; END $$",
        "-- no migration",
    ],
)
def test_rollback_proofs_refuse_sql_outside_the_allowlist(sql: str) -> None:
    assert not additive_sql(sql)


@pytest.mark.parametrize(
    ("sql", "violations"),
    [
        ("INSERT INTO public.events VALUES (%s)", ("positional-insert",)),
        ("INSERT /* comment */ INTO events VALUES (1)", ("positional-insert",)),
        ("INSERT INTO events /* comment */ VALUES (%(id)s)", ("positional-insert",)),
        ("INSERT INTO {} VALUES (%s)", ("positional-insert",)),
        ('INSERT INTO public."events" AS e SELECT 1', ("positional-insert",)),
        ("WITH items AS (SELECT 1) INSERT INTO events (id) SELECT 1", ()),
        ("INSERT INTO events DEFAULT VALUES", ()),
        ("SELECT count(*) FROM events", ()),
        ("SELECT id, e.* FROM events e", ("select-star",)),
        ("SELECT (e).* FROM events e WHERE id = %s", ("select-star",)),
        ("SELECT (e).id FROM events e", ()),
        ("SELECT e.* FROM events e WHERE e.meta ? 'key'", ("select-star",)),
        (
            "WITH RECURSIVE c AS (SELECT * FROM events UNION ALL SELECT e.* FROM events e) "
            "SELECT id FROM c",
            ("select-star", "select-star"),
        ),
        ("SELECT id, 'SELECT * FROM x' FROM events", ()),
    ],
)
def test_row_shape_lint_checks_queries_and_nested_projections(
    sql: str, violations: tuple[str, ...]
) -> None:
    assert shape_issues(sql) == violations
