from __future__ import annotations

# The unit-spec table (`UNIT_SPECS`) is the one renderer for host, web and sidecar launch specs.
# Every unit's complete argv and closed environment come from the typed deploy owner
# (`LocalDeployConfig`) and `base/host/env/processes.py`; lifecycle keys come from
# `base/host/env/process_lifecycle.py` (`unit_lifecycle`).
import argparse
import plistlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import GATEWAY_URL_ENV, HOST_NAME_ENV
from base.host.env.port_table import DEFAULT_MEMORY_SEARCH_URI
from base.host.env.process_lifecycle import ProcessKind, SidecarKind, unit_lifecycle
from base.host.env.processes import ProcessHomes, process_environment
from base.paths.home import home_from_env
from meiva.support.credentials import NO_CREDENTIALS, HostCredentials
from meiva_meta_harness.host.system.process_supervisor import ServiceRef, UnitSpec

from .config import (
    DEFAULT_EXTRA_PATH,
    EmbeddingDeployConfig,
    EmbeddingGemmaSidecarConfig,
    LocalDeployConfig,
    MemoryIndexerSidecarConfig,
    MemorySearchSidecarConfig,
    SidecarDeployConfig,
)
from .contracts import validate_node_name, validate_release_id

_HOST_ENTRY_SCRIPT: Final[str] = "node_entry.py"
DEPLOY_PLIST_PREFIX: str = "io.meiva.deploy."
BRIDGE_PLIST_PREFIX: Final[str] = "io.meiva.bridge."


def host_plist_label(node_name: str) -> str:
    return f"io.meiva.host.{validate_node_name(node_name)}"


SIDECAR_MODULES: Final[dict[str, str]] = {
    "browser": "meiva_meta_harness.desktop.browser.daemon",
    "computer-mcp": "meiva_meta_harness.desktop.computer.mcp_daemon",
    "embeddinggemma": "meiva_meta_harness.derived.embeddinggemma.daemon",
    "memory-search": "meiva_meta_harness.derived.memory_search.daemon",
    "pty-sessions": "meiva_meta_harness.pty_sessions.daemon",
}


def sidecar_plist_label(node_name: str, kind: str) -> str:
    if kind != "memory-indexer" and kind not in SIDECAR_MODULES:
        raise ValueError(f"Unknown sidecar kind: {kind}")
    return f"io.meiva.host.{validate_node_name(node_name)}.sidecar.{kind}"


def installed_sidecar_kinds(agents_dir: Path, host_name: str) -> tuple[str, ...]:
    """The managed sidecar kinds installed in `agents_dir`, by plist label."""
    return tuple(
        kind
        for kind in SIDECAR_MODULES
        if (agents_dir / f"{sidecar_plist_label(host_name, kind)}.plist").is_file()
    )


def discover_installed_services(
    agents_dir: Path, host_name: str, *, host_label: str, web_label: str | None
) -> dict[str, str]:
    """Installed managed service kinds mapped to their launchd labels."""
    found: dict[str, str] = {}
    if (agents_dir / f"{host_label}.plist").is_file():
        found["host"] = host_label
    web = web_label if web_label is not None else web_plist_label(host_name)
    if (agents_dir / f"{web}.plist").is_file():
        found["web"] = web
    for kind in installed_sidecar_kinds(agents_dir, host_name):
        found[kind] = sidecar_plist_label(host_name, kind)
    return found


class _BridgeEntryArgs(argparse.Namespace):
    home: Path


def _bridge_home(plist: Path, *, entry: Path, default_home: Path) -> Path | None:
    try:
        doc = object_of(plistlib.loads, plist.read_bytes())
    except (plistlib.InvalidFileException, ValueError) as exc:
        raise ValueError(f"Cannot read bridge LaunchAgent plist {plist}") from exc
    if not is_object_dict(doc) or doc.get("Label") != plist.stem:
        raise ValueError(f"Bridge LaunchAgent label does not match {plist}")
    args = doc.get("ProgramArguments")
    if not is_object_list(args):
        return None
    argv = [arg for arg in args if isinstance(arg, str)]
    if len(argv) != len(args):
        raise ValueError(f"Invalid bridge LaunchAgent ProgramArguments in {plist}")
    for index, arg in enumerate(argv[1:], start=1):
        if arg.startswith("-"):
            continue
        if not Path(arg).is_absolute() or Path(arg).resolve() != entry:
            return None
        parser = argparse.ArgumentParser(add_help=False, exit_on_error=False, allow_abbrev=False)
        _ = parser.add_argument("--home", type=Path, default=default_home)
        options = _BridgeEntryArgs()
        _ = parser.parse_known_args(argv[index + 1 :], namespace=options)
        return options.home
    return None


