# meiva:note
# Assemble the canonical application roster at use-time. Declaration consumers use
# the light package door; full roster callers load its service-specific observers.
from __future__ import annotations

import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from base.cluster import frontend_service_cmd
from base.cluster.listener_plan import TcpBind
from base.cluster.machine import MachineIdentityReader, MachineRoles
from base.cluster.port_preflight import resolve_go_tcp_bind
from base.config import get_field
from base.daemon.endpoints import ServiceEndpoints
from base.daemon.health import DaemonProbe
from base.host.boundary.untyped import object_of
from base.native_process.stop_timing import HOST_STOP_CEILING_S
from base.paths import otel_collector_active_config, otel_collector_binary, run_dir
from services.supervision.roster import plugin_services
from services.supervision.roster.embeddinggemma_settings import embeddinggemma_settings
from services.supervision.roster.embeddinggemma_unit import embeddinggemma_service
from services.supervision.roster.field_values import optional_text, text, texts, whole
from services.supervision.roster.gate_plan import GateSettings
from services.supervision.roster.healthz import healthz_daemon
from services.supervision.roster.listeners import collector_binds
from services.supervision.roster.service_spec import AGENT_RUNNER, BOTH, GATEWAY, ServiceSpec

_TEMPO_STOP_CEILING_S = 45.0


@dataclass(frozen=True)
class FrontendBuildInputs:
    gateway_port: int
    browser_origins: tuple[str, ...]


def frontend_build_inputs() -> FrontendBuildInputs:
    return FrontendBuildInputs(
        gateway_port=whole(setting("gateway_port"), "gateway_port"),
        browser_origins=texts(setting("browser_origins"), "browser_origins"),
    )


# meiva:note
# One setting by name, untyped; the readers in `field_values` check the type it declares.
def setting(name: str) -> object:
    return object_of(get_field, name)


# meiva:note
# The settings the roster's gates read, collected once here: this assembly is the roster's one
# settings reader, and `spec.gate_reason` takes the value instead of reading configuration when a
# gate is asked.
def gate_settings() -> GateSettings:
    return GateSettings.from_fields(get_field)


# meiva:note
# Import the frontend's application HTTP observer only when its probe runs; `port` is the
# application port the roster resolved when it was built.
def frontend_probe(port: int) -> DaemonProbe:
    from services.supervision.healthchecks.frontend import probe_frontend_at

    return probe_frontend_at(port)


# meiva:note
# Import the headed browser's profile-and-listener observer only when it runs.
# The browser domain owns those identity facts; the roster does not restate them. `port` is
# the CDP port and the Chrome profile directory the roster resolved when it was built.
def browser_probe(port: int, profile: Path) -> DaemonProbe:
    from services.supervision.healthchecks.browser import browser_probe as observe

    return observe(port, profile)


