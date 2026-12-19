import argparse
import asyncio
import json
import logging
import os
import random
import secrets
import signal
import sqlite3
import sys
from collections.abc import Coroutine, Mapping
from datetime import UTC, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.system_zone import system_timezone as system_timezone_of
from base.clock.system_zone import zone_name
from base.daemon.shutdown import cancel_and_drain
from base.db.sqlite.write import verify_sqlite_version
from base.host.env.boot_policy import serve_flag
from base.host.env.bootstrap import launcher_context
from base.host.env.dotenv_boot import load_meiva_env
from base.host.exit_codes import hard_exit
from base.host.net.auth import new_session_id
from base.host.system.process_supervisor import ProcessSupervisor
from base.lm.harness.claude import OAUTH_TOKEN_ENV
from base.log import guard_default_logging, install_stdlib_intercept, prepare_process_logging
from base.log.sinks import RotationPolicy, add_flat_json_sink
from base.native_process.loaded_commit import LoadedCommit
from base.native_process.os_platform import DAEMON_FD_LIMIT, Platform, raise_fd_limit
from base.paths import logs_dir
from base.paths.home import home_from_env, is_default_home_of
from services.agent_runner.browser_http.app import read_gateway_token
from services.agent_runner.browser_http.server import BrowserListenerConfig, build_browser_listener
from services.agent_runner.host_deploy import (
    default_run_subprocess,
    reap_stale_deploy_plists,
    select_deployment,
)

from ...lifecycle.boot import STDERR_ROTATE_BYTES, HostBoot, release_of
from ...lifecycle.instance import HeldInstanceLock, take_instance_lock
from ...lifecycle.stdio import rotate_stderr_file
from ..provider.host_turn import HOST_HARNESS_ENV_KEYS
from .capabilities.schedule_engine import ScheduleLaunch
from .config import (
    AgentConfig,
    read_config,
    read_local_token,
    require_directory,
    validate_http_url,
)
from .config import (
    NodeConfig as HostConfig,
)
from .peer.peer_worker import digest_local_token
from .provider_settings import linked_file_policy
from .registry.host_registry import HostRegistry
from .registry.registry_import import import_legacy_registry
from .serve.host_process import HostProcess, NativeFallbacks
from .serve.meiva_harness import MeivaHarnessConfig
from .serve.process import serve_host

_LOCAL_ENV = frozenset({"PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE"})

_log = logging.getLogger(__name__)

# meiva:note
# The host's own log, `<host home>/logs/host.jsonl`: 20 MB per file, ten rotated files, none older
# than fourteen days.
HOST_LOG_NAME = "host.jsonl"
HOST_LOG_ROTATION = RotationPolicy(size_bytes=20 * 1024 * 1024, keep=10, max_age=timedelta(days=14))


class _HostArguments(argparse.Namespace):
    home: Path
    config: Path
    managed_provider_credentials: bool
    check_managed_provider_credentials: bool
    browser_host: str
    browser_port: int | None
    web_upstream_port: int | None
    browser_origin: list[str]
    browser_session_db: Path | None
    browser_token_file: Path | None
    browser_tls_cert_file: Path | None
    browser_tls_key_file: Path | None
    external_mcp_issuer_url: str | None
    external_mcp_allow_fake_ip_webhooks: bool


def apply_external_runtime_overrides(
    config: HostConfig,
    *,
    issuer_url: str | None,
    allow_fake_ip_webhooks: bool = False,
    environ: Mapping[str, str],
) -> HostConfig:
    updates: dict[str, object] = {}
    raw_issuer = (
        issuer_url if issuer_url is not None else environ.get("MEIVA_EXTERNAL_MCP_ISSUER_URL")
    )
    if raw_issuer is not None and (issuer_url is not None or raw_issuer.strip()):
        updates["external_mcp_issuer_url"] = validate_http_url(raw_issuer)
    if allow_fake_ip_webhooks:
        updates["external_mcp_allow_fake_ip_webhooks"] = True
    raw_mem = environ.get("MEIVA_MEMORY_SEARCH_URI")
    if raw_mem is not None and raw_mem.strip():
        updates["memory_search_uri"] = validate_http_url(raw_mem)
    return config.model_copy(update=updates) if updates else config