def discover_bridge_labels(
    agents_dir: Path, host_home: Path, *, default_home: Path
) -> tuple[str, ...]:
    """Find installed bridge jobs that launch through this home's release entrypoint."""
    entry = (host_home / "bin" / _HOST_ENTRY_SCRIPT).resolve()
    labels: list[str] = []
    for plist in sorted(agents_dir.glob(f"{BRIDGE_PLIST_PREFIX}*.plist")):
        home = _bridge_home(plist, entry=entry, default_home=default_home)
        if home is not None and home.is_absolute() and home.resolve() == host_home.resolve():
            labels.append(plist.stem)
    return tuple(labels)


def web_plist_label(node_name: str) -> str:
    return f"io.meiva.web.{validate_node_name(node_name)}"


def deploy_plist_label(node_name: str, release_id: str) -> str:
    return f"{DEPLOY_PLIST_PREFIX}{validate_node_name(node_name)}.{validate_release_id(release_id)}"


def _normalize_executable_path(executable: Path) -> Path:
    """Resolve parent directories while preserving the executable symlink (e.g. .venv/bin/python)."""
    return executable.parent.resolve() / executable.name


def dump_plist(payload: Mapping[str, object], *, sort_keys: bool = False) -> bytes:
    """XML plist bytes of `payload`."""
    return plistlib.dumps(dict(payload), fmt=plistlib.FMT_XML, sort_keys=sort_keys)


def render_unit_plist(
    *,
    label: str,
    program_arguments: Sequence[str],
    working_directory: Path,
    stdout_path: Path,
    stderr_path: Path,
    environment: Mapping[str, str],
    lifecycle: Mapping[str, object],
) -> bytes:
    """The one LaunchAgent plist renderer: every Meiva unit is this shape.

    Keys come in the order `Label`, `ProgramArguments`, the `lifecycle` keys, `WorkingDirectory`,
    `StandardOutPath`, `StandardErrorPath`, `EnvironmentVariables`.
    """
    return dump_plist(
        {
            "Label": label,
            "ProgramArguments": list(program_arguments),
            **lifecycle,
            "WorkingDirectory": str(working_directory),
            "StandardOutPath": str(stdout_path),
            "StandardErrorPath": str(stderr_path),
            "EnvironmentVariables": dict(environment),
        }
    )


@dataclass(frozen=True, slots=True)
class UnitSpecContext:
    """The host facts one unit-spec render reads; the typed deploy config is the launch owner."""

    host_home: Path
    user_home: Path
    meiva_home: Path
    config_path: Path
    node: str
    deploy: LocalDeployConfig
    agents_dir: Path
    web_label: str | None = None
    credentials_file: Path | None = None
    credentials: HostCredentials = NO_CREDENTIALS
    memory_search_uri: str | None = None


def make_unit_context(
    *,
    host_home: Path,
    user_home: Path,
    config_path: Path,
    node: str,
    deploy: LocalDeployConfig,
    agents_dir: Path,
    credentials_file: Path | None = None,
    credentials: HostCredentials = NO_CREDENTIALS,
    memory_search_uri: str | None = None,
) -> UnitSpecContext:
    """Build the one render context from validated host values and the typed deploy owner."""
    resolved_user = user_home.resolve()
    resolved_host = host_home.resolve()
    meiva_home = deploy.meiva_home_for(user_home=resolved_user).resolve()
    web_label = deploy.web_label
    if (
        web_label is None
        and node.strip()
        and (agents_dir / f"{web_plist_label(node)}.plist").is_file()
    ):
        web_label = web_plist_label(node)
    return UnitSpecContext(
        host_home=resolved_host,
        user_home=resolved_user,
        meiva_home=meiva_home,
        config_path=config_path.resolve(),
        node=node,
        deploy=deploy,
        agents_dir=agents_dir,
        web_label=web_label,
        credentials_file=None if credentials_file is None else credentials_file.resolve(),
        credentials=credentials,
        memory_search_uri=memory_search_uri,
    )


