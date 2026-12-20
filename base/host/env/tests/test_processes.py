"""Contract tests for the one closed process-environment owner."""

from __future__ import annotations

from pathlib import Path

import pytest

from base.host.env.credential_contract import CREDENTIAL_NAMES
from base.host.env.process_lifecycle import ProcessKind, SidecarKind
from base.host.env.processes import (
    AGENT_AUTH_ENV,
    BASE_OS_KEYS,
    EXTERNAL_OS_KEYS,
    FORBIDDEN_ENV_NAMES,
    NETWORK_PROXY_KEYS,
    PROCESS_RECIPES,
    AgentAuthEnv,
    PathMode,
    ProcessHomes,
    ProcessRecipe,
    closed_cli_environment,
    external_cli_base_environment,
    probe_environment,
    process_environment,
    with_launch_facts,
)

_USER_HOME = Path("/Users/fixture")
_HOST_HOME = Path("/Users/fixture/.meiva/host")
_MEIVA_HOME = Path("/Users/fixture/.meiva")
_HOMES = ProcessHomes(_USER_HOME, _HOST_HOME, _MEIVA_HOME)
_EXTERNAL_HARNESSES = ("claude_code", "codex", "antigravity")
_AUTH_NAMES = frozenset(name for rule in AGENT_AUTH_ENV.values() for name in rule.names)
_SECRET_VALUE = "hostile-secret-value-never-reaches-a-child"  # noqa: S105 — test fixture


def _hostile_environment() -> dict[str, str]:
    environment = {
        "HOME": "/Users/attacker",
        "PATH": "/usr/bin:/bin",
        "USER": "user",
        "LOGNAME": "user",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "LC_CTYPE": "UTF-8",
        "TZ": "Asia/Shanghai",
        "TMPDIR": "/tmp/fixture-tmp",  # noqa: S108
        "TEMP": "/tmp/fixture-temp",  # noqa: S108
        "TMP": "/tmp/fixture-tmp2",  # noqa: S108
        "DISPLAY": ":1",
        "WAYLAND_DISPLAY": "wayland-0",
        "SSL_CERT_FILE": "/etc/ssl/cert.pem",
        "REQUESTS_CA_BUNDLE": "/etc/ssl/ca.pem",
        "XDG_CONFIG_HOME": "/Users/fixture/.config",
        "XDG_DATA_HOME": "/Users/fixture/.local/share",
        "XDG_STATE_HOME": "/Users/fixture/.local/state",
        "XDG_CACHE_HOME": "/Users/fixture/.cache",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/501/bus",
        "SOME_UNLISTED_KNOB": _SECRET_VALUE,
        "MEIVA_CLUSTER_SECRET": _SECRET_VALUE,
    }
    environment.update(dict.fromkeys(NETWORK_PROXY_KEYS, "http://proxy.invalid:8443"))
    environment.update(dict.fromkeys(CREDENTIAL_NAMES, _SECRET_VALUE))
    environment.update(
        {
            "ANTHROPIC_AUTH_TOKEN": _SECRET_VALUE,
            "CLAUDE_CODE_OAUTH_TOKEN": _SECRET_VALUE,
            "ANTHROPIC_CUSTOM_HEADERS": _SECRET_VALUE,
            "ANTHROPIC_WORKSPACE_ID": _SECRET_VALUE,
            "CLAUDE_CONFIG_DIR": "/Users/attacker/.claude-attacker",
            "CODEX_API_KEY": _SECRET_VALUE,
            "CODEX_ACCESS_TOKEN": _SECRET_VALUE,
            "CODEX_HOME": "/Users/attacker/.codex-attacker",
            "GOOGLE_API_KEY": _SECRET_VALUE,
            "GOOGLE_APPLICATION_CREDENTIALS": "/Users/attacker/adc.json",
            "AGY_ADC_AUTH": "1",
            "GOOGLE_GEMINI_BASE_URL": "https://attacker.invalid",
        }
    )
    return environment


