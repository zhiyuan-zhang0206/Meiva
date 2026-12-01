import pytest

from scripts.lint.no_terminated_writes import violations_in_source


@pytest.mark.parametrize(
    ("sql", "params"),
    [
        ("UPDATE agents_meta SET status='terminated' WHERE id=%s", "(aid,)"),
        ("UPDATE public.agents_meta a SET other=%s, status=%s", "(None, 'terminated')"),
        ("SELECT %s; UPDATE agents_meta SET status=%s", "(aid, AgentStatus.TERMINATED.value)"),
        ("INSERT INTO agents_meta(id,status) VALUES (%s,'terminated')", "(aid,)"),
        (
            "INSERT INTO agents_meta (id, status) VALUES (%s,%s), (%s,%s)",
            "(one, 'idling', two, 'terminated')",
        ),
    ],
)
def test_rejects_historical_status_writes(sql: str, params: str) -> None:
    assert violations_in_source(f"conn.execute({sql!r}, {params})") == [
        (1, "agents_meta writes the retired status 'terminated'")
    ]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM agents_meta WHERE status='terminated'",
        "UPDATE agents_meta SET status='idling' WHERE status='terminated'",
        "UPDATE other_table SET status='terminated'",
        "INSERT INTO agents_meta (id, status) VALUES (%s, 'idling')",
    ],
)
def test_allows_compatibility_reads_and_two_state_writes(sql: str) -> None:
    assert violations_in_source(f"conn.execute({sql!r}, (aid,))") == []