def selected_unit_kinds(context: UnitSpecContext) -> tuple[str, ...]:
    """The units one host runs: host, effective web and every installed managed sidecar."""
    kinds = ["host"]
    if context.web_label is not None:
        kinds.append("web")
    if context.node.strip():
        kinds.extend(installed_sidecar_kinds(context.agents_dir, context.node))
    return tuple(kinds)


@dataclass(frozen=True, slots=True)
class UnitLaunch:
    """One rendered unit launch before it becomes a plist or a `UnitSpec`."""

    label: str
    program_arguments: tuple[str, ...]
    working_directory: Path
    stdout_path: Path
    stderr_path: Path
    environment: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class UnitSpecRecipe:
    """One row of the unit-spec table: how the kind is launched."""

    kind: str
    module: str | None
    launch: Callable[[UnitSpecContext], UnitLaunch]


def _homes(context: UnitSpecContext) -> ProcessHomes:
    return ProcessHomes(context.user_home, context.host_home, context.meiva_home)


def _deploy_environ(context: UnitSpecContext, *, path: str | None = None) -> dict[str, str]:
    environment = dict(context.deploy.env)
    environment["PATH"] = context.deploy.extra_path if path is None else path
    return environment


def _process_env(
    context: UnitSpecContext,
    kind: ProcessKind,
    *,
    sidecar: SidecarKind | None = None,
    launch_facts: Mapping[str, str] | None = None,
    path: str | None = None,
) -> dict[str, str]:
    return process_environment(
        kind,
        environ=_deploy_environ(context, path=path),
        homes=_homes(context),
        launch_facts=launch_facts or {},
        sidecar=sidecar,
    )


def _node(context: UnitSpecContext, *, what: str) -> str:
    node = context.node.strip()
    if not node:
        raise ValueError(f"{what} requires host.json node")
    return validate_node_name(node)


def _sidecar_config(context: UnitSpecContext, kind: str) -> SidecarDeployConfig:
    sidecars = context.deploy.sidecars
    configs: dict[str, SidecarDeployConfig | None] = {
        "browser": sidecars.browser,
        "computer-mcp": sidecars.computer_mcp,
        "pty-sessions": sidecars.pty_sessions,
        "embeddinggemma": sidecars.embeddinggemma,
        "memory-indexer": sidecars.memory_indexer,
        "memory-search": sidecars.memory_search,
    }
    config = configs[kind]
    if config is None:
        raise ValueError(f"{kind} sidecar spec requires deploy.sidecars.{kind}")
    return config


def _interpreter(context: UnitSpecContext, config: SidecarDeployConfig | None = None) -> str:
    executable = context.deploy.python_bin
    if config is not None and config.python_bin is not None:
        executable = config.python_bin
    return str(_normalize_executable_path(executable))


def _embedding(context: UnitSpecContext, *, what: str) -> EmbeddingDeployConfig:
    embedding = context.deploy.embedding
    if embedding is None:
        raise ValueError(f"{what} requires deploy.embedding")
    return embedding


def _memory_search_uri(context: UnitSpecContext) -> str:
    return context.memory_search_uri or DEFAULT_MEMORY_SEARCH_URI


def _memory_search_port(context: UnitSpecContext) -> int:
    uri = _memory_search_uri(context)
    parsed = urlsplit(uri)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"memory_search_uri must be an http(s) URL: {uri!r}")
    if parsed.port is None:
        raise ValueError(f"memory_search_uri must name an explicit port: {uri!r}")
    return parsed.port


def _credential_args(context: UnitSpecContext, kind: str, *, key_env: str) -> list[str]:
    path = context.credentials_file
    if path is None:
        raise ValueError(
            f"{kind} sidecar spec requires host.json credentials_file for --credentials-file"
        )
    if not path.is_absolute():
        raise ValueError(
            f"{kind} sidecar spec requires an absolute --credentials-file path: {path}"
        )
    args = ["--credentials-file", str(path)]
    if context.credentials.get(key_env) is not None:
        args.append("--require-api-key")
    return args