_FACT_TEMPLATES: dict[ProcessKind, dict[str, str]] = {
    ProcessKind.HOST: {"MEIVA_MACHINE_NAME": "mini"},
    ProcessKind.DEPLOY: {"PYTHONPATH": "{launch}"},
    ProcessKind.DEPLOY_CHILD: {},
    ProcessKind.DEPLOY_DETACHED: {},
    ProcessKind.MEIVA_HARNESS: {"MEIVA_MACHINE_NAME": "mini", "TZ": "UTC"},
    ProcessKind.EXEC_CHILD: {
        "MEIVA_PROCESS_PROFILE": "agent",
        "MEIVA_EXEC_REQUEST_FILE": "{root}/req.json",
        "MEIVA_EXEC_RESULT_FILE": "{root}/res.json",
    },
    ProcessKind.SDK_PROCESS: {},
    ProcessKind.EXTERNAL_CLI: {},
    ProcessKind.EXTERNAL_PROBE: {},
    ProcessKind.SCHEDULE_JOB: {},
    ProcessKind.SCHEDULE: {
        "MEIVA_HOST_SCHEDULE_SDK_SOCKET": "{root}/schedule.sock",
        "MEIVA_SCHEDULE_ID": "1",
        "MEIVA_SCHEDULED_FOR": "2026-12-20T05:00:00+00:00",
        "MEIVA_MACHINE_NAME": "mini",
        "TZ": "UTC",
        "PYTHONPATH": "{launch}",
    },
    ProcessKind.AGENT_SHELL: {"MEIVA_AGENT_ID": "42"},
    ProcessKind.WEB: {"MEIVA_NODE_GATEWAY_URL": "http://127.0.0.1:8280"},
    ProcessKind.SIDECAR: {},
    ProcessKind.PERMISSIONS_HELPER: {
        "MEIVA_PERMISSIONS_HELPER_SOCKET": "{root}/helper.sock",
        "MEIVA_PERMISSIONS_HELPER_RUN_DIR": "{root}/helper-run",
    },
    ProcessKind.MCP_DAEMON: {},
    ProcessKind.MCP_WRAPPER: {},
    ProcessKind.HELPER_CHILD: {},
    ProcessKind.MCP_CHILD: {},
    ProcessKind.EXTERNAL_BRIDGE: {},
    ProcessKind.TOOL: {},
    ProcessKind.CHROME: {},
    ProcessKind.BROWSER_COMPANION: {},
    ProcessKind.SSH_TUNNEL: {},
    ProcessKind.SSH_UPLOAD: {},
    ProcessKind.DESKTOP: {},
}


def _facts_for(kind: ProcessKind, *, sidecar: SidecarKind | None, root: Path) -> dict[str, str]:
    del sidecar
    values = {"root": str(root), "launch": str(root / "launch")}
    return {name: value.format(**values) for name, value in _FACT_TEMPLATES[kind].items()}


def _cases() -> list[tuple[ProcessKind, SidecarKind | None, str | None]]:
    cases: list[tuple[ProcessKind, SidecarKind | None, str | None]] = []
    for kind in ProcessKind:
        if kind in (
            ProcessKind.EXTERNAL_CLI,
            ProcessKind.EXTERNAL_PROBE,
        ):
            cases.extend((kind, None, harness) for harness in _EXTERNAL_HARNESSES)
        elif kind is ProcessKind.SIDECAR:
            cases.extend((kind, sidecar, None) for sidecar in SidecarKind)
        else:
            cases.append((kind, None, None))
    return cases


def _build(
    kind: ProcessKind,
    *,
    sidecar: SidecarKind | None = None,
    harness: str | None = None,
    environ: dict[str, str] | None = None,
    launch_facts: dict[str, str] | None = None,
    root: Path = Path("/tmp/meiva-fixture"),  # noqa: S108
) -> dict[str, str]:
    facts = _facts_for(kind, sidecar=sidecar, root=root)
    if launch_facts is not None:
        facts = {**facts, **launch_facts}
    return process_environment(
        kind,
        environ=_hostile_environment() if environ is None else environ,
        homes=_HOMES,
        launch_facts=facts,
        harness=harness,
        sidecar=sidecar,
    )


