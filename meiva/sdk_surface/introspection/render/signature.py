# meiva:note
# How a callable's signature reads in the SDK stubs, decided over the callable the renderer found:
# quoted annotations lose their quotes, an enum member `<Mode.X: 1>` shows as `Mode.X` and
# `typing.` prefixes are dropped; `(...)` for anything that is not callable or has no signature to
# read. The help renderer (`help.py`) prints what this returns.
# meiva:link meiva/docs/sdk-surface/sdk-surface.md

from __future__ import annotations

import inspect
import re


def format_signature(target: object) -> str:
    if not callable(target):
        return "(...)"
    try:
        sig = str(inspect.signature(target))
    except (ValueError, TypeError):
        return "(...)"
    sig = re.sub(
        r"""(: |-> )(?:'([^']*)'|"([^"]*)")(?=[,)= ]|$)""",
        lambda m: m.group(1) + (m.group(2) if m.group(2) is not None else m.group(3)),
        sig,
    )
    sig = re.sub(r"<(\w+(?:\.\w+)+): [^<>]*>", r"\1", sig)
    sig = sig.replace("typing.", "")
    sig = re.sub(r"(?<![\w.])builtins\.", "", sig)
    return re.sub(r"(?<![\w.])pathlib\.Path\b", "Path", sig)
