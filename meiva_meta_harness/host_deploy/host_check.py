"""Whether the Host of one home serves, and whether an update may end with what it says.

The Host is the process that is supervised under its label, on whichever port that process answers:
`host.json` may name another port by now, and something else may answer there. A start asks for the
core of the active release. An update asks for more, once after its restarts and once at its very end,
and both times it asks the same.
"""

from dataclasses import dataclass
from pathlib import Path

from base.api_contracts.host.health import HOST_NAME, HostHealth

from .contracts import HealthProbe, SubprocessRunner
from .launchd import loopback_ports

_TIMEOUT_S = 2.0


@dataclass(frozen=True, slots=True)
class AnsweringHost:
    port: int
    health: HostHealth


def answering_host(
    pid: int | None, *, home: Path, run_subprocess: SubprocessRunner, probe: HealthProbe
) -> AnsweringHost | None:
    """What the process `pid` answers as the Host of `home`; None when it does not."""
    for port in () if pid is None else loopback_ports(pid, run_subprocess):
        health = probe(f"http://127.0.0.1:{port}/healthz", _TIMEOUT_S)
        if (
            health is not None
            and health.name == HOST_NAME
            and Path(health.home).resolve() == home.resolve()
        ):
            return AnsweringHost(port, health)
    return None


def require_serving(health: HostHealth | None) -> HostHealth:
    """The Host at the end of an operation. One that ended meanwhile fails the operation: the core
    is never merely degraded."""
    if health is None:
        raise RuntimeError("the Host stopped serving after it had started")
    return health


def require_release(health: HostHealth | None, commit_sha: str) -> HostHealth:
    """A Host that serves `commit_sha` and takes turns."""
    serving = require_serving(health)
    if serving.sha != commit_sha:
        raise RuntimeError(f"the Host serves commit {serving.sha}, not {commit_sha}")
    if serving.quiescing:
        raise RuntimeError("the Host starts no new turns: it was asked to stop")
    return serving


def require_updated(health: HostHealth | None, commit_sha: str) -> HostHealth:
    """Such a Host that also opens the database of an Agent, if any Agent has one."""
    serving = require_release(health, commit_sha)
    if serving.no_agent_database_opens:
        raise RuntimeError(
            "this release opens the database of no Agent here: "
            + "; ".join(serving.agents_left_out())
        )
    return serving