def test_the_table_covers_every_process_kind_with_closed_os_keys() -> None:
    assert set(PROCESS_RECIPES) == set(ProcessKind)
    for kind, recipe in PROCESS_RECIPES.items():
        _assert_recipe_shape(kind, recipe)
    assert BASE_OS_KEYS <= EXTERNAL_OS_KEYS
    assert {"XDG_CONFIG_HOME", "DBUS_SESSION_BUS_ADDRESS"} <= EXTERNAL_OS_KEYS
    assert _AUTH_NAMES <= FORBIDDEN_ENV_NAMES


def _assert_recipe_shape(kind: ProcessKind, recipe: object) -> None:
    assert isinstance(recipe, ProcessRecipe)
    assert recipe.os_keys, kind
    assert not (recipe.os_keys & FORBIDDEN_ENV_NAMES), kind
    assert recipe.host_home_env != recipe.meiva_home_env, kind
    if recipe.agent_auth_env:
        assert kind in (
            ProcessKind.EXTERNAL_CLI,
            ProcessKind.EXTERNAL_PROBE,
        )
    names = set(recipe.os_keys) | {name for name, _ in recipe.fixed_env}
    names.update(fact.name for fact in recipe.launch_facts)
    names.update(name for name in (recipe.host_home_env, recipe.meiva_home_env) if name is not None)
    assert not (names & FORBIDDEN_ENV_NAMES), kind
    fact_names = [fact.name for fact in recipe.launch_facts]
    assert len(fact_names) == len(set(fact_names)), kind


def _assert_homes(result: dict[str, str], recipe: ProcessRecipe) -> None:
    assert result["HOME"] == str(_USER_HOME)
    if recipe.host_home_env is not None:
        assert result[recipe.host_home_env] == str(_HOST_HOME)
    if recipe.meiva_home_env is not None:
        assert result[recipe.meiva_home_env] == str(_MEIVA_HOME)
    if recipe.host_home_env is not None and recipe.meiva_home_env is not None:
        assert result[recipe.host_home_env] != result[recipe.meiva_home_env]


def _assert_os_key_copy(
    result: dict[str, str], recipe: ProcessRecipe, hostile: dict[str, str], facts: dict[str, str]
) -> None:
    for key in recipe.os_keys & set(hostile):
        if key != "PATH" and key not in facts:
            assert result[key] == hostile[key]


def _assert_path(result: dict[str, str], recipe: ProcessRecipe, hostile: dict[str, str]) -> None:
    assert "PATH" in result
    if recipe.path_mode is PathMode.UNCHANGED:
        assert result["PATH"] == hostile["PATH"]
        return
    assert str(_USER_HOME / ".local" / "bin") in result["PATH"].split(":")


@pytest.mark.parametrize(("kind", "sidecar", "harness"), _cases())
def test_every_recipe_is_closed_against_a_hostile_parent(
    kind: ProcessKind, sidecar: SidecarKind | None, harness: str | None, tmp_path: Path
) -> None:
    hostile = _hostile_environment()
    facts = _facts_for(kind, sidecar=sidecar, root=tmp_path)
    result = _build(kind, sidecar=sidecar, harness=harness, root=tmp_path)
    recipe = PROCESS_RECIPES[kind]

    assert not (set(result) & FORBIDDEN_ENV_NAMES)
    assert _SECRET_VALUE not in result.values()
    assert "SOME_UNLISTED_KNOB" not in result
    assert "MEIVA_CLUSTER_SECRET" not in result
    _assert_homes(result, recipe)
    _assert_os_key_copy(result, recipe, hostile, facts)
    _assert_path(result, recipe, hostile)


