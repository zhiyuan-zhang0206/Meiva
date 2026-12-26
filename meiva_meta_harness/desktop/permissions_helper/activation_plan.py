# meiva:note
# What bringing up the permissions helper decides, as functions of values.
#
# `lifecycle.py` reads the facts (is the job loaded, did the plist change, what did the helper
# answer to a ping) and performs the effects (write the plist, `launchctl bootstrap`, ping).
# Every judgment between them is here: whether an activation may proceed or must refuse, what a
# ping answer means, what the LaunchAgent plist contains, which plists race our socket, and
# whether a socket path fits macOS.

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypeGuard

from base.host.env.process_lifecycle import ProcessKind, unit_lifecycle
from base.host.env.processes import ProcessHomes, process_environment

__all__ = [
    "HELPER_PING_ATTEMPTS",
    "HELPER_PING_SETTLE_S",
    "Activation",
    "HelperBuildDrift",
    "activation_plan",
    "evaluate_build_drift",
    "helper_plist",
    "is_foreign_label_job",
    "should_converge_helper_on_deploy",
    "socket_path_too_long",
]

# meiva:note
# A freshly bootstrapped helper needs a moment before its socket answers: ping this many times,
# this many seconds apart, before calling it unresponsive.
HELPER_PING_ATTEMPTS = 10
HELPER_PING_SETTLE_S = 0.5

# meiva:note
# Darwin `sockaddr_un.sun_path` has 104 bytes including the terminating NUL.
_MAX_SOCKET_PATH_BYTES = 103


@dataclass(frozen=True, slots=True)
class HelperBuildDrift:
    installed_source_hash: str | None
    expected_source_hash: str

    @property
    def helper_outdated(self) -> bool:
        return self.installed_source_hash != self.expected_source_hash


def evaluate_build_drift(
    state: Mapping[str, object] | None, expected_hash: str
) -> HelperBuildDrift:
    installed = state.get("source_hash") if state is not None else None
    return HelperBuildDrift(installed if isinstance(installed, str) else None, expected_hash)


def should_converge_helper_on_deploy(
    *, platform: str, default_home: bool, installed: bool, has_keychain: bool
) -> bool:
    """Automatic starts may provision the default home only."""
    return platform == "darwin" and (default_home or installed or has_keychain)


# meiva:note
# What an activation does: refuse with `refusal`, or (no refusal) bootstrap the job when
# `bootstrap` is set and otherwise only observe the loaded one.
@dataclass(frozen=True)
class Activation:
    refusal: str | None
    bootstrap: bool


# meiva:note
# The low-level installer only observes loaded jobs. Reconciliation owns the
# separate decision to retire and replace a job after the staged build verifies.
def activation_plan(*, loaded: bool, plist_changed: bool, rebuilt: bool) -> Activation:
    if loaded and (plist_changed or rebuilt):
        return Activation(
            refusal=(
                "loaded helper differs from the requested artifact or job; stop and unregister "
                "this home's helper from outside its process tree before activating the replacement"
            ),
            bootstrap=False,
        )
    return Activation(refusal=None, bootstrap=not loaded)


# meiva:note
# The LaunchAgent plist of this home's helper job: lifecycle keys and the closed environment come
# from the process owner; the launch facts name the socket.
def helper_plist(
    *,
    label: str,
    executable: str,
    log: str,
    socket: str,
    homes: ProcessHomes,
) -> dict[str, object]:
    environment = process_environment(
        ProcessKind.PERMISSIONS_HELPER,
        environ={},
        homes=homes,
        launch_facts={
            "MEIVA_PERMISSIONS_HELPER_SOCKET": socket,
        },
    )
    return {
        "Label": label,
        "ProgramArguments": [executable],
        "EnvironmentVariables": environment,
        **unit_lifecycle(ProcessKind.PERMISSIONS_HELPER),
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def _is_str_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


# meiva:note
# Whether a parsed LaunchAgent plist is a job under a label other than `label` that pins this
# cluster's `socket`: it races our own job for the same socket. Other clusters' jobs pin their
# own sockets and are not foreign.
def is_foreign_label_job(plist: Mapping[str, object], *, label: str, socket: str) -> bool:
    if plist.get("Label") == label:
        return False
    env = plist.get("EnvironmentVariables")
    if not _is_str_dict(env):
        return False
    return env.get("MEIVA_PERMISSIONS_HELPER_SOCKET") == socket


# meiva:note
# Whether an IPC socket path (as the bytes the OS sees) is too long for macOS.
def socket_path_too_long(path_bytes: bytes) -> bool:
    return len(path_bytes) > _MAX_SOCKET_PATH_BYTES
