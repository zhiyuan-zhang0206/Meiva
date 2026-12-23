from base.agents.prompt.recall.query import QUERY_CHAR_CAP, recall_query


def test_a_huge_paste_is_cut_to_its_tail() -> None:
    query = recall_query(["x" * (QUERY_CHAR_CAP * 3) + "END"])
    assert len(query) == QUERY_CHAR_CAP
    assert query.endswith("END")