async def _run(instance: HeldInstanceLock, process: HostProcess) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await serve_host(instance, process, stop)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            _ = loop.remove_signal_handler(sig)


def run_to_exit_code(serving: Coroutine[object, object, None]) -> int:
    """Run the host's serving coroutine to its end; return the code the process exits with.

    `asyncio.Runner`, not `asyncio.run`: closing the loop waits up to CPython's 300-second
    `THREAD_JOIN_TIMEOUT` for the default executor, and interpreter teardown then joins its
    workers without a bound. A host whose serving failed has already closed every listener, so
    that wait is a live process serving nothing (company-air, 2026-12-18: roster reads still
    ran in the executor). The runner is never closed; after the drain the caller leaves through
    `hard_exit`, like the other daemons (`base.daemon.shutdown`).
    """
    runner = asyncio.Runner()
    code = 0
    try:
        runner.run(serving)
    except Exception:
        _log.exception("Agent Host serving failed")
        code = 1
    failures = cancel_and_drain(runner)
    if failures:
        _log.error("Agent Host loop tasks failed while draining: %r", failures)
        code = 1
    return code


def _runner_provider_environment(
    config: HostConfig, environ: Mapping[str, str]
) -> Mapping[str, str]:
    if not any(
        entry.activate and entry.native is not None and entry.native.model_credentials_from_runner
        for entry in config.agents
    ):
        return {}
    if launcher_context(environ) not in {"agent", "runner"}:
        return {}
    return environ


def _managed_provider_projection(
    config: HostConfig, *, config_home: Path, host_home: Path, user_home: Path
) -> tuple[str, Mapping[str, str]]:
    if config_home == host_home or not is_default_home_of(config_home, user_home=user_home):
        raise ValueError("managed provider credentials require the installed configuration home")
    local = {"MEIVA_PROCESS_PROFILE": "agent"}
    try:
        load_meiva_env(local, home=config_home)
    except (ValueError, OSError):
        raise ValueError("the installed local configuration is unavailable") from None
    host = local.get("MEIVA_MACHINE_HOST")
    if not host or local.get("MEIVA_MACHINE_NAME") != config.node:
        raise ValueError("the installed configuration does not identify this Host node")
    if not serve_flag("MEIVA_MACHINE_SERVE_AGENT_RUNNER", local, {}):
        raise ValueError("the installed configuration does not authorize an agent runner")
    return "local", local


def _managed_projection_summary(
    config: HostConfig, host_home: Path, source: str, values: Mapping[str, str]
) -> tuple[dict[str, object], bool]:
    models = {
        model: bool(alias and values.get(alias))
        for model, alias in _native_model_keys(config, host_home).items()
    }
    claude_ready = bool(values.get(OAUTH_TOKEN_ENV))
    valid = all(models.values()) and (claude_ready or not _has_active_claude(config))
    return {
        "source": source,
        "native_model_credentials": models,
        "claude_subscription": claude_ready,
    }, valid


def _has_active_claude(config: HostConfig) -> bool:
    if config.enable_sdk and config.claude is not None:
        return True
    return any(entry.activate and entry.harness is Harness.CLAUDE_CODE for entry in config.agents)


def _native_model_keys(config: HostConfig, home: Path) -> dict[str, str | None]:
    if any(
        entry.activate and entry.native is not None and entry.native.model_credentials_from_runner
        for entry in config.agents
    ):
        from .serve.meiva_harness import managed_model_keys

        return managed_model_keys(config, home=home)
    return {}


