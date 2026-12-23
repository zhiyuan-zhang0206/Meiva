"""Claude record parsing retains the valid set of merged input IDs."""

SESSION = "0f000003-0000-4000-8000-0f0000000003"


def test_malformed_merged_send_uuids_are_ignored_without_crashing_the_parser() -> None:
    from base.lm.harness.claude.transcript.parse import ParseState, parse_row
    from base.lm.harness.session.transcript.entries import HumanInput

    row = {
        "type": "user",
        "uuid": "user-row",
        "sessionId": SESSION,
        "isSidechain": False,
        "timestamp": "2026-01-01T00:00:00Z",
        "message": {"role": "user", "content": "hello"},
        "mergedSendUuids": [{"unexpected": 1}, ["nested"], "kept", "kept", 7, None],
    }
    _, entries = parse_row(ParseState(), row, line=0)
    (entry,) = [entry for entry in entries if isinstance(entry, HumanInput)]
    assert entry.merged_wire_ids == ("kept",)

    _, entries = parse_row(ParseState(), {**row, "mergedSendUuids": {"not": "a-list"}}, line=0)
    (entry,) = [entry for entry in entries if isinstance(entry, HumanInput)]
    assert entry.merged_wire_ids == ()
