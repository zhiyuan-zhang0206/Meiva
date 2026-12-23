from __future__ import annotations

from base.clock.ids import new_uuid
from base.clock.tests.seeded_rng import seeded_rng


# meiva:note
# The generator is the only source: the same seed answers the same identifiers in the same order,
# and each draw advances it, so consecutive identifiers differ.
def test_identifiers_follow_the_generator_and_never_repeat_within_it() -> None:
    first, second = seeded_rng(), seeded_rng()
    drawn = [new_uuid(first) for _ in range(3)]

    assert drawn == [new_uuid(second) for _ in range(3)]
    assert len(set(drawn)) == 3