def _selected_provider_credentials(
    config: HostConfig, home: Path, values: Mapping[str, str]
) -> dict[str, str]:
    aliases = {alias for alias in _native_model_keys(config, home).values() if alias is not None}
    if _has_active_claude(config):
        aliases.add(OAUTH_TOKEN_ENV)
    return {name: values[name] for name in aliases if name in values}


def _harness_environment(
    config: HostConfig,
    user_home: Path,
    environ: Mapping[str, str],
    managed_projection: Mapping[str, str] | None,
) -> dict[str, str]:
    environment = {key: value for key, value in environ.items() if key in HOST_HARNESS_ENV_KEYS}
    environment["HOME"] = str(user_home)
    if managed_projection is not None:
        _ = environment.pop(OAUTH_TOKEN_ENV, None)
        if _has_active_claude(config) and (subscription := managed_projection.get(OAUTH_TOKEN_ENV)):
            environment[OAUTH_TOKEN_ENV] = subscription
    return environment


def build_schedule_environment(
    environment: Mapping[str, str], *, home: Path, node: str
) -> dict[str, str]:
    schedule_environment = {key: value for key, value in environment.items() if key in _LOCAL_ENV}
    schedule_environment.update(HOME=str(home), MEIVA_HOME=str(home), MEIVA_MACHINE_NAME=node)
    return schedule_environment


def _browser_listener(
    args: _HostArguments,
    *,
    home: Path,
    fallback_token_digest: str,
    commit_sha: str | None = None,
    web_upstream_port: int | None = None,
) -> BrowserListenerConfig | None:
    if args.browser_port is None:
        return None
    token_digest = (
        fallback_token_digest
        if args.browser_token_file is None
        else digest_local_token(read_gateway_token(home, args.browser_token_file))
    )
    session_db = (
        args.browser_session_db
        if args.browser_session_db is not None
        else home / "state" / "node-browser-sessions.sqlite3"
    )
    return build_browser_listener(
        host=args.browser_host,
        port=args.browser_port,
        token_digest=token_digest,
        mint_session=lambda: new_session_id(random.SystemRandom()),
        browser_origins=tuple(args.browser_origin),
        session_db_path=session_db,
        tls_cert_file=args.browser_tls_cert_file,
        tls_key_file=args.browser_tls_key_file,
        commit_sha=commit_sha,
        web_upstream_port=web_upstream_port,
    )


def _reap_stale_deploys(
    *, home: Path, user_home: Path, node: str, uid: int, supervisor: ProcessSupervisor
) -> None:
    if sys.platform != "darwin":
        return
    try:
        _ = reap_stale_deploy_plists(
            host_home=home,
            user_home=user_home,
            node=node,
            uid=uid,
            supervisor=supervisor,
        )
    except Exception:
        _log.warning("Failed to reap stale deploy launchd plists", exc_info=True)


def _meiva_harness_configs(
    config: HostConfig,
    home: Path,
    schedule_environment: Mapping[str, str],
    runner_provider_environment: Mapping[str, str],
    timezone: str,
) -> Mapping[UUID, MeivaHarnessConfig]:
    if not any(entry.activate and entry.native is not None for entry in config.agents):
        return {}
    from .serve.meiva_harness import meiva_harness_configs

    return meiva_harness_configs(
        config,
        home=home,
        executable=sys.executable,
        environ=schedule_environment,
        rng=random.SystemRandom(),
        runner_provider_environment=runner_provider_environment,
        timezone=timezone,
        darwin=sys.platform == "darwin",
    )


def _build_meiva_fallback(
    entry: AgentConfig,
    *,
    config: HostConfig,
    home: Path,
    schedule_environment: Mapping[str, str],
    timezone: str,
    runner_provider_environment: Mapping[str, str],
) -> MeivaHarnessConfig | None:
    from .serve.meiva_harness import meiva_harness_configs

    built = meiva_harness_configs(
        config.model_copy(update={"agents": [entry]}),
        home=home,
        executable=sys.executable,
        environ=schedule_environment,
        rng=random.SystemRandom(),
        runner_provider_environment=runner_provider_environment,
        timezone=timezone,
        darwin=sys.platform == "darwin",
    ).get(entry.agent)
    return None if built is None or built.model_unavailable_reason is not None else built


