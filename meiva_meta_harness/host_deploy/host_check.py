"""Whether the Host of one home serves, and whether an update may end with what it says.

A start asks only for the core. An update asks for more, once after its restarts and once at its very
end, and both times it asks the same.
"""

from pathlib import Path

from base.api_contracts.host.health import HOST_NAME, HostHealth

from .contracts import HealthProbe

_TIMEOUT_S = 2.0


def host_health(probe: HealthProbe, *, port: int, home: Path) -> HostHealth | None:
    """One probe of the control port; None unless the Host of `home` is what answers there."""
    health = probe(f"http://127.0.0.1:{port}/healthz", _TIMEOUT_S)
    if health is None or health.name != HOST_NAME or Path(health.home).resolve() != home.resolve():
        return None
    return health


def require_serving(health: HostHealth | None) -> HostHealth:
    """The Host at the end of an operation. One that ended meanwhile fails the operation: the core
    is never merely degraded."""
    if health is None:
        raise RuntimeError("the Host stopped serving after it had started")
    return health


def require_updated(health: HostHealth | None, commit_sha: str) -> HostHealth:
    """A Host that serves `commit_sha` and opens the database of an Agent, if any Agent has one."""
    serving = require_serving(health)
    if serving.sha != commit_sha:
        raise RuntimeError(f"the Host serves commit {serving.sha}, not {commit_sha}")
    if serving.no_agent_database_opens:
        raise RuntimeError(
            "this release opens the database of no Agent here: "
            + "; ".join(serving.agents_left_out())
        )
    return serving
