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
from collections.abc import Mapping
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.db.sqlite.write import verify_sqlite_version
from base.host.db_authority.unit import UnitCapabilityError
from base.host.env.boot_policy import serve_flag
from base.host.env.bootstrap import launcher_context
from base.host.env.dotenv_boot import load_meiva_env
from base.host.net.auth import new_session_id
from base.lm.harness.claude import OAUTH_TOKEN_ENV
from base.log import guard_default_logging
from base.native_process.loaded_commit import LoadedCommit
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL
from base.paths.home import home_from_env, is_default_home_of
from services.agent_runner.browser_http.app import read_gateway_token
from services.agent_runner.browser_http.live_labels import LiveChatLabels
from services.agent_runner.browser_http.server import BrowserListenerConfig, build_browser_listener
from services.agent_runner.host_deploy import default_run_subprocess, reap_stale_deploy_plists

from ...lifecycle.instance import HeldInstanceLock, take_instance_lock
from ..provider.host_turn import HOST_HARNESS_ENV_KEYS
from .config import NodeConfig, read_config, read_local_token, require_directory, validate_http_url
from .peer.peer_worker import digest_local_token
from .process import HostProcess, serve_host
from .provider_settings import linked_file_policy
from .registry.host_registry import HostRegistry
from .registry.registry_import import import_legacy_registry
from .sdk.schedules import ScheduleLaunch

_LOCAL_ENV = frozenset({"PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE"})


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
    live_chat_labels_file: Path | None
    external_mcp_issuer_url: str | None
    external_mcp_allow_fake_ip_webhooks: bool


def apply_external_runtime_overrides(
    config: NodeConfig,
    *,
    issuer_url: str | None,
    allow_fake_ip_webhooks: bool = False,
    environ: Mapping[str, str],
) -> NodeConfig:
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


def _runner_provider_environment(
    config: NodeConfig, environ: Mapping[str, str]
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
    config: NodeConfig, *, config_home: Path, host_home: Path, user_home: Path
) -> tuple[str, Mapping[str, str]]:
    if config_home == host_home or not is_default_home_of(config_home, user_home=user_home):
        raise ValueError("managed provider credentials require the installed configuration home")
    local = {"MEIVA_PROCESS_PROFILE": "agent"}
    try:
        _ = load_meiva_env(local, home=config_home)
    except (ValueError, OSError, UnitCapabilityError):
        raise ValueError("the installed local configuration is unavailable") from None
    host = local.get("MEIVA_MACHINE_HOST")
    if not host or local.get("MEIVA_MACHINE_NAME") != config.node:
        raise ValueError("the installed configuration does not identify this Host node")
    if not serve_flag("MEIVA_MACHINE_SERVE_AGENT_RUNNER", local, {}):
        raise ValueError("the installed configuration does not authorize an agent runner")
    return "local", local


