import asyncio
import logging
import os
import random
import secrets
import signal
import sqlite3
import sys
import threading
from collections.abc import Callable, Coroutine, Mapping
from datetime import UTC, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.system_zone import system_timezone as system_timezone_of
from base.clock.system_zone import zone_name
from base.daemon.shutdown import cancel_and_drain
from base.db.sqlite.schema import SchemaVersionError
from base.db.sqlite.write import verify_sqlite_version
from base.host.env.agent_env import HOST_NAME_ENV
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import (
    ProcessHomes,
    external_cli_base_environment,
    process_environment,
)
from base.host.exit_codes import hard_exit
from base.host.net.auth import new_session_id
from base.log import install_stdlib_intercept, prepare_process_logging
from base.log.sinks import RotationPolicy, add_flat_json_sink
from base.native_process.loaded_commit import LoadedCommit
from base.native_process.os_platform import DAEMON_FD_LIMIT, Platform, raise_fd_limit
from base.paths import logs_dir
from base.paths.home import home_from_env
from base.paths.home import user_home as resolve_user_home
from meiva.support.credentials import read_host_credentials
from meiva_meta_harness.agent_host.invocation.external.meiva_harness import clean_stale_run_files
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.schedule_engine import (
    ScheduleLaunch,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    digest_local_token,
    load_registry_config,
    read_local_token,
    require_directory,
    validate_http_url,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import migrate_host_db
from meiva_meta_harness.agent_host.invocation.host_runtime.provider_settings import (
    linked_file_policy,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry_store import registry_database
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_process import (
    HostProcess,
    MeivaHarnessConfigs,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.host_stop import HOST_EXIT_S
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.launch_args import (
    HostArguments,
    build_arg_parser,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.meiva_harness import (
    MeivaHarnessConfig,
)
from meiva_meta_harness.agent_host.lifecycle.boot import STDERR_ROTATE_BYTES, HostBoot, release_of
from meiva_meta_harness.agent_host.lifecycle.fatal import report_fatal
from meiva_meta_harness.agent_host.lifecycle.instance import HeldInstanceLock
from meiva_meta_harness.agent_host.lifecycle.stdio import rotate_stderr_file
from meiva_meta_harness.browser_http.server import BrowserListenerConfig, build_browser_listener
from meiva_meta_harness.deploy_tools.composition.host_process import serve_host
from meiva_meta_harness.fleet.config import PeerConfig, read_fleet_bootstrap
from meiva_meta_harness.host.host_bootstrap import meiva_token_file
from meiva_meta_harness.host_deploy import (
    default_run_subprocess,
    select_deployment,
)

_log = logging.getLogger(__name__)

# meiva:note
# The host's own log, `<host home>/logs/host.jsonl`: 20 MB per file, ten rotated files, none older
# than fourteen days.
HOST_LOG_NAME = "host.jsonl"
HOST_LOG_ROTATION = RotationPolicy(size_bytes=20 * 1024 * 1024, keep=10, max_age=timedelta(days=14))


def apply_external_runtime_overrides(
    config: HostConfig,
    *,
    issuer_url: str | None,
    allow_fake_ip_webhooks: bool = False,
) -> HostConfig:
    updates: dict[str, object] = {}
    if issuer_url is not None:
        updates["external_mcp_issuer_url"] = validate_http_url(issuer_url)
    if allow_fake_ip_webhooks:
        updates["external_mcp_allow_fake_ip_webhooks"] = True
    return config.model_copy(update=updates) if updates else config


def _leave_unfinished(after_s: float) -> None:
    _log.error(
        "The Host still had work %.0f s after it began to stop. It leaves now, and the next Host "
        "settles the rest.",
        after_s,
    )
    hard_exit(1)


# meiva:note
# The one limit of a stop. Lanes, listeners, background tasks and the drain of the loop all wait for
# their own work without one. The timer has a thread of its own, so once it runs it needs no loop.
# Nothing disarms it: the process ends earlier when all of that is done in time. A write that is cut
# off is a transaction that never committed, as after a crash.
async def leave_in_time(stop: asyncio.Event, after_s: float) -> None:
    """End the process `after_s` seconds after `stop`, whatever still runs then."""
    _ = await stop.wait()
    timer = threading.Timer(after_s, _leave_unfinished, (after_s,))
    timer.daemon = True
    timer.start()


async def _run(instance: HeldInstanceLock, process: HostProcess, peer: PeerConfig | None) -> None:
    stop = asyncio.Event()
    leaving = asyncio.create_task(leave_in_time(stop, HOST_EXIT_S))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await serve_host(instance, process, stop, peer_config=peer)
    finally:
        # Also when serving failed: what is left to end has the same limit.
        stop.set()
        await leaving
        for sig in (signal.SIGINT, signal.SIGTERM):
            _ = loop.remove_signal_handler(sig)


def run_to_exit_code(
    serving: Coroutine[object, object, None], report: Callable[[BaseException], None]
) -> int:
    """Run the host's serving coroutine to its end; return the code the process exits with.

    `asyncio.Runner`, not `asyncio.run`: closing the loop waits up to CPython's 300-second
    `THREAD_JOIN_TIMEOUT` for the default executor, and interpreter teardown then joins its
    workers without a bound. A host whose serving failed has already closed every listener, so
    that wait is a live process serving nothing (roster reads still
    ran in the executor). The runner is never closed; after the drain the caller leaves through
    `hard_exit`, like the other daemons (`base.daemon.shutdown`).
    """
    runner = asyncio.Runner()
    code = 0
    try:
        runner.run(serving)
    except (Exception, SchemaVersionError) as error:
        report(error)
        code = 1
    failures = cancel_and_drain(runner)
    if failures:
        _log.error("Agent Host loop tasks failed while draining: %r", failures)
        code = 1
    return code


def _browser_listener(
    args: HostArguments,
    *,
    home: Path,
    token_digest: str,
    commit_sha: str | None = None,
    web_upstream_port: int | None = None,
) -> BrowserListenerConfig | None:
    if args.browser_port is None:
        return None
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
        public_port=args.public_port,
    )


def _build_meiva_harness_config(
    entry: AgentConfig,
    *,
    config: HostConfig,
    homes: ProcessHomes,
    environment: Mapping[str, str],
) -> MeivaHarnessConfig | None:
    from meiva_meta_harness.agent_host.invocation.host_runtime.serve.meiva_harness import (
        meiva_harness_configs,
    )

    return meiva_harness_configs(
        config.model_copy(update={"agents": [entry]}),
        homes=homes,
        environment=environment,
        credentials_uid=os.geteuid(),
        darwin=sys.platform == "darwin",
    ).get(entry.agent)


# meiva:note
# The start of this process, before anything else it does. A serving host rotates an oversized
# launchd stderr file, then opens
# `<host home>/logs/host.jsonl`: from then on every log record goes to that file and none to stderr,
# which keeps the line of `report_fatal` and crash output (faulthandler). The file opens before the
# first record, so no startup record needs buffering.
def _start(home: Path) -> LoadedCommit:
    rotated = rotate_stderr_file(STDERR_ROTATE_BYTES)
    image = LoadedCommit.capture()
    boot = HostBoot(uuid4().hex, release_of(Path(sys.prefix).parent, image.sha))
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
    args = HostArguments()
    _ = build_arg_parser().parse_args(namespace=args)
    report = partial(report_fatal, log_file=None)
    try:
        home = require_directory(args.home)
        image = _start(home)
        report = partial(report_fatal, log_file=logs_dir(home=home) / HOST_LOG_NAME)
        code = _serve(args, home, image, report)
    except (Exception, SchemaVersionError) as error:
        report(error)
        code = 1
    hard_exit(code)


def _serve(
    args: HostArguments, home: Path, image: LoadedCommit, report: Callable[[BaseException], None]
) -> int:
    verify_sqlite_version(sqlite3.sqlite_version_info)
    instance = HeldInstanceLock(home)
    try:
        migrate_host_db(registry_database(home), darwin=sys.platform == "darwin")
        clock = Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)
        bootstrap = read_fleet_bootstrap(args.config, home=home)
        config = apply_external_runtime_overrides(
            load_registry_config(bootstrap.local(), home=home),
            issuer_url=args.external_mcp_issuer_url,
            allow_fake_ip_webhooks=args.external_mcp_allow_fake_ip_webhooks,
        )
        credentials = read_host_credentials(home, config.credentials_file, uid=os.geteuid())
        if credentials.names():
            _log.info("Host credentials loaded: %s", ", ".join(credentials.names()))
        user_home = resolve_user_home().resolve()
        homes = ProcessHomes(user_home, home, home_from_env(os.environ, user_home=user_home))
        unit_environment = process_environment(
            ProcessKind.HOST,
            environ=os.environ,
            homes=homes,
            launch_facts={HOST_NAME_ENV: config.node},
        )
        system_timezone = system_timezone_of(
            unit_environment, local_zone=clock.now().astimezone().tzinfo or UTC
        )
        _ = clean_stale_run_files(home)
        supervisor = select_deployment(
            platform=Platform.current().system,
            run_subprocess=default_run_subprocess,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        local_token = read_local_token(meiva_token_file(home), home=home)
        token_digest = digest_local_token(local_token)
        browser = _browser_listener(
            args,
            home=home,
            token_digest=token_digest,
            commit_sha=image.sha,
            web_upstream_port=(
                args.web_upstream_port
                if args.web_upstream_port is not None
                else config.web_upstream_port
            ),
        )
        timezone_name = zone_name(system_timezone)
        external_environment = external_cli_base_environment(
            environ=unit_environment,
            homes=homes,
            launch_facts={},
        )
        meiva_harness_environment = process_environment(
            ProcessKind.MEIVA_HARNESS,
            environ=unit_environment,
            homes=homes,
            launch_facts={HOST_NAME_ENV: config.node, "TZ": timezone_name},
        )
        process = HostProcess(
            config,
            image,
            token_digest,
            external_environment,
            sys.platform == "darwin",
            clock,
            ScheduleLaunch(
                Path(sys.executable), unit_environment, image.source_root, homes, config.node
            ),
            os.geteuid(),
            os.getpid(),
            lambda: secrets.token_hex(32),
            linked_files=linked_file_policy(
                config, home, user_home, args.config, darwin=sys.platform == "darwin"
            ),
            browser=browser,
            homes=homes,
            rng=random.SystemRandom(),
            config_path=args.config.resolve(),
            system_timezone=system_timezone,
            credentials=credentials,
            meiva_harness=MeivaHarnessConfigs(
                partial(
                    _build_meiva_harness_config,
                    config=config,
                    homes=homes,
                    environment=meiva_harness_environment,
                )
            ),
            supervisor=supervisor,
            local_token=local_token,
        )
        return run_to_exit_code(_run(instance, process, bootstrap.peer), report)
    finally:
        instance.close()


if __name__ == "__main__":
    main()
