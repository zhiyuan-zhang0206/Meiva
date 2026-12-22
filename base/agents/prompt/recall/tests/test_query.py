from base.agents.prompt.recall.query import QUERY_CHAR_CAP, QUERY_MESSAGES, recall_query


def test_the_query_reads_oldest_first_and_skips_blank_messages() -> None:
    assert recall_query(["follow-up", "  ", "an answer", "first question"]) == (
        "first question\nan answer\nfollow-up"
    )


def test_only_the_last_few_messages_are_read() -> None:
    newest_first = [f"message {n}" for n in range(QUERY_MESSAGES + 4)]
    lines = recall_query(newest_first).splitlines()
    assert len(lines) == QUERY_MESSAGES
    assert lines[-1] == "message 0"


def test_a_huge_paste_is_cut_to_its_tail() -> None:
    query = recall_query(["x" * (QUERY_CHAR_CAP * 3) + "END"])
    assert len(query) == QUERY_CHAR_CAP
    assert query.endswith("END")