def build_arg_parser(*, exit_on_error: bool = True) -> argparse.ArgumentParser:
    """The host command line; the deploy cutover derives and checks host plists with it."""
    parser = argparse.ArgumentParser(
        description="Run a MetaHarness Agent Host.", exit_on_error=exit_on_error
    )
    _ = parser.add_argument("--home", type=Path, required=True, help="Absolute node home")
    _ = parser.add_argument(
        "--config", type=Path, required=True, help="Node JSON config in the node home"
    )
    _ = parser.add_argument(
        "--managed-provider-credentials",
        action="store_true",
        help="Use this installation's local authority or its authorized offline runner mirror",
    )
    _ = parser.add_argument(
        "--check-managed-provider-credentials",
        action="store_true",
        help="Report credential availability without starting the Agent Host or its providers",
    )
    _ = parser.add_argument("--browser-host", default="127.0.0.1")
    _ = parser.add_argument("--browser-port", type=int, default=None)
    _ = parser.add_argument(
        "--web-upstream-port",
        type=int,
        default=None,
        help="Serve the web console on the browser port by proxying it from this loopback port",
    )
    _ = parser.add_argument("--browser-origin", action="append", default=[])
    _ = parser.add_argument("--browser-session-db", type=Path, default=None)
    _ = parser.add_argument("--browser-token-file", type=Path, default=None)
    _ = parser.add_argument("--browser-tls-cert-file", type=Path, default=None)
    _ = parser.add_argument("--browser-tls-key-file", type=Path, default=None)
    _ = parser.add_argument("--external-mcp-issuer-url", default=None)
    _ = parser.add_argument(
        "--external-mcp-allow-fake-ip-webhooks",
        action="store_true",
        help="Allow DNS-resolved 198.18.0.0/15 TUN fake-IP targets for external MCP webhooks",
    )
    return parser


# meiva:note
# The start of this process, before anything else it does. A serving host rotates an oversized
# launchd stderr file, then opens
# `<host home>/logs/host.jsonl`: from then on every log record goes to that file and none to stderr,
# which keeps only crash output (an uncaught traceback, faulthandler). The file opens before the
# first record, so no startup record needs buffering. `--check-managed-provider-credentials` is a
# one-shot report for its caller, not a host start: it opens no host log and its records stay on
# its stderr.
def _start(args: _HostArguments, home: Path) -> LoadedCommit:
    serving = not args.check_managed_provider_credentials
    rotated = None
    if serving:
        rotated = rotate_stderr_file(STDERR_ROTATE_BYTES)
    image = LoadedCommit.capture()
    if not serving:
        guard_default_logging()
        logging.basicConfig(level=logging.INFO)
        return image
    boot = HostBoot(uuid4().hex, release_of(image.source_root, image.sha))
    prepare_process_logging()
    _ = add_flat_json_sink(
        logs_dir(home=home) / HOST_LOG_NAME,
        fields={"boot_id": boot.boot_id, "home": str(home), "release": boot.release},
        rotation=HOST_LOG_ROTATION,
    )
    install_stdlib_intercept()
    _log.info("Agent Host starting: boot %s, release %s", boot.boot_id, boot.release)
    if rotated is not None:
        _log.info("Rotated the oversized stderr file to %s", rotated)
    _log.info("Open-file soft limit: %d", raise_fd_limit(DAEMON_FD_LIMIT))
    return image


