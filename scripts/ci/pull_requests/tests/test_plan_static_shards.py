from __future__ import annotations

import hashlib
from pathlib import Path

from scripts.ci.pull_requests import plan_static_shards


def test_static_shards_plan_every_selected_static_file_once() -> None:
    static = frozenset(f"tests/test_{i:03d}.py" for i in range(120))
    selected = [*sorted(static), "tests/test_native.py", " tests/test_000.py ", ""]

    shards = plan_static_shards.static_shards(selected, static)

    assert len(shards) == 3
    assert max(map(len, shards)) - min(map(len, shards)) <= 1
    assert sorted(path for shard in shards for path in shard) == sorted(static)
    assert shards == plan_static_shards.static_shards(list(reversed(selected)), static)


def test_static_shards_cap_the_fanout_and_allow_an_empty_selection() -> None:
    static = frozenset(f"tests/test_{i:04d}.py" for i in range(1000))
    assert plan_static_shards.static_shards(["tests/test_native.py"], static) == [[]]
    assert len(plan_static_shards.static_shards(sorted(static), static)) == 8


def test_static_plan_pins_each_listing_and_only_allows_an_explicit_empty_lane(
    tmp_path: Path,
) -> None:
    shards = [["tests/test_a.py", "tests/test_b.py"], ["tests/test_c.py"]]
    matrix = plan_static_shards.publish_static_plan(tmp_path, shards)
    assert [row["group"] for row in matrix] == [1, 2]
    for row, paths in zip(matrix, shards, strict=True):
        listing = (tmp_path / f"static-{row['group']}.txt").read_bytes()
        assert listing.decode().splitlines() == paths
        assert row["digest"] == hashlib.sha256(listing).hexdigest()
        assert row["min_tests"] == "1"

    [empty] = plan_static_shards.publish_static_plan(tmp_path, [[]])
    assert empty["min_tests"] == "0"
    assert (tmp_path / "static-1.txt").read_bytes() == b""