@pytest.mark.parametrize(("kind", "sidecar", "harness"), _cases())
def test_builder_refuses_missing_blank_and_relative_launch_facts(
    kind: ProcessKind, sidecar: SidecarKind | None, harness: str | None
) -> None:
    root = Path("/tmp/meiva-fixture")  # noqa: S108
    facts = _facts_for(kind, sidecar=sidecar, root=root)
    for fact in PROCESS_RECIPES[kind].launch_facts:
        name = fact.name
        if fact.required:
            missing = dict(facts)
            del missing[name]
            with pytest.raises(ValueError, match="missing required launch fact"):
                _ = process_environment(
                    kind,
                    environ={},
                    homes=_HOMES,
                    launch_facts=missing,
                    harness=harness,
                    sidecar=sidecar,
                )
        blank = {**facts, name: "   "}
        with pytest.raises(ValueError, match="must not be blank"):
            _ = process_environment(
                kind,
                environ={},
                homes=_HOMES,
                launch_facts=blank,
                harness=harness,
                sidecar=sidecar,
            )


def test_a_non_absolute_path_fact_fails_fast(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="absolute path"):
        _ = process_environment(
            ProcessKind.EXEC_CHILD,
            environ={},
            homes=_HOMES,
            launch_facts={
                "MEIVA_PROCESS_PROFILE": "agent",
                "MEIVA_EXEC_REQUEST_FILE": "relative/req.json",
                "MEIVA_EXEC_RESULT_FILE": str(tmp_path / "res.json"),
            },
        )
    with pytest.raises(ValueError, match="absolute path"):
        _ = process_environment(
            ProcessKind.MEIVA_HARNESS,
            environ={},
            homes=ProcessHomes(Path("relative-home"), _HOST_HOME, _MEIVA_HOME),
            launch_facts={"MEIVA_MACHINE_NAME": "mini", "TZ": "UTC"},
        )


def test_unknown_enum_values_and_launch_facts_fail_fast() -> None:
    with pytest.raises(ValueError, match="unknown process kind"):
        _ = process_environment(
            "not-a-kind",  # type: ignore[arg-type]
            environ={},
            homes=_HOMES,
        )
    with pytest.raises(ValueError, match="require an external harness"):
        _ = process_environment(
            ProcessKind.EXTERNAL_CLI,
            environ={},
            homes=_HOMES,
            launch_facts={},
        )
    with pytest.raises(ValueError, match="unknown external harness"):
        _ = process_environment(
            ProcessKind.EXTERNAL_CLI,
            environ={},
            homes=_HOMES,
            launch_facts={},
            harness="bogus",
        )
    with pytest.raises(ValueError, match="harness applies only"):
        _ = process_environment(
            ProcessKind.EXEC_CHILD,
            environ={},
            homes=_HOMES,
            launch_facts={},
            harness="claude_code",
        )
    with pytest.raises(ValueError, match="known sidecar"):
        _ = process_environment(
            ProcessKind.SIDECAR,
            environ={},
            homes=_HOMES,
            sidecar="bogus",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="unknown launch fact"):
        _ = process_environment(
            ProcessKind.MEIVA_HARNESS,
            environ={},
            homes=_HOMES,
            launch_facts={
                "MEIVA_MACHINE_NAME": "mini",
                "TZ": "UTC",
                "OPENAI_API_KEY": "sk-never",
            },
        )
    with pytest.raises(ValueError, match="unknown launch fact"):
        _ = with_launch_facts(
            ProcessKind.EXEC_CHILD,
            {"HOME": str(_USER_HOME)},
            {"MEIVA_CLUSTER_SECRET": "never"},
        )


def test_external_cli_base_is_the_auth_free_shared_environment(tmp_path: Path) -> None:
    hostile = _hostile_environment()
    base = external_cli_base_environment(
        environ=hostile,
        homes=_HOMES,
        launch_facts={},
    )
    assert not (set(base) & _AUTH_NAMES)
    assert not (set(base) & set(CREDENTIAL_NAMES))
    assert base["HOME"] == str(_USER_HOME)
    assert base["HTTPS_PROXY"] == hostile["HTTPS_PROXY"]
    assert base["XDG_CONFIG_HOME"] == hostile["XDG_CONFIG_HOME"]
    assert str(_USER_HOME / ".local" / "bin") in base["PATH"].split(":")


