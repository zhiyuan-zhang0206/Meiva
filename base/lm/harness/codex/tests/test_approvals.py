from __future__ import annotations

import asyncio
from pathlib import Path

from base.api_contracts.harness.arp.events import TurnCompleted
from base.lm.harness.codex.tests.support import start
from base.lm.harness.delivery.tests.sent import send

COMMAND = "rm -rf /tmp/definitely-not-needed"


async def test_declined_command_is_reported_by_the_model(tmp_path: Path) -> None:
    harness = await start(tmp_path, approval_policy="untrusted", approval_decision="decline")
    try:
        ticket = await send(harness, "delete the temp directory")
        await harness.turn_started()
        answer = await harness.server.ask(
            "item/commandExecution/requestApproval",
            {
                "threadId": "thread-1",
                "turnId": harness.server.current_turn,
                "itemId": "exec-1",
                "startedAtMs": 0,
                "command": COMMAND,
            },
        )
        assert answer == {"decision": "decline"}
        harness.server.message("The command was rejected, so I did not run it.")
        harness.server.complete()
        outcome = await asyncio.wait_for(ticket.outcome(), 2)
        assert "did not run it" in outcome.text
        assert outcome.permission_denials == (f"command: {COMMAND}",)
        completed = await harness.wait_for(lambda event: isinstance(event, TurnCompleted))
        assert completed.permission_denials == (f"command: {COMMAND}",)
    finally:
        await harness.stop()
