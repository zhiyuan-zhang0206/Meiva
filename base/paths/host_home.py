# meiva:note
# The Agent Host home, distinct from the Meiva home (`base.paths.home`).
#
# The one resolver for the host home (`HOST_HOME_ENV`, else `<user_home>/.meiva/host`). It
# reads no `MEIVA_HOME`: the Meiva data root is the other home and never names the host home.
# A leading `~` expands against the `user_home` the caller read (`base.paths.expand.expand_home`),
# and a relative or `~user` path is refused.
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from base.paths.expand import expand_home

__all__ = ["HOST_HOME_ENV", "host_home"]


HOST_HOME_ENV = "MEIVA_NODE_HOME"


# meiva:note
# The Agent Host home `environ` names (the variable when set and non-empty), else
# `<user_home>/.meiva/host`. Pure: the user home is a value, so a leading `~` expands against
# the caller's home, never the process's own. A relative value would follow the working directory
# and is refused.
def host_home(environ: Mapping[str, str], *, user_home: Path) -> Path:
    raw = environ.get(HOST_HOME_ENV)
    if raw is None or not raw.strip():
        return user_home / ".meiva" / "host"
    path = expand_home(raw, user_home=user_home)
    if not path.is_absolute():
        raise ValueError(f"{HOST_HOME_ENV} must be an absolute path, got {raw!r}")
    return path