# meiva:note
# Capture ports, URLs and memory-search inputs at roster construction. Root builds
# this roster once at startup; persisted config changes require process restart.
# The gateway, agent-runner and shared groups retain their concatenation order.
def build_services(
    *,
    plugins: tuple[ServiceSpec, ...] | None = None,
    plugin_dirs: Mapping[str, Path] | None = None,
    home: Path,
    machine: MachineIdentityReader | None = None,
    roles: MachineRoles | None = None,
) -> tuple[ServiceSpec, ...]:

    from services.agent_runner.pty_sessions import shutdown_budget as pty_sessions_budget
    from services.derived.embeddinggemma.probe import probe_embeddinggemma
    from services.desktop.browser import shutdown_budget as browser_mcp_budget
    from services.desktop.browser.profile import profile_dir
    from services.entrypoints.gate.daemon import app_port, entry_port
    from services.supervision.healthchecks.gate import probe as probe_gate
    from services.supervision.healthchecks.memory_search import memory_search_probe
    from services.supervision.healthchecks.otel_collector import probe_collector_at
    from services.supervision.healthchecks.protocol_probe import probe as probe_protocol

    endpoints = ServiceEndpoints.from_fields(get_field, runtime=run_dir(home))
    _fe_port = app_port()
    _entry_port = entry_port()
    _fe_url = f"http://localhost:{_fe_port}"
    memory_search_port = whole(setting("memory_search_port"), "memory_search_port")
    memory_search_uri = text(setting("memory_search_uri"), "memory_search_uri")
    embedding_backend = text(setting("embedding_backend"), "embedding_backend")
    embedding_revision = optional_text(
        setting("embeddinggemma_revision"), "embeddinggemma_revision"
    )
    frontend_inputs = frontend_build_inputs()
    gateway_port = frontend_inputs.gateway_port
    browser_origins = frontend_inputs.browser_origins
    browser_cdp_port = whole(setting("browser_cdp_port"), "browser_cdp_port")
    browser_profile = profile_dir(home)
    telemetry_otlp_port = whole(setting("telemetry_otlp_port"), "telemetry_otlp_port")
    collector_config = otel_collector_active_config(home)
    probe_protocol_service = partial(probe_protocol, home=home, browser_cdp_port=browser_cdp_port)

    def machine_host() -> str:
        if machine is not None:
            return machine.host()
        return text(setting("machine_host"), "machine_host").strip() or "localhost"

    gateway_services = (
        ServiceSpec(
            session="gate",
            cmd=".venv/bin/python -m services.entrypoints.gate.daemon",
            capabilities=GATEWAY,
            requires_db=False,
            curl_url=f"http://127.0.0.1:{_entry_port}/__meiva/healthz",
            listen_binds=lambda: (TcpBind("0.0.0.0", _entry_port),),  # noqa: S104
            identity_probe=partial(probe_gate, home=home),
            healthcheck_module="services.supervision.healthchecks.gate",
            # meiva:note
            # The gate names its home in /__meiva/healthz, so a foreign gate occupying the
            # entry port can be identified before this unit launches.
            home_healthz=True,
        ),
        # meiva:note
        # The memory indexer connects to its selected backend at cold start. Declare
        # memory-search first so storage is ready before plugin-contributed indexing.
        ServiceSpec(
            session="memory-search",
            cmd=".venv/bin/python -m services.derived.memory_search.daemon",
            capabilities=GATEWAY,
            requires_db=False,
            # meiva:note
            # The numpy backend keeps an in-memory matrix and npz store. A Postgres
            # outage must not block the memory-search service that uses that backend.
            tcp_port=memory_search_port,
            listen_binds=lambda: (TcpBind("127.0.0.1", memory_search_port),),
            identity_probe=partial(
                memory_search_probe,
                uri=memory_search_uri,
                embedding_name=embedding_backend,
                embedding_revision=embedding_revision,
            ),
            healthcheck_module="services.supervision.healthchecks.memory_search",
        ),
        ServiceSpec(
            session="frontend",
            # meiva:note
            # The frontend command has one owner, including build-time NEXT_PUBLIC values
            # and exec handover. Derive it here rather than duplicating a launch string.
            cmd=frontend_service_cmd(
                _fe_port,
                gateway_port=gateway_port,
                browser_origins=browser_origins,
            ),
            capabilities=GATEWAY,
            requires_db=False,
            # meiva:note
            # Next.js reaches data through the gateway HTTP API. It can remain up during
            # a database outage to show that outage to the operator.
            curl_url=_fe_url,
            listen_binds=lambda: (TcpBind("127.0.0.1", _fe_port),),
            identity_probe=partial(frontend_probe, _fe_port),
            healthcheck_module="services.supervision.healthchecks.frontend",
        ),
    )

    agent_runner_services = (
        healthz_daemon(
            "agent-host",
            home=home,
            endpoints=endpoints,
            module="services.agent_runner.agent_host.daemon",
            capabilities=AGENT_RUNNER,
            # meiva:note
            # The agent host runs the kernel in-process. A runner profile removes the
            # agent settings it needs, so this unit requires an explicit agent profile.
            profile="agent",
            requires_db=False,
            stop_ceiling_s=HOST_STOP_CEILING_S,
            term_leader_only=True,
        ),
        # meiva:note
        # The capability/config gate decides whether this host can run headed Chrome.
        # Readiness still needs the browser domain to prove profile and listener identity;
        # a CDP HTTP response alone does not establish ownership.
        ServiceSpec(
            session="browser",
            cmd=".venv/bin/python -m services.desktop.browser.daemon",
            capabilities=AGENT_RUNNER,
            requires_db=False,
            # meiva:note
            # Headed Chrome has no database dependency. Root must keep reviving it during
            # a database outage, when the browser may be needed for recovery.
            curl_url=f"http://127.0.0.1:{browser_cdp_port}/json/version",
            listen_binds=lambda: (TcpBind("127.0.0.1", browser_cdp_port),),
            identity_probe=partial(browser_probe, browser_cdp_port, browser_profile),
            healthcheck_module="services.supervision.healthchecks.browser",
        ),
        # meiva:note
        # This machine-local multiplexer owns a Unix socket plus CDP, with no database.
        # Its protocol observer probes that socket rather than an HTTP/TCP substitute.
        ServiceSpec(
            session="browser-mcp",
            cmd=".venv/bin/python -m services.desktop.browser.mcp_daemon",
            capabilities=AGENT_RUNNER,
            requires_db=False,
            identity_probe=partial(probe_protocol_service, "browser-mcp"),
            healthcheck_module="services.supervision.healthchecks.browser_mcp",
            stop_ceiling_s=browser_mcp_budget.SHUTDOWN_CEILING_S,
        ),
        # meiva:note
        # Desktop actions run through the signed permissions helper.
        # The host gate requires native capability before starting it.
        ServiceSpec(
            session="computer-mcp",
            cmd=".venv/bin/python -m services.desktop.computer.mcp_daemon",
            capabilities=AGENT_RUNNER,
            requires_db=False,
            identity_probe=partial(probe_protocol_service, "computer-mcp"),
            healthcheck_module="services.supervision.healthchecks.computer_mcp",
        ),
        # meiva:note
        # One local MCP daemon multiplexes isolated client sessions and stdio children.
        # Its configuration is local mcp.json; boot and runtime need no database.
        ServiceSpec(
            session="mcp-daemon",
            cmd=".venv/bin/python -m services.entrypoints.mcp_daemon",
            capabilities=AGENT_RUNNER,
            requires_db=False,
            identity_probe=partial(probe_protocol_service, "mcp-daemon"),
            healthcheck_module="services.supervision.healthchecks.mcp_daemon",
        ),
    )

    both_services: tuple[ServiceSpec, ...] = (
        # meiva:note
        # A shell session outlives its agent, agent host and gateway. This local PTY
        # owner keeps sessions in a socket and ledger, independent of the database;
        # explicit stop closes sessions and writes their owners notices.
        ServiceSpec(
            session="pty-sessions",
            cmd=".venv/bin/python -m services.agent_runner.pty_sessions.daemon",
            capabilities=BOTH,
            requires_db=False,
            api_access_from_host=True,
            identity_probe=partial(probe_protocol_service, "pty-sessions"),
            stop_ceiling_s=pty_sessions_budget.SHUTDOWN_CEILING_S,
        ),
        # meiva:note
        # Each machine sends traces to its local sidecar. Gateway collectors reach
        # loopback backends; runner collectors relay to authenticated private ingress.
        # Bounded queues buffer or shed during an outage without a database dependency.
        ServiceSpec(
            session="otel-collector",
            cmd=shlex.join(
                [
                    str(otel_collector_binary(home)),
                    "--config",
                    str(collector_config),
                ]
            ),
            config_inputs=(collector_config,),
            capabilities=BOTH,
            requires_db=False,
            # meiva:note
            # The observer posts a valid empty OTLP ExportTraceServiceRequest: a listening
            # TCP port alone does not prove the collector protocol is ready.
            tcp_port=telemetry_otlp_port,
            listen_binds=lambda: collector_binds(
                home=home,
                roles=roles,
                host=machine_host(),
                ingress_port=telemetry_otlp_port,
                metrics_port=whole(
                    setting("otel_collector_metrics_port"), "otel_collector_metrics_port"
                ),
            ),
            identity_probe=partial(probe_collector_at, telemetry_otlp_port),
            healthcheck_module="services.supervision.healthchecks.otel_collector",
        ),
        embeddinggemma_service(
            embeddinggemma_settings(get_field),
            self_host=machine_host(),
            probe=probe_embeddinggemma,
        ),
    )

    from base.telemetry.lgtm_local import (
        BACKENDS,
        HEALTH_PATHS,
        LgtmSettings,
        backend_binds,
        backend_urls,
        service_argv,
        service_input_paths,
    )
    from services.supervision.healthchecks.lgtm import probe_backend, probe_tempo

    observability = LgtmSettings.from_fields(get_field)
    urls = backend_urls(observability)

    def native_binds(name: str) -> tuple[TcpBind, ...]:
        return tuple(resolve_go_tcp_bind(bind) for bind in backend_binds(name, observability))

    observability_services = tuple(
        ServiceSpec(
            session=name,
            cmd=("exec " if name == "tempo" else "")
            + shlex.join(service_argv(home, name, observability)),
            config_inputs=service_input_paths(home, name),
            capabilities=frozenset({"gateway", "agent-runner", "observability-station"}),
            requires_db=False,
            curl_url=None if name == "tempo" else urls[name] + HEALTH_PATHS[name],
            listen_binds=partial(native_binds, name),
            identity_probe=(
                partial(probe_tempo, home=home, observability=observability)
                if name == "tempo"
                else partial(probe_backend, name, urls=urls)
            ),
            healthcheck_module="services.supervision.healthchecks.lgtm",
            stop_ceiling_s=_TEMPO_STOP_CEILING_S if name == "tempo" else None,
            term_leader_only=name == "grafana",
            # meiva:link docs/history/2026-12-10/sidecar-output-and-readiness.md
            startup_grace_s=180.0 if name == "loki" else None,
        )
        for name in BACKENDS
    )
    core = gateway_services + agent_runner_services + both_services + observability_services

    # meiva:note
    # Append plugin declarations after core groups. Session-name collisions fail
    # fast because root supervision and status derive their keys from the session.
    plugin = (
        plugin_services.plugin_services(plugin_dirs=plugin_dirs, home=home, endpoints=endpoints)
        if plugins is None
        else plugins
    )
    plugin_services.assert_unique_sessions(core, plugin)
    return core + plugin
