"""Register media for delivery through the exec turn's state update.

`meiva.self.attach` appends each registration to `meiva.state_update["attach"]`; the exec node takes
the entries out of the delta it commits, validates them, parks them in the `attach` channel of the
checkpointed state and turns them into one media message appended right after the exec output of the
registering turn. The SDK keeps no buffer of its own.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.harness.arp.jsonl import ModelFacts
from base.host.boundary.json_values import is_object_dict
from base.host.env.agent_env import host_schedule_sdk_socket_from
from base.paths.expand import expand_home
from base.paths.home import home_from_env, user_home
from meiva.sdk_surface.context.process import process_context
from meiva.sdk_surface.context.validation import peer_target
from meiva.sdk_surface.operations.attachments.attach_model import running_model
from meiva.sdk_surface.operations.attachments.attach_plan import (
    ATTACH_CHANNEL,
    OUTSIDE_TURN_MESSAGE,
    appended_channel,
    resolve_in,
)
from meiva.sdk_surface.operations.attachments.attach_request import (
    FileFacts,
    decide_media,
    file_facts,
    prepare_media,
    registers_in_turn,
)
from meiva.support.host_sdk import (
    HostSDKClient,
    HostSDKError,
    HostSDKTransportError,
    host_sdk_client,
)


# meiva:note
# The facts of the file `candidate` names, read from the file system: its resolved path and its
# stat. A path that cannot be stat'ed has none.
def _probe(candidate: Path) -> FileFacts:
    resolved = candidate.resolve()
    try:
        st = resolved.stat()
    except OSError:
        return file_facts(resolved, mode=None, size=0)
    return file_facts(resolved, mode=st.st_mode, size=st.st_size)


# meiva:note
# One media registration over explicit inputs: the pure gate and validation, the pure home
# expansion, the file facts (the only read) and then the pure decision. `base` is the directory a
# relative `path` resolves against, `user_home` the home `~` expands against, `model` the agent's
# resolved model and `in_turn` whether this process runs an exec turn. Returns the entry to record
# or raises the refusal `attach_plan` chose.
def plan_media(
    path: str | Path,
    *,
    label: str | None,
    base: Path,
    user_home: Path,
    catalog: ModelFacts,
    model: str,
    in_turn: bool,
) -> tuple[str, str | None]:
    request = prepare_media(path, label=label, catalog=catalog, model=model, in_turn=in_turn)
    candidate = resolve_in(base, expand_home(request.path, user_home=user_home))
    return decide_media(request, _probe(candidate))


# meiva:note
# Append one registration to the exec turn's state-update dict, the channel the exec node takes
# the entries out of. `update` is that dict (anything else is a framework bug and raises).
def record_media(update: object, entry: tuple[str, str | None]) -> None:
    if not is_object_dict(update):
        raise TypeError(
            f"meiva.state_update must stay a dict, got {type(update).__name__} (attachment)"
        )
    update[ATTACH_CHANNEL] = appended_channel(update.get(ATTACH_CHANNEL, []), *entry)


# meiva:note
# `meiva.self.attach` as the process sees it: read the catalog, the model, the turn and the
# state-update slot once, then register. `base` is the caller's workspace directory and
# `user_home` the home it read for `~`.
def register(path: str | Path, *, label: str | None, base: Path, user_home: Path) -> None:
    from meiva.sdk_surface.context import settings as sdk_settings

    if not registers_in_turn(in_exec_turn=process_context.in_exec_turn()):
        raise RuntimeError(OUTSIDE_TURN_MESSAGE)
    catalog = sdk_settings.model_catalog()
    entry = plan_media(
        path,
        label=label,
        base=base,
        user_home=user_home,
        catalog=catalog,
        model=running_model(sdk_settings.agent_model(), catalog=catalog),
        in_turn=True,
    )
    record_media(process_context.get_state_update(), entry)


# meiva:note
# The environment that names this process's host sockets: the bound context's recorded launch
# environment when it carries one (the exec child, an attachment, a test's context), else the
# process's own, for a bare script that has bound nothing yet.
def host_process_environ() -> Mapping[str, str]:
    bound = process_context.ambient_context()
    if bound is not None and bound.environ is not None:
        return bound.environ
    return os.environ


def host_client() -> HostSDKClient | None:
    return host_sdk_client(host_process_environ())


# meiva:note
# Whether this is a tool process of an external harness, such as its shell: the Host gave it the
# SDK socket, but no context is bound. The Meiva Harness's exec child binds one, and a script or
# schedule an agent launches builds one from the id in its environment.
def is_external_tool_process() -> bool:
    return process_context.ambient_context() is None and host_client() is not None


# meiva:note
# The Meiva home a tool process of an external harness works in, which its environment names;
# `None` in any other process, whose bound context carries the home.
def external_tool_home() -> Path | None:
    if not is_external_tool_process():
        return None
    return home_from_env(host_process_environ(), user_home=user_home())


# meiva:note
# The workspace of an external harness tool process, read from its host SDK identity. When the
# socket is unreachable (e.g. an offline probe with no listener), returns `None` so global skills
# under `MEIVA_HOME/skills/` remain readable; protocol and refusal errors still propagate.
def external_tool_workspace() -> Path | None:
    client = host_client()
    if client is None or process_context.ambient_context() is not None:
        return None
    try:
        return client.identity().workspace
    except HostSDKTransportError:
        return None


# meiva:note
# The host SDK client an SDK call that exists only on a host needs; outside a host-launched
# process there is no capability to reach, so the call fails before it does anything. A host
# schedule process holds only the schedule socket, which serves only schedule-process
# reserve/send: an agent-socket call from it is refused by name rather than dialled.
def require_host_client(operation: str) -> HostSDKClient:
    client = host_client()
    if client is not None:
        return client
    if host_schedule_sdk_socket_from(host_process_environ()) is not None:
        raise RuntimeError(f"{operation} is not available to host schedule processes")
    raise RuntimeError(f"{operation} requires an active node host SDK socket")


def node_schedule_client() -> HostSDKClient | None:
    configured = host_schedule_sdk_socket_from(host_process_environ())
    if configured is None:
        return None
    if not configured:
        raise HostSDKError("this host schedule has no SDK authority")
    return HostSDKClient(Path(configured))


def send_schedule_message(
    target: object,
    content: str,
    *,
    operation_key: str | None,
    delivery: InboxDelivery | None = None,
    fresh_key: str,
) -> bool:
    client = node_schedule_client()
    if client is None:
        return False
    if operation_key is not None:
        raise ValueError("schedule messages do not choose an operation key")
    if delivery is not None:
        raise ValueError("schedule messages do not choose delivery")
    client.send_from_schedule(peer_target(target, "agent_id"), content, operation_key=fresh_key)
    return True
