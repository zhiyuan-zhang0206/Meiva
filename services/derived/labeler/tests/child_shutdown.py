import asyncio
import signal
import sys
from types import FrameType, FunctionType
from typing import cast

from base.deploy.schema.tests.schema_gate import run_child
from services.derived.labeler import daemon


def _run_with_signal_during_health_close() -> None:
    detach = cast(FunctionType, vars(asyncio.Server)["_detach"]).__code__

    def terminate_at_detach(frame: FrameType, event: str, _arg: object) -> None:
        if event == "call" and frame.f_code is detach:
            sys.settrace(None)
            signal.raise_signal(signal.SIGTERM)

    sys.settrace(terminate_at_detach)
    daemon.main()


if __name__ == "__main__":
    if sys.argv[1:] == ["--signal-during-health-close"]:
        _run_with_signal_during_health_close()
    else:
        run_child(daemon)
