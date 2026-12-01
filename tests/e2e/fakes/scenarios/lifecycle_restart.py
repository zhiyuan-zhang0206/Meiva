from __future__ import annotations

import shlex
import sys

import psycopg
from langchain_core.messages import AIMessage

from base.config import settings
from tests.e2e.fakes.scripted_model import ScriptedFakeChatModel, user_facing, working_note

_USAGE = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def restart_script(agent_id: int) -> tuple[AIMessage, ...]:
    command = shlex.join(
        [
            sys.executable,
            "-m",
            "cli",
            "agents",
            "restart",
            str(agent_id),
            "--source",
            f"agent:{agent_id}",
            "--message",
            "restarting",
        ]
    )
    return (
        AIMessage(
            content=working_note("\u91cd\u542f\u81ea\u5df1\u3002"),
            tool_calls=[
                {
                    "id": "call_restart",
                    "name": "execute_code",
                    "args": {
                        "code": (
                            f"import meiva\nresult = meiva.shell.run({command!r})\n"
                            "assert result.returncode == 0, result.stderr\nprint(result)"
                        )
                    },
                }
            ],
            usage_metadata=_USAGE,
        ),
        AIMessage(content=working_note("Restart queued. Ending this turn."), usage_metadata=_USAGE),
    )


IDLE_SCRIPT: tuple[AIMessage, ...] = (
    AIMessage(content=user_facing("Follow-up processed by successor."), usage_metadata=_USAGE),
    AIMessage(content=user_facing("Follow-up processed by successor."), usage_metadata=_USAGE),
)


def _has_consumed_self_restart(agent_id: int | None) -> bool:
    with psycopg.connect(settings.data_plane.db_url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM inbound_messages "
            "WHERE agent_id = %s AND kind = 'restart' AND source = 'self' "
            "AND status IN ('claimed','done') LIMIT 1",
            (agent_id,),
        )
        return cur.fetchone() is not None


def build(model: str, *, agent_id: int | None) -> ScriptedFakeChatModel:
    if _has_consumed_self_restart(agent_id):
        return ScriptedFakeChatModel(script=IDLE_SCRIPT)
    assert agent_id is not None
    return ScriptedFakeChatModel(script=restart_script(agent_id))