def main() -> None:
    args = _HostArguments()
    _ = build_arg_parser().parse_args(namespace=args)
    home = require_directory(args.home)
    image = _start(args, home)
    clock = Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)
    system_timezone = system_timezone_of(
        os.environ, local_zone=clock.now().astimezone().tzinfo or UTC
    )
    config = apply_external_runtime_overrides(
        read_config(args.config, home=home),
        issuer_url=args.external_mcp_issuer_url,
        allow_fake_ip_webhooks=args.external_mcp_allow_fake_ip_webhooks,
        environ=os.environ,
    )
    managed = args.managed_provider_credentials or args.check_managed_provider_credentials
    user_home = Path.home().resolve()
    source, projection = (
        _managed_provider_projection(
            config,
            config_home=home_from_env(os.environ, user_home=user_home).resolve(),
            host_home=home,
            user_home=user_home,
        )
        if managed
        else ("launcher", os.environ)
    )
    if args.check_managed_provider_credentials:
        summary, ready = _managed_projection_summary(config, home, source, projection)
        _ = sys.stdout.write(json.dumps(summary) + "\n")
        raise SystemExit(0 if ready else 1)
    input_environ = dict(projection)
    if managed:
        projection = _selected_provider_credentials(config, home, projection)
    verify_sqlite_version(sqlite3.sqlite_version_info)
    instance = take_instance_lock(home)
    try:
        imported = import_legacy_registry(
            HostRegistry(home, darwin=sys.platform == "darwin", now=clock.now), args.config
        )
        if imported.imported:
            _log.info("Imported the host.json Agent registry: %s", imported)
            config = apply_external_runtime_overrides(
                read_config(args.config, home=home),
                issuer_url=args.external_mcp_issuer_url,
                allow_fake_ip_webhooks=args.external_mcp_allow_fake_ip_webhooks,
                environ=os.environ,
            )
        supervisor = select_deployment(
            platform=Platform.current().system,
            run_subprocess=default_run_subprocess,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        _reap_stale_deploys(
            home=home,
            user_home=user_home,
            node=config.node,
            uid=os.geteuid(),
            supervisor=supervisor,
        )
        token_digest = digest_local_token(read_local_token(config.local_token_file, home=home))
        browser = _browser_listener(
            args,
            home=home,
            fallback_token_digest=token_digest,
            commit_sha=image.sha,
            web_upstream_port=(
                args.web_upstream_port
                if args.web_upstream_port is not None
                else config.web_upstream_port
            ),
        )
        environment = _harness_environment(
            config, user_home, os.environ, projection if managed else None
        )
        schedule_environment = build_schedule_environment(environment, home=home, node=config.node)
        runner_keys = projection if managed else _runner_provider_environment(config, os.environ)
        meiva_harness = _meiva_harness_configs(
            config,
            home,
            schedule_environment,
            runner_keys,
            zone_name(system_timezone),
        )
        # meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
        os.environ.clear()
        os.environ.update(schedule_environment)
        process = HostProcess(
            config,
            image,
            token_digest,
            environment,
            sys.platform == "darwin",
            clock,
            ScheduleLaunch(Path(sys.executable), schedule_environment, image.source_root),
            os.geteuid(),
            os.getpid(),
            meiva_harness,
            lambda: secrets.token_hex(32),
            managed_claude_credentials=managed,
            linked_files=linked_file_policy(
                config, home, user_home, args.config, darwin=sys.platform == "darwin"
            ),
            browser=browser,
            user_home=user_home,
            config_path=args.config.resolve(),
            system_timezone=system_timezone,
            input_environ=input_environ,
            native_fallbacks=NativeFallbacks(
                partial(
                    _build_meiva_fallback,
                    config=config,
                    home=home,
                    schedule_environment=schedule_environment,
                    timezone=zone_name(system_timezone),
                    runner_provider_environment=runner_keys,
                )
            ),
            supervisor=supervisor,
        )
        code = run_to_exit_code(_run(instance, process))
    finally:
        instance.close()
    hard_exit(code)


if __name__ == "__main__":
    main()
