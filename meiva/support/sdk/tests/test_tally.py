from meiva.support.sdk.tally import SdkCallTally, tally_entries


def test_a_snapshot_counts_every_add_and_does_not_follow_later_ones() -> None:
    tally = SdkCallTally()
    for fn in ("files.read", "files.read", "shell.run"):
        tally.add(fn)
    snapshot = tally.snapshot()
    tally.add("shell.run")
    assert snapshot == {"files.read": 2, "shell.run": 1}


def test_tally_entries_sorts_by_descending_count_then_method() -> None:
    assert tally_entries({"b.x": 2, "a.x": 2, "c.x": 5}) == [
        {"method": "c.x", "count": 5},
        {"method": "a.x", "count": 2},
        {"method": "b.x", "count": 2},
    ]
    assert tally_entries({}) == []
