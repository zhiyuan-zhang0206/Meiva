from meiva.sdk_surface.context.process.model.tally import SdkCallTally


def test_a_snapshot_counts_every_add_and_does_not_follow_later_ones() -> None:
    tally = SdkCallTally()
    for fn in ("files.read", "files.read", "shell.run"):
        tally.add(fn)
    snapshot = tally.snapshot()
    tally.add("shell.run")
    assert snapshot == {"files.read": 2, "shell.run": 1}
