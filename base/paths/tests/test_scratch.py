# meiva:note
# The temporary-space door: a directory is minted where the space says and removed when the context
# exits.
from __future__ import annotations

from base.paths.scratch import TempFileScratch


def test_a_minted_directory_is_named_by_the_prefix_and_gone_after_the_block() -> None:
    space = TempFileScratch()

    with space.make(prefix="meiva-door-test-") as directory:
        assert directory.parent == space.root
        assert directory.name.startswith("meiva-door-test-")
        assert directory.is_dir()
        holder = directory / "held.txt"
        _ = holder.write_text("written", encoding="utf-8")

    assert not directory.exists()
