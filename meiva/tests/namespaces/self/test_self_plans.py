from meiva.self.plans import compact_statement


def test_a_compact_writes_the_summary_inbound_for_the_agent() -> None:
    statement = compact_statement(41, "Requests: none")
    assert "'compact_summary'" in statement.sql
    assert statement.params == (41, "Requests: none")
