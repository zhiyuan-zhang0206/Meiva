# meiva:note
# An authored sample in the row format of a long interactive session (`fixtures/long_session`; see its
# `source.json`), for two things the smaller samples do not show: the bookkeeping rows of a newer CLI (titles,
# links, modes, bridge and request-shape rows) are ignored on purpose and are not reported as unknown, and the origin
# the CLI puts on queued commands and user rows is read as it is: `human` is an input like any other (it is the id we gave
# it that settles it), `task-notification` is a notice, and an origin the vocabulary does not know (`peer`) is reported
# by the projection and puts nothing on the timeline (the parser only keeps what the row says).
# meiva:link base/lm/harness/docs/transcript-projection.md

from __future__ import annotations

from base.lm.harness.claude.transcript.tests.support import entries_of
from base.lm.harness.session.transcript.entries import (
    Anomaly,
    AnomalyKind,
)
from base.lm.harness.session.transcript.projection import Projector


def test_the_bookkeeping_rows_of_a_long_session_are_ignored_not_reported_as_unknown() -> None:
    entries = entries_of("long_session")
    assert not [e for e in entries if isinstance(e, Anomaly)], (
        "the parser reports nothing of this session"
    )
    reported = Projector().feed(entries).anomalies
    assert [(a.anomaly, a.detail) for a in reported] == [(AnomalyKind.UNKNOWN_TYPE, "origin/peer")]
