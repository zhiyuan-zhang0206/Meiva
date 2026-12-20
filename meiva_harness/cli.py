"""Installed entry point for the Meiva Harness session and JSONL one-shot commands."""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import sys
from pathlib import Path
from sqlite3 import Error as SQLiteError

from pydantic import BaseModel, TypeAdapter

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.db.sqlite.schema import SchemaVersionError


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Meiva Harness")
    command = parser.add_mutually_exclusive_group(required=True)
    parser.epilog = "Subcommands: session --spec ABS, memory-indexer [options]"
    _ = command.add_argument(
        "--records", action="store_true", help="Read committed record evidence"
    )
    _ = command.add_argument(
        "--prompt", action="store_true", help="Serve an external prompt request"
    )
    _ = command.add_argument("--models", action="store_true", help="Describe model capabilities")
    _ = command.add_argument("--sdk-model", action="store_true", help="Run one SDK model operation")
    from base.native_process.loaded_commit import LoadedCommit

    image = LoadedCommit.capture()
    _ = command.add_argument(
        "--version", action="version", version=f"Meiva Harness ARP 2 ({image.sha or 'unknown'})"
    )
    return parser


def _read_request(limit: int) -> bytes:
    raw = sys.stdin.buffer.readline(limit + 1)
    if len(raw) > limit or not raw.endswith(b"\n") or sys.stdin.buffer.read(1):
        raise ValueError("Expected one bounded JSONL request")
    return raw


def _dispatch(command: str, raw: bytes) -> BaseModel:
    if command == "records":
        from base.api_contracts.harness.arp.jsonl import RecordRequest
        from meiva_harness.record_wire import read_records

        return read_records(RecordRequest.model_validate_json(raw))
    if command == "prompt":
        from base.api_contracts.harness.arp.jsonl import PromptRequest
        from meiva_harness.prompt_wire import serve_prompt

        prompt_adapter: TypeAdapter[PromptRequest] = TypeAdapter(PromptRequest)
        request = prompt_adapter.validate_json(raw)
        clock = Clock(
            ClockConfig(request.facts.timezone, None),
            timers=SYSTEM_TIMERS,
            now=lambda: request.facts.now,
        )
        return asyncio.run(serve_prompt(request, dict(os.environ), clock))
    from base.api_contracts.harness.arp.jsonl import ModelsRequest, SDKModelRequest
    from meiva_harness.sdk.model import describe_models, run_model

    if command == "models":
        return describe_models(ModelsRequest.model_validate_json(raw))
    model_adapter: TypeAdapter[SDKModelRequest] = TypeAdapter(SDKModelRequest)
    model_request = model_adapter.validate_json(raw)
    clock = Clock(ClockConfig(model_request.timezone, None), timers=SYSTEM_TIMERS)
    return run_model(model_request, clock, random.SystemRandom())


def _encode(command: str, raw: bytes, limit: int) -> bytes:
    from base.api_contracts.harness.arp.jsonl import dump_frame

    result = dump_frame(_dispatch(command, raw))
    if len(result) > limit:
        raise ValueError("Response exceeds the JSONL frame size")
    return result


def _one_shot(command: str) -> int:
    from base.api_contracts.harness.arp.jsonl import MAX_HARNESS_FRAME_BYTES

    try:
        result = _encode(command, _read_request(MAX_HARNESS_FRAME_BYTES), MAX_HARNESS_FRAME_BYTES)
    except (OSError, SQLiteError, SchemaVersionError, ValueError) as error:
        _ = sys.stderr.write(f"Meiva Harness request failed ({type(error).__name__})\n")
        return 2
    _ = sys.stdout.buffer.write(result)
    return 0


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["memory-indexer"]:
        from meiva_harness.derived.memory_indexer.daemon import main as indexer_main

        indexer_main(arguments[1:])
        return 0
    parser = _parser()
    if arguments[:1] == ["session"]:
        session = argparse.ArgumentParser(prog="meiva-harness session")
        _ = session.add_argument("--spec", type=Path, required=True)
        return _run_session(session, session.parse_args(arguments[1:]).spec)
    args = parser.parse_args(arguments)
    commands = (
        ("records", args.records),
        ("prompt", args.prompt),
        ("models", args.models),
        ("sdk_model", args.sdk_model),
    )
    for command, selected in commands:
        if selected:
            return _one_shot(command)
    raise AssertionError("argparse requires a command")


def _run_session(parser: argparse.ArgumentParser, spec: Path) -> int:
    if not isinstance(spec, Path) or not spec.is_absolute():
        parser.error("Meiva Harness launch spec path must be absolute")
    from meiva_harness.process import serve_spec

    return asyncio.run(
        serve_spec(
            spec,
            executable=Path(sys.executable),
            clock=Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS),
            rng=random.SystemRandom(),
            stdin=sys.stdin.buffer,
            stdout=sys.stdout.buffer,
        ),
    )


if __name__ == "__main__":
    raise SystemExit(main())
