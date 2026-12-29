from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import UUID

from base.toolchain import editable_install
from meiva_harness.agent.execution.tests.launch import EXEC_TEST_SETTINGS
from meiva_harness.agent.graph.exec._subprocess import run_in_subprocess
from meiva_harness.agent.graph.exec.tests.process_inputs import real_parent
from meiva_harness.context.turn.tests.fixtures import exec_context

_AGENT_ID = 424242


async def test_a_real_poisoned_checkout_refuses_the_run_without_repairing_files(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    packages = source / ".venv" / "lib" / "python3.12" / "site-packages"
    packages.mkdir(parents=True)
    pointer = packages / editable_install.EDITABLE_PTH_NAME
    pointer.write_text(str(tmp_path / "removed-checkout"))
    metadata = packages / "meiva-0.1.5.dist-info" / "direct_url.json"
    metadata.parent.mkdir()
    metadata.write_text(
        json.dumps(
            {"url": (tmp_path / "removed-checkout").as_uri(), "dir_info": {"editable": True}}
        )
    )
    before = {path: path.read_bytes() for path in (pointer, metadata)}

    result, payload = await run_in_subprocess(
        "print('must never run')",
        exec_context(_AGENT_ID),
        asyncio.Event(),
        30.0,
        exec_dir=tmp_path / "exec",
        parent=real_parent(cwd=tmp_path, source_root=source, editable_roots=()),
        accumulation_max_chars=1_000_000,
        request_id=UUID(int=1),
        result_id=UUID(int=2),
        settings=EXEC_TEST_SETTINGS,
    )

    assert payload is None
    assert "no child was started" in result.output
    assert {path: path.read_bytes() for path in before} == before
    assert not list((tmp_path / "exec").rglob("*.json"))