def _embeddinggemma_args(
    context: UnitSpecContext, config: EmbeddingGemmaSidecarConfig
) -> list[str]:
    embedding = _embedding(context, what="embeddinggemma sidecar")
    endpoint = urlsplit(embedding.endpoint)
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    if port != config.port:
        raise ValueError("deploy.embedding.endpoint port must match the embeddinggemma bind port")
    args = [
        "--model-path",
        config.model_path,
        "--device",
        config.device,
        "--revision",
        embedding.revision,
        "--model",
        embedding.model,
        "--cache-dir",
        str(config.cache_dir.resolve()),
        "--max-input-length",
        str(config.max_input_length),
        "--bind-host",
        config.bind_host,
        "--port",
        str(config.port),
    ]
    if config.litert_path is not None:
        args += ["--litert-path", config.litert_path]
    args += _credential_args(context, "embeddinggemma", key_env="MEIVA_EMBEDDINGGEMMA_API_KEY")
    return args


def _memory_indexer_args(context: UnitSpecContext, config: MemoryIndexerSidecarConfig) -> list[str]:
    args = [
        "--memory-dir",
        str(config.memory_dir.resolve()),
        "--health-port",
        str(config.health_port),
        "--search-uri",
        _memory_search_uri(context),
        "--embedding-backend",
        config.embedding_backend,
    ]
    if config.embedding_backend == "embeddinggemma":
        embedding = _embedding(context, what="memory-indexer embeddinggemma backend")
        args += [
            "--embedding-url",
            embedding.endpoint,
            "--embedding-model",
            embedding.model,
            "--embedding-revision",
            embedding.revision,
        ]
    args += ["--embed-timeout", str(config.embed_timeout)]
    key_env = (
        "MEIVA_EMBEDDINGGEMMA_API_KEY"
        if config.embedding_backend == "embeddinggemma"
        else "GEMINI_API_KEY"
    )
    args += _credential_args(context, "memory-indexer", key_env=key_env)
    return args


def _memory_search_args(context: UnitSpecContext, config: MemorySearchSidecarConfig) -> list[str]:
    args = [
        "--data-dir",
        str(config.data_dir.resolve()),
        "--port",
        str(_memory_search_port(context)),
        "--embedding-backend",
        config.embedding_backend,
    ]
    if config.embedding_backend == "embeddinggemma":
        embedding = _embedding(context, what="memory-search embeddinggemma backend")
        args += ["--embedding-revision", embedding.revision]
    return args


def _sidecar_args(context: UnitSpecContext, kind: str) -> list[str]:
    config = _sidecar_config(context, kind)
    node = _node(context, what=f"{kind} sidecar spec")
    if kind in {"browser", "computer-mcp"}:
        return ["--machine-name", node]
    if kind == "pty-sessions":
        return []
    if kind == "embeddinggemma":
        if not isinstance(config, EmbeddingGemmaSidecarConfig):
            raise TypeError("embeddinggemma sidecar requires its typed deploy config")
        return _embeddinggemma_args(context, config)
    if kind == "memory-search":
        if not isinstance(config, MemorySearchSidecarConfig):
            raise TypeError("memory-search sidecar requires its typed deploy config")
        return _memory_search_args(context, config)
    raise ValueError(f"Unknown sidecar kind: {kind}")


def memory_indexer_command(context: UnitSpecContext, executable: Path) -> tuple[str, ...]:
    config = context.deploy.sidecars.memory_indexer
    if config is None:
        raise ValueError("The memory indexer requires its deploy configuration")
    return (str(executable), "memory-indexer", *_memory_indexer_args(context, config))


def render_memory_indexer(context: UnitSpecContext, executable: Path, *, uid: int) -> UnitSpec:
    kind = SidecarKind("memory-indexer")
    label = sidecar_plist_label(context.node, kind.value)
    logs = context.host_home / "logs"
    content = render_unit_plist(
        label=label,
        program_arguments=memory_indexer_command(context, executable),
        working_directory=executable.parents[2],
        stdout_path=logs / "sidecar-memory-indexer.out.log",
        stderr_path=logs / "sidecar-memory-indexer.err.log",
        environment=memory_indexer_environment(context),
        lifecycle=unit_lifecycle(ProcessKind.SIDECAR, sidecar=kind),
    )
    return UnitSpec(
        ServiceRef(label, uid), context.agents_dir / f"{label}.plist", content, mode=0o600
    )