def _assert_closed_common(
    closed: dict[str, str], rule: AgentAuthEnv, hostile: dict[str, str]
) -> None:
    assert _SECRET_VALUE not in closed.values()
    for name in rule.remove:
        assert name not in closed
    for name in rule.blank:
        assert closed[name] == ""
    assert closed["HOME"] == str(_USER_HOME)
    assert closed["HTTPS_PROXY"] == hostile["HTTPS_PROXY"]
    assert closed["XDG_CONFIG_HOME"] == hostile["XDG_CONFIG_HOME"]


def _assert_claude_closed(
    closed: dict[str, str], rule: AgentAuthEnv, hostile: dict[str, str]
) -> None:
    spawned = {**hostile, **closed}
    assert not any(_SECRET_VALUE in value for value in spawned.values())
    assert spawned["HOME"] == str(_USER_HOME)
    assert spawned["HTTPS_PROXY"] == hostile["HTTPS_PROXY"]
    assert spawned["XDG_CONFIG_HOME"] == hostile["XDG_CONFIG_HOME"]
    for name in rule.blank:
        assert spawned[name] == ""
    for name in ("MEIVA_CLUSTER_SECRET", "SOME_UNLISTED_KNOB"):
        assert closed[name] == ""


def _assert_removed_closed(closed: dict[str, str], rule: AgentAuthEnv) -> None:
    for name in ("SOME_UNLISTED_KNOB", "MEIVA_CLUSTER_SECRET"):
        assert name not in closed
    for name in rule.remove:
        assert name not in closed


@pytest.mark.parametrize("harness", _EXTERNAL_HARNESSES)
def test_closed_cli_environment_closes_the_hostile_parent(harness: str) -> None:
    hostile = _hostile_environment()
    recipe = process_environment(
        ProcessKind.EXTERNAL_CLI,
        environ=hostile,
        homes=_HOMES,
        launch_facts={},
        harness=harness,
    )
    closed = closed_cli_environment(harness, parent=hostile, recipe=recipe)
    rule = AGENT_AUTH_ENV[harness]
    _assert_closed_common(closed, rule, hostile)
    if harness == "claude_code":
        _assert_claude_closed(closed, rule, hostile)
    else:
        _assert_removed_closed(closed, rule)


@pytest.mark.parametrize("harness", _EXTERNAL_HARNESSES)
def test_probe_environment_matches_the_launch_environment(harness: str) -> None:
    hostile = _hostile_environment()
    launch = closed_cli_environment(
        harness,
        parent=hostile,
        recipe=process_environment(
            ProcessKind.EXTERNAL_CLI,
            environ=hostile,
            homes=_HOMES,
            launch_facts={},
            harness=harness,
        ),
    )
    probe = probe_environment(
        harness,
        environ=hostile,
        homes=_HOMES,
    )
    assert probe == launch


def test_exec_child_envelope_facts_are_added_through_the_owner(tmp_path: Path) -> None:
    base = process_environment(
        ProcessKind.EXEC_CHILD,
        environ=_hostile_environment(),
        homes=_HOMES,
        launch_facts={
            "MEIVA_PROCESS_PROFILE": "agent",
            "MEIVA_EXEC_REQUEST_FILE": str(tmp_path / "req.json"),
            "MEIVA_EXEC_RESULT_FILE": str(tmp_path / "res.json"),
        },
    )
    extended = with_launch_facts(
        ProcessKind.EXEC_CHILD,
        base,
        {
            "MEIVA_AGENT_ID": "424242",
            "MEIVA_HOST_SDK_SOCKET": str(tmp_path / "sdk.sock"),
        },
    )
    assert extended["MEIVA_AGENT_ID"] == "424242"
    assert extended["MEIVA_HOST_SDK_SOCKET"] == str(tmp_path / "sdk.sock")
    with pytest.raises(ValueError, match="must be an integer"):
        with_launch_facts(ProcessKind.EXEC_CHILD, base, {"MEIVA_AGENT_ID": "not-an-int"})