def _managed_projection_summary(
    config: NodeConfig, host_home: Path, source: str, values: Mapping[str, str]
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


def _has_active_claude(config: NodeConfig) -> bool:
    if config.enable_sdk and config.claude is not None:
        return True
    return any(entry.activate and entry.harness is Harness.CLAUDE_CODE for entry in config.agents)


def _native_model_keys(config: NodeConfig, home: Path) -> dict[str, str | None]:
    if any(
        entry.activate and entry.native is not None and entry.native.model_credentials_from_runner
        for entry in config.agents
    ):
        from .native import managed_model_keys

        return managed_model_keys(config, home=home)
    return {}


def _selected_provider_credentials(
    config: NodeConfig, home: Path, values: Mapping[str, str]
) -> dict[str, str]:
    aliases = {alias for alias in _native_model_keys(config, home).values() if alias is not None}
    if _has_active_claude(config):
        aliases.add(OAUTH_TOKEN_ENV)
    return {name: values[name] for name in aliases if name in values}


def _harness_environment(
    config: NodeConfig,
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


# meiva:note
# The zone name a native child's clock carries: the host's system zone when it has an IANA name.
# A system zone without one (a bare offset) has no name a child can rebuild, so the child keeps
# UTC instants and says so in its timestamps rather than guessing a region.
def child_timezone_name(system_timezone: str | tzinfo) -> str:
    return system_timezone if isinstance(system_timezone, str) else "UTC"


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
    labels = (
        None
        if args.live_chat_labels_file is None
        else LiveChatLabels.load(home, args.live_chat_labels_file, euid=os.geteuid())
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
        live_chat_labels=labels,
        tls_cert_file=args.browser_tls_cert_file,
        tls_key_file=args.browser_tls_key_file,
        commit_sha=commit_sha,
        web_upstream_port=web_upstream_port,
    )


def _reap_stale_deploys(*, home: Path, user_home: Path, node: str, uid: int) -> None:
    if sys.platform != "darwin":
        return
    try:
        _ = reap_stale_deploy_plists(
            host_home=home,
            user_home=user_home,
            node=node,
            uid=uid,
            run_subprocess=default_run_subprocess,
        )
    except Exception:
        logging.getLogger(__name__).warning(
            "Failed to reap stale deploy launchd plists", exc_info=True
        )


def resolve_system_timezone(
    environ: Mapping[str, str],
    now: datetime,
    *,
    localtime_path: str = "/etc/localtime",
) -> str | tzinfo:
    """Resolve the host OS's own time zone for local attention quiet-hours calculations."""
    raw_tz = environ.get("TZ", "").strip()
    if raw_tz:
        try:
            _ = ZoneInfo(raw_tz)
        except (ZoneInfoNotFoundError, ValueError):
            return now.astimezone().tzinfo or UTC
        return raw_tz
    try:
        target = os.path.realpath(localtime_path)
    except OSError:
        target = ""
    marker = "/zoneinfo/"
    if marker in target:
        candidate = target.split(marker, 1)[1]
        try:
            _ = ZoneInfo(candidate)
            return candidate
        except (ZoneInfoNotFoundError, ValueError):
            logging.getLogger(__name__).debug("Ignoring non-IANA localtime target %r", candidate)
    return now.astimezone().tzinfo or UTC


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a MetaHarness Agent Host.")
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
    _ = parser.add_argument("--live-chat-labels-file", type=Path, default=None)
    _ = parser.add_argument("--external-mcp-issuer-url", default=None)
    _ = parser.add_argument(
        "--external-mcp-allow-fake-ip-webhooks",
        action="store_true",
        help="Allow DNS-resolved 198.18.0.0/15 TUN fake-IP targets for external MCP webhooks",
    )
    return parser


def main() -> None:
    guard_default_logging()
    args = _HostArguments()
    _ = build_arg_parser().parse_args(namespace=args)
    logging.basicConfig(level=logging.INFO)
    home = require_directory(args.home)
    clock = Clock(ClockConfig("UTC", None, message_timestamp_weekday=False), timers=SYSTEM_TIMERS)
    system_timezone = resolve_system_timezone(os.environ, clock.now())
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
    if managed:
        projection = _selected_provider_credentials(config, home, projection)
    verify_sqlite_version(sqlite3.sqlite_version_info)
    instance = take_instance_lock(home)
    try:
        imported = import_legacy_registry(
            HostRegistry(home, darwin=sys.platform == "darwin", now=clock.now), args.config
        )
        if imported.imported:
            logging.getLogger(__name__).info("Imported the host.json Agent registry: %s", imported)
            config = apply_external_runtime_overrides(
                read_config(args.config, home=home),
                issuer_url=args.external_mcp_issuer_url,
                allow_fake_ip_webhooks=args.external_mcp_allow_fake_ip_webhooks,
                environ=os.environ,
            )
        image = LoadedCommit.capture()
        _reap_stale_deploys(home=home, user_home=user_home, node=config.node, uid=os.geteuid())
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
        native = {}
        if any(entry.activate and entry.native is not None for entry in config.agents):
            from .native import native_graphs

            native = native_graphs(
                config,
                home=home,
                executable=sys.executable,
                environ=schedule_environment,
                rng=random.SystemRandom(),
                runner_provider_environment=(
                    projection if managed else _runner_provider_environment(config, os.environ)
                ),
                timezone=child_timezone_name(system_timezone),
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
            ScheduleLaunch(
                Path(sys.executable),
                schedule_environment,
                SYSTEM_PROCESS_CONTROL,
                home,
                os.geteuid(),
                image.source_root,
            ),
            os.geteuid(),
            os.getpid(),
            native,
            lambda: secrets.token_hex(32),
            managed_claude_credentials=managed,
            linked_files=linked_file_policy(
                config, home, user_home, args.config, darwin=sys.platform == "darwin"
            ),
            browser=browser,
            user_home=user_home,
            config_path=args.config.resolve(),
            system_timezone=system_timezone,
        )
        asyncio.run(_run(instance, process))
    finally:
        instance.close()


if __name__ == "__main__":
    main()
