# meiva:note
# Thin subprocess entrypoint that runs a schedule's Python file. Scripts whose last
# top-level `def run` can be called with zero arguments return a `ScheduleRunResult`
# serialized to `MEIVA_SCHEDULE_RESULT_PATH`; otherwise they execute as `__main__`
# so existing built-in and imperative scripts (including helpers like `def run(a, b)`)
# keep exact Python behavior.

from __future__ import annotations

import ast
import inspect
import os
import sys
import types
from pathlib import Path

from base.api_contracts.host.capabilities.schedule_capability import ScheduleRunResult
from base.host.atomic_io import write_text_atomic
from base.host.env.agent_env import SCHEDULE_RESULT_PATH_ENV


def _has_top_level_run_def(tree: ast.Module) -> bool:
    for node in reversed(tree.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "run":
            args = node.args
            required_positional = len(args.posonlyargs) + len(args.args) - len(args.defaults)
            return required_positional == 0 and all(
                default is not None for default in args.kw_defaults
            )
    return False


def _write_result(result: ScheduleRunResult) -> None:
    raw_path = os.environ.get(SCHEDULE_RESULT_PATH_ENV)
    if not raw_path:
        raise RuntimeError(f"{SCHEDULE_RESULT_PATH_ENV} is not set")
    target = Path(raw_path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_text_atomic(target, result.model_dump_json(), mode=0o600, sync_file=False)


def _execute(script_arg: str) -> None:
    script_path = Path(script_arg)
    resolved = script_path.resolve()
    source = resolved.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(resolved))
    has_run_def = _has_top_level_run_def(tree)

    _ = sys.argv.pop(0)
    module_name = "__schedule__" if has_run_def else "__main__"
    module = types.ModuleType(module_name)
    module.__file__ = str(resolved)
    module.__package__ = None
    sys.modules[module_name] = module

    # Without this the script would inherit the `annotations` import of this module.
    code = compile(tree, str(resolved), "exec", dont_inherit=True)
    exec(code, module.__dict__)
    if not has_run_def:
        return

    entry: object = module.__dict__.get("run")
    if not callable(entry):
        raise TypeError("top-level run must be callable")
    if inspect.iscoroutinefunction(entry):
        raise TypeError("top-level run() must be synchronous, not async def")
    result: object = entry()
    if not isinstance(result, ScheduleRunResult):
        raise TypeError(
            f"schedule run() must return ScheduleRunResult, got {type(result).__name__}"
        )
    _write_result(result)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m ...script_runner <script_path>")
    try:
        _execute(sys.argv[1])
    except BaseException:
        # Match direct `python run.py` output ordering when stdout is redirected to latest.log.
        _ = sys.stdout.flush()
        raise


if __name__ == "__main__":
    main()