def memory_indexer_environment(context: UnitSpecContext) -> dict[str, str]:
    return _process_env(context, ProcessKind.SIDECAR, sidecar=SidecarKind("memory-indexer"))


def _sidecar_launch(context: UnitSpecContext, kind: str, module: str) -> UnitLaunch:
    config = _sidecar_config(context, kind)
    resolved_home = context.host_home
    logs_dir = resolved_home / "logs"
    label = sidecar_plist_label(_node(context, what=f"{kind} sidecar spec"), kind)
    return UnitLaunch(
        label=label,
        program_arguments=(
            _interpreter(context, config),
            str((resolved_home / "bin" / _HOST_ENTRY_SCRIPT).resolve()),
            "--home",
            str(resolved_home),
            "--module",
            module,
            "--",
            *_sidecar_args(context, kind),
        ),
        working_directory=resolved_home,
        stdout_path=logs_dir / f"sidecar-{kind}.out.log",
        stderr_path=logs_dir / f"sidecar-{kind}.err.log",
        environment=_process_env(context, ProcessKind.SIDECAR, sidecar=SidecarKind(kind)),
    )


def _host_launch(context: UnitSpecContext) -> UnitLaunch:
    deploy = context.deploy
    resolved_home = context.host_home
    logs_dir = resolved_home / "logs"
    node = _node(context, what="host unit spec")
    args = [
        _interpreter(context),
        str((resolved_home / "bin" / _HOST_ENTRY_SCRIPT).resolve()),
        "--home",
        str(resolved_home),
        "--config",
        str(context.config_path),
        "--browser-port",
        str(deploy.browser_port),
        "--browser-session-db",
        str(deploy.host.browser_session_db.resolve()),
    ]
    for origin in deploy.host.browser_origins:
        args += ["--browser-origin", origin]
    if deploy.host.browser_tls_cert_file is not None:
        args += ["--browser-tls-cert-file", str(deploy.host.browser_tls_cert_file.resolve())]
    if deploy.host.browser_tls_key_file is not None:
        args += ["--browser-tls-key-file", str(deploy.host.browser_tls_key_file.resolve())]
    if deploy.embedding is not None:
        args += [
            "--embedding-endpoint",
            deploy.embedding.endpoint,
            "--embedding-model",
            deploy.embedding.model,
            "--embedding-revision",
            deploy.embedding.revision,
        ]
    return UnitLaunch(
        label=deploy.host_label,
        program_arguments=tuple(args),
        working_directory=resolved_home,
        stdout_path=logs_dir / "agent-host.out.log",
        stderr_path=logs_dir / "agent-host.err.log",
        environment=_process_env(context, ProcessKind.HOST, launch_facts={HOST_NAME_ENV: node}),
    )


def _web_launch(context: UnitSpecContext) -> UnitLaunch:
    deploy = context.deploy
    if context.web_label is None:
        raise ValueError("web unit spec requires a web label and web port")
    if not (1 <= deploy.web_port <= 65535) or not (1 <= deploy.browser_port <= 65535):
        raise ValueError(f"Invalid web ports: web={deploy.web_port}, gateway={deploy.browser_port}")
    resolved_home = context.host_home
    logs_dir = resolved_home / "logs"
    args = [
        _interpreter(context),
        str((resolved_home / "bin" / "web_entry.py").resolve()),
        "--home",
        str(resolved_home),
        "--port",
        str(deploy.web_port),
        "--gateway-port",
        str(deploy.browser_port),
        "--host",
        "127.0.0.1",
    ]
    if deploy.node_bin is not None:
        args += ["--node-bin", str(deploy.node_bin.resolve())]
    return UnitLaunch(
        label=context.web_label,
        program_arguments=tuple(args),
        working_directory=resolved_home,
        stdout_path=logs_dir / "web.out.log",
        stderr_path=logs_dir / "web.err.log",
        environment=_process_env(
            context,
            ProcessKind.WEB,
            launch_facts={GATEWAY_URL_ENV: f"http://127.0.0.1:{deploy.browser_port}"},
        ),
    )


def _sidecar_recipe(kind: str) -> UnitSpecRecipe:
    module = SIDECAR_MODULES[kind]
    return UnitSpecRecipe(
        kind=kind,
        module=module,
        launch=lambda context: _sidecar_launch(context, kind, module),
    )


