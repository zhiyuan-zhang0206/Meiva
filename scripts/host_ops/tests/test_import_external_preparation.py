from pathlib import Path

import pytest

from scripts.host_ops.import_external_preparation import require_local_repair_runner


def test_repair_refuses_a_foreign_home_before_checking_the_runner(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="repair home must match the current runner"):
        require_local_repair_runner(tmp_path, "other-runner")
