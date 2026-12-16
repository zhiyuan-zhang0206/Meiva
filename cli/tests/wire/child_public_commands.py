# meiva:link cli/docs/operator-surfaces/public-client-wire.md
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx
import pytest

from base.cluster.machine import GatewayAccess
from cli.database.runtime import CommandRuntime


def _runtime() -> CommandRuntime:
    return CommandRuntime.create(Path(os.environ["MEIVA_HOME"]))


def _access() -> GatewayAccess:
    from base.cluster.machine.boot import gateway_access_from_boot

    return gateway_access_from_boot(_runtime().config)


def direct(mode: str) -> int:
    from cli.commands.management import schedules

    if mode == "schedules-xor-none":
        return schedules.cmd_schedules_create(
            _access(),
            "n",
            None,
            None,
            None,
            run_at=None,
            cron_expr=None,
            interval_seconds=60,
            message=None,
            target_agent_id=None,
            owner_agent_id=None,
            timezone=None,
            timeout_seconds=600,
            idempotency_key="key",
        )
    if mode == "schedules-xor-both":
        return schedules.cmd_schedules_create(
            _access(),
            "n",
            "print(1)",
            "s.py",
            None,
            run_at=None,
            cron_expr=None,
            interval_seconds=60,
            message=None,
            target_agent_id=None,
            owner_agent_id=None,
            timezone=None,
            timeout_seconds=600,
            idempotency_key="key",
        )
    if mode == "schedules-update-empty":
        return schedules.cmd_schedules_update(
            _access(), "7", None, None, None, None, None, enabled=None, idempotency_key="key"
        )
    raise AssertionError(f"unknown direct contract: {mode}")


def invoke(mode: str, argv: list[str]) -> int:
    if mode != "parser":
        assert not argv
        return direct(mode)
    if not argv or argv[0] != "schedules":
        raise AssertionError("the wire child accepts only schedule commands")
    from cli.parsers import build_parser

    args = build_parser().parse_args(argv)
    args.runtime = _runtime()
    return args.func(args)


def main() -> None:
    from base.config import settings

    assert settings.profile == "gateway"
    assert settings.has_domain("agent")
    receipt, mode, expected, status, path, match, *argv = sys.argv[1:]
    if expected == "http":
        with pytest.raises(httpx.HTTPStatusError) as raised:
            invoke(mode, argv)
        assert raised.value.response.status_code == int(status)
        assert raised.value.request.url.path == path
        result = 0
    elif expected == "value":
        with pytest.raises(ValueError, match=match or None):
            invoke(mode, argv)
        result = 0
    else:
        assert expected == ""
        result = invoke(mode, argv)
    Path(receipt).write_text(
        json.dumps(
            {
                "result": result,
                "expected_error": expected,
                "caller_profile": os.environ.get("MEIVA_CALLER_IDENTITY"),
            }
        )
    )
    raise SystemExit(result)


if __name__ == "__main__":
    main()
