from __future__ import annotations

import re
from typing import Final

_ARGUMENTS_RE: Final[re.Pattern[str]] = re.compile(
    r"^\targuments = \{\n(.*?)^\t\}$", re.MULTILINE | re.DOTALL
)


def parse_launchctl_arguments(output: str) -> tuple[str, ...] | None:
    """The arguments launchd loaded for a job, read from `launchctl print`; None without them.

    launchd keeps these from the moment it loaded the job, so they differ from its plist file when
    the file changed without a `bootout` and `bootstrap`.
    """
    match = _ARGUMENTS_RE.search(output)
    if match is None:
        return None
    return tuple(line.removeprefix("\t\t") for line in match.group(1).splitlines())
