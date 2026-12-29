# meiva:note
# Run by `test_memory.py` in a clean interpreter that binds no context, as an external harness's
# Code Mode subprocess does: reads `SHARED_PATH` and `PERSONAL_PATH` and runs one `search`, printing
# each outcome (its value, or the error's type and message) as one JSON object, so the test can
# assert both the host-launched answers and the refusals outside a host.

import json
from collections.abc import Callable

import meiva


def outcome(read: Callable[[], object]) -> dict[str, str]:
    try:
        return {"value": str(read())}
    except Exception as error:
        return {"error": type(error).__name__, "message": str(error)}


print(
    json.dumps(
        {
            "shared": outcome(lambda: meiva.memory.SHARED_PATH),
            "personal": outcome(lambda: meiva.memory.PERSONAL_PATH),
            "search": outcome(lambda: [str(m.path) for m in meiva.memory.search("merge", k=2)]),
        }
    )
)