UNIT_SPECS: Final[dict[str, UnitSpecRecipe]] = {
    "host": UnitSpecRecipe("host", None, _host_launch),
    "web": UnitSpecRecipe("web", None, _web_launch),
    **{kind: _sidecar_recipe(kind) for kind in SIDECAR_MODULES},
}


def unit_interpreter(context: UnitSpecContext, kind: str) -> Path:
    """The one interpreter path one rendered unit kind runs."""
    if kind in {"host", "web"}:
        return _normalize_executable_path(context.deploy.python_bin)
    if kind in SIDECAR_MODULES:
        config = _sidecar_config(context, kind)
        return _normalize_executable_path(config.python_bin or context.deploy.python_bin)
    raise ValueError(f"Unknown unit kind: {kind}")


def _lifecycle_kind(kind: str) -> tuple[ProcessKind, SidecarKind | None]:
    if kind == "host":
        return ProcessKind.HOST, None
    if kind == "web":
        return ProcessKind.WEB, None
    if kind in SIDECAR_MODULES:
        return ProcessKind.SIDECAR, SidecarKind(kind)
    raise ValueError(f"Unknown unit kind: {kind}")


def _unit_label(kind: str, context: UnitSpecContext) -> str:
    if kind == "host":
        return context.deploy.host_label
    if kind == "web":
        if context.web_label is None:
            raise ValueError("web unit spec requires a web label")
        return context.web_label
    if kind in SIDECAR_MODULES:
        return sidecar_plist_label(_node(context, what=f"{kind} sidecar spec"), kind)
    raise ValueError(f"Unknown unit kind: {kind}")


def render_unit_content(kind: str, context: UnitSpecContext) -> bytes:
    """Render one unit kind's plist bytes from the typed deploy owner and process table."""
    try:
        recipe = UNIT_SPECS[kind]
    except KeyError:
        raise ValueError(f"Unknown unit kind: {kind}") from None
    launch = recipe.launch(context)
    process_kind, sidecar = _lifecycle_kind(kind)
    return render_unit_plist(
        label=launch.label,
        program_arguments=launch.program_arguments,
        working_directory=launch.working_directory,
        stdout_path=launch.stdout_path,
        stderr_path=launch.stderr_path,
        environment=launch.environment,
        lifecycle=unit_lifecycle(process_kind, sidecar=sidecar),
    )


def render_unit_spec(kind: str, context: UnitSpecContext, *, uid: int) -> UnitSpec:
    """Render and install-target one unit spec through the `ProcessSupervisor` port shape."""
    content = render_unit_content(kind, context)
    label = _unit_label(kind, context)
    return UnitSpec(
        ServiceRef(label, uid),
        context.agents_dir / f"{label}.plist",
        content,
        mode=0o600,
    )


def render_deploy_plist(
    *,
    host_home: Path,
    user_home: Path,
    python_bin: Path,
    spec_path: Path,
    release_id: str,
    label: str,
    extra_path: str = DEFAULT_EXTRA_PATH,
    env: Mapping[str, str] | None = None,
    meiva_home: Path | None = None,
) -> bytes:
    resolved_home = host_home.resolve()
    resolved_user = user_home.resolve()
    resolved_meiva = (
        home_from_env({}, user_home=resolved_user).resolve()
        if meiva_home is None
        else meiva_home.resolve()
    )
    logs_dir = resolved_home / "logs"
    environment = process_environment(
        ProcessKind.DEPLOY,
        environ={**(env or {}), "PATH": extra_path},
        homes=ProcessHomes(resolved_user, resolved_home, resolved_meiva),
    )
    return render_unit_plist(
        label=label,
        program_arguments=[
            str(_normalize_executable_path(python_bin)),
            "-I",
            "-B",
            "-m",
            "meiva_meta_harness.host_deploy.updater",
            "--spec",
            str(spec_path.resolve()),
        ],
        working_directory=resolved_home,
        stdout_path=logs_dir / f"deploy-{validate_release_id(release_id)}.out.log",
        stderr_path=logs_dir / f"deploy-{validate_release_id(release_id)}.err.log",
        environment=environment,
        lifecycle=unit_lifecycle(ProcessKind.DEPLOY),
    )
