import argparse
import asyncio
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

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.system_zone import system_timezone as system_timezone_of
from base.clock.system_zone import zone_name
from base.daemon.shutdown import cancel_and_drain
from base.db.sqlite.write import verify_sqlite_version
from base.host.credentials import HostCredentials, read_host_credentials
from base.host.env.agent_env import HOST_NAME_ENV
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import (
    ProcessHomes,
    external_cli_base_environment,
    process_environment,
)
from base.host.exit_codes import hard_exit
from base.host.net.auth import new_session_id
from base.host.system.process_supervisor import ProcessSupervisor
from base.log import install_stdlib_intercept, prepare_process_logging
from base.log.sinks import RotationPolicy, add_flat_json_sink
from base.native_process.loaded_commit import LoadedCommit
from base.native_process.os_platform import DAEMON_FD_LIMIT, Platform, raise_fd_limit
from base.paths import logs_dir
from base.paths.home import home_from_env
from base.paths.home import user_home as resolve_user_home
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
from ..external.meiva_harness import clean_stale_run_files
from .capabilities.memory import embedding_locator
from .capabilities.schedule_engine import ScheduleLaunch
from .config import (
    AgentConfig,
    HostConfig,
    read_config,
    read_local_token,
    require_directory,
    validate_http_url,
)
from .peer.peer_worker import digest_local_token
from .provider_settings import linked_file_policy
from .serve.host_process import HostProcess, MeivaHarnessFallbacks
from .serve.meiva_harness import MeivaHarnessConfig
from .serve.process import serve_host

_log = logging.getLogger(__name__)

# meiva:note
# The host's own log, `<host home>/logs/host.jsonl`: 20 MB per file, ten rotated files, none older
# than fourteen days.
HOST_LOG_NAME = "host.jsonl"
HOST_LOG_ROTATION = RotationPolicy(size_bytes=20 * 1024 * 1024, keep=10, max_age=timedelta(days=14))


class _HostArguments(argparse.Namespace):
    home: Path
    config: Path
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
    embedding_endpoint: str | None
    embedding_model: str | None
    embedding_revision: str | None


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
    that wait is a live process serving nothing (office-air, 2026-12-18: roster reads still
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
    user_home: Path,
    environment: Mapping[str, str],
    credentials: HostCredentials,
) -> Mapping[UUID, MeivaHarnessConfig]:
    if not any(entry.activate and entry.meiva_harness is not None for entry in config.agents):
        return {}
    from .serve.meiva_harness import meiva_harness_configs

    return meiva_harness_configs(
        config,
        home=home,
        user_home=user_home,
        executable=sys.executable,
        environment=environment,
        rng=random.SystemRandom(),
        credentials=credentials,
        credentials_uid=os.geteuid(),
        darwin=sys.platform == "darwin",
    )


def _build_meiva_fallback(
    entry: AgentConfig,
    *,
    config: HostConfig,
    home: Path,
    user_home: Path,
    environment: Mapping[str, str],
    credentials: HostCredentials,
) -> MeivaHarnessConfig | None:
    from .serve.meiva_harness import meiva_harness_configs

    built = meiva_harness_configs(
        config.model_copy(update={"agents": [entry]}),
        home=home,
        user_home=user_home,
        executable=sys.executable,
        environment=environment,
        rng=random.SystemRandom(),
        credentials=credentials,
        credentials_uid=os.geteuid(),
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
    _ = parser.add_argument("--embedding-endpoint", default=None)
    _ = parser.add_argument("--embedding-model", default=None)
    _ = parser.add_argument("--embedding-revision", default=None)
    return parser


# meiva:note
# The start of this process, before anything else it does. A serving host rotates an oversized
# launchd stderr file, then opens
# `<host home>/logs/host.jsonl`: from then on every log record goes to that file and none to stderr,
# which keeps only crash output (an uncaught traceback, faulthandler). The file opens before the
# first record, so no startup record needs buffering.
def _start(home: Path) -> LoadedCommit:
    rotated = rotate_stderr_file(STDERR_ROTATE_BYTES)
    image = LoadedCommit.capture()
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
    image = _start(home)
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
    credentials = read_host_credentials(home, config.credentials_file, uid=os.geteuid())
    if credentials.names():
        _log.info("Host credentials loaded: %s", ", ".join(credentials.names()))
    user_home = resolve_user_home().resolve()
    launch_environ = dict(os.environ)
    verify_sqlite_version(sqlite3.sqlite_version_info)
    instance = take_instance_lock(home)
    try:
        _ = clean_stale_run_files(home)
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
        timezone_name = zone_name(system_timezone)
        meiva_home = home_from_env(launch_environ, user_home=user_home)
        homes = ProcessHomes(user_home, home, meiva_home)
        external_environment = external_cli_base_environment(
            environ=launch_environ,
            homes=homes,
            launch_facts={},
        )
        meiva_harness_environment = process_environment(
            ProcessKind.MEIVA_HARNESS,
            environ=launch_environ,
            homes=homes,
            launch_facts={HOST_NAME_ENV: config.node, "TZ": timezone_name},
        )
        schedule_environment = process_environment(
            ProcessKind.SCHEDULE,
            environ=launch_environ,
            homes=homes,
            launch_facts={
                HOST_NAME_ENV: config.node,
                "TZ": timezone_name,
                "PYTHONPATH": str(image.source_root),
            },
        )
        meiva_harness = _meiva_harness_configs(
            config,
            home,
            user_home,
            meiva_harness_environment,
            credentials,
        )
        os.environ.clear()
        os.environ.update(schedule_environment)
        process = HostProcess(
            config,
            image,
            token_digest,
            external_environment,
            sys.platform == "darwin",
            clock,
            ScheduleLaunch(Path(sys.executable), schedule_environment, image.source_root),
            os.geteuid(),
            os.getpid(),
            meiva_harness,
            lambda: secrets.token_hex(32),
            linked_files=linked_file_policy(
                config, home, user_home, args.config, darwin=sys.platform == "darwin"
            ),
            browser=browser,
            user_home=user_home,
            parent_environ=schedule_environment,
            config_path=args.config.resolve(),
            system_timezone=system_timezone,
            credentials=credentials,
            embedding_locator=embedding_locator(
                endpoint=args.embedding_endpoint,
                model=args.embedding_model,
                revision=args.embedding_revision,
            ),
            meiva_harness_fallbacks=MeivaHarnessFallbacks(
                partial(
                    _build_meiva_fallback,
                    config=config,
                    home=home,
                    user_home=user_home,
                    environment=meiva_harness_environment,
                    credentials=credentials,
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
