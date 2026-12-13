import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.host.boundary.json_values import is_object_dict
from base.host.env.agent_env import OWNER_SDK_SOCKET_ENV

_PROFILE = "meiva-managed-workspace"
_WORKSPACE = {".": "write", ".git": "read", ".agents": "read", ".codex": "read", ".aws": "read"}
_FILESYSTEM = {
    ":root": "deny",
    ":minimal": "read",
    ":tmpdir": "deny",
    ":slash_tmp": "deny",
    ":workspace_roots": _WORKSPACE,
}
_DISABLED_FEATURES = (
    "apps",
    "hooks",
    "multi_agent",
    "plugin_discovery_prefetch",
    "plugins",
    "remote_plugin",
    "skill_mcp_dependency_install",
)
_ENABLED_FEATURES = ("shell_tool", "unified_exec")
_SANDBOX: dict[str, object] = {
    "type": "workspaceWrite",
    "writableRoots": [],
    "networkAccess": False,
    "excludeTmpdirEnvVar": True,
    "excludeSlashTmp": True,
}


@dataclass(frozen=True, slots=True)
class CodexWorkspaceSDK:
    name: str
    module: str
    tools: tuple[str, ...]
    python: Path
    socket: Path
    arguments: tuple[str, ...] = ()

    def argv(self) -> list[str]:
        return ["-I", "-m", self.module, *self.arguments]


@dataclass(frozen=True, slots=True)
class CodexWorkspacePolicy:
    workspace: Path
    disabled_mcp: tuple[str, ...] = ()
    sdk: CodexWorkspaceSDK | None = None

    @property
    def profile(self) -> str:
        return _PROFILE

    def overrides(self) -> tuple[str, ...]:
        options = (
            f'default_permissions="{_PROFILE}"',
            'approval_policy="never"',
            'web_search="disabled"',
            'shell_environment_policy.inherit="none"',
            f'projects={{{json.dumps(str(self.workspace))}={{trust_level="untrusted"}}}}',
            _permission_override(),
            *(f"features.{key}=false" for key in _DISABLED_FEATURES),
            *(f"features.{key}=true" for key in _ENABLED_FEATURES),
            self._mcp_override(),
        )
        return tuple(word for option in options for word in ("-c", option))

    def verify_configuration(self, result: Mapping[str, object]) -> None:
        config = _reported_mapping(result.get("config"))
        profile = _reported_mapping(_reported_mapping(config.get("permissions")).get(_PROFILE))
        if (
            (
                config.get("default_permissions"),
                config.get("approval_policy"),
                config.get("web_search"),
            )
            != (_PROFILE, "never", "disabled")
            or profile.get("extends") is not None
            or profile.get("workspace_roots") is not None
            or _reported_mapping(profile.get("filesystem")) != _FILESYSTEM
            or _reported_mapping(profile.get("network")) != {"enabled": False}
        ):
            raise ValueError("Codex effective workspace permissions differ from the managed scope")
        self._require_limited_tools(config)
        projects = _reported_mapping(config.get("projects"))
        if _reported_mapping(projects.get(str(self.workspace))).get("trust_level") != "untrusted":
            raise ValueError("Codex did not disable unmanaged project configuration")

    def verify_thread(
        self, result: Mapping[str, object], *, resume: str | None, model: str | None
    ) -> None:
        cwd = str(self.workspace)
        thread = _reported_mapping(result.get("thread"))
        identifier = thread.get("id")
        if (
            not isinstance(identifier, str)
            or str(UUID(identifier)) != identifier
            or (resume is not None and identifier != resume)
            or (model is not None and result.get("model") != model)
            or result.get("activePermissionProfile") != {"id": _PROFILE, "extends": None}
            or result.get("runtimeWorkspaceRoots") != [cwd]
            or result.get("sandbox") != _SANDBOX
            or result.get("approvalPolicy") != "never"
            or (result.get("cwd"), thread.get("cwd")) != (cwd, cwd)
        ):
            raise ValueError("Codex did not open the thread inside the approved workspace")

    def _mcp_override(self) -> str:
        servers = [f"{json.dumps(name)}={{enabled=false}}" for name in self.disabled_mcp]
        sdk = self.sdk
        if sdk is not None:
            if sdk.name in self.disabled_mcp:
                raise ValueError("Original Codex configuration already owns the managed SDK name")
            args = json.dumps(sdk.argv())
            environment = f"{{{OWNER_SDK_SOCKET_ENV}={json.dumps(str(sdk.socket))}}}"
            servers.append(
                f"{json.dumps(sdk.name)}={{command={json.dumps(str(sdk.python))},args={args},"
                f'env={environment},environment_id="local",enabled=true,required=true,'
                f'default_tools_approval_mode="approve",enabled_tools={json.dumps(sdk.tools)}}}'
            )
        return f"mcp_servers={{{','.join(servers)}}}"

    def _require_limited_tools(self, config: Mapping[str, object]) -> None:
        shell = _reported_mapping(config.get("shell_environment_policy"))
        features = _reported_mapping(config.get("features"))
        servers = _reported_mapping(config.get("mcp_servers"))
        active = {
            name: tool
            for name, tool in servers.items()
            if _reported_mapping(tool).get("enabled") is not False
        }
        if shell != {"inherit": "none"} or any(
            features[key] is not False for key in _DISABLED_FEATURES if key in features
        ):
            raise ValueError("Codex reported unmanaged tools or shell settings")
        self._require_sdk(active)

    def _require_sdk(self, active: Mapping[str, object]) -> None:
        sdk = self.sdk
        if sdk is None:
            if active:
                raise ValueError("Codex reported an unexpected active MCP server")
            return
        if set(active) != {sdk.name} or _reported_mapping(active[sdk.name]) != {
            "command": str(sdk.python),
            "args": sdk.argv(),
            "env": {OWNER_SDK_SOCKET_ENV: str(sdk.socket)},
            "environment_id": "local",
            "enabled": True,
            "required": True,
            "default_tools_approval_mode": "approve",
            "enabled_tools": list(sdk.tools),
        }:
            raise ValueError("Codex did not confirm its exact managed SDK server")


def _permission_override() -> str:
    fields = [
        f"{json.dumps(path)}={json.dumps(access)}"
        for path, access in _FILESYSTEM.items()
        if isinstance(access, str)
    ]
    scoped = ",".join(
        f"{json.dumps(path)}={json.dumps(access)}" for path, access in _WORKSPACE.items()
    )
    fields.append(f'":workspace_roots"={{{scoped}}}')
    return f"permissions.{_PROFILE}={{filesystem={{{','.join(fields)}}},network={{enabled=false}}}}"


def _reported_mapping(value: object) -> dict[str, object]:
    if not is_object_dict(value):
        raise ValueError("Codex did not supply managed workspace configuration evidence")
    return {key: item for key, item in value.items() if item is not None}
