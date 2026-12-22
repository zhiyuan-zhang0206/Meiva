from __future__ import annotations

import json
from pathlib import Path

import pytest

from meiva_meta_harness.host.host_bootstrap import DEFAULT_HOST_PORT, meiva_token_file
from meiva_meta_harness.host_deploy.config import HostUnitConfig, LocalDeployConfig
from meiva_meta_harness.host_deploy.node_deploy import (
    running_host_local_endpoint,
)


def test_local_deploy_config_optional_defaults_and_strict() -> None:
    parsed = LocalDeployConfig.model_validate_json(
        json.dumps(
            {
                "python_bin": "/opt/homebrew/bin/python3.12",
                "uv_bin": "/opt/homebrew/bin/uv",
                "node_bin": "/opt/homebrew/bin/node",
                "pnpm_bin": "/opt/homebrew/bin/pnpm",
                "host_label": "meiva.host.mini",
                "web_label": "meiva.web.mini",
                "host": {"browser_session_db": "/Users/mini/.meiva/host/state/sessions.sqlite3"},
                "uv_cache_dir": "/Users/mini/.cache/uv",
                "pnpm_store_path": "/Users/mini/.local/share/pnpm/store",
            }
        )
    )
    assert parsed.keep_releases == 2
    assert parsed.min_free_mb == 2048

    with pytest.raises(ValueError, match="extra_forbidden"):
        _ = LocalDeployConfig.model_validate_json(
            json.dumps(
                {
                    "python_bin": "/opt/homebrew/bin/python3.12",
                    "uv_bin": "/opt/homebrew/bin/uv",
                    "host_label": "meiva.host.mini",
                    "host": {
                        "browser_session_db": "/Users/mini/.meiva/host/state/sessions.sqlite3"
                    },
                    "controller_nodes": ["air"],
                }
            )
        )

    with pytest.raises(ValueError, match="absolute"):
        _ = LocalDeployConfig(
            python_bin=Path("relative/python"),
            uv_bin=Path("/opt/homebrew/bin/uv"),
            host_label="meiva.host.mini",
            host=HostUnitConfig(
                browser_session_db=Path("/Users/mini/.meiva/host/state/sessions.sqlite3")
            ),
        )

    with pytest.raises(ValueError, match="node_bin and pnpm_bin"):
        _ = LocalDeployConfig(
            python_bin=Path("/opt/homebrew/bin/python3.12"),
            uv_bin=Path("/opt/homebrew/bin/uv"),
            host_label="meiva.host.mini",
            web_label="meiva.web.mini",
            host=HostUnitConfig(
                browser_session_db=Path("/Users/mini/.meiva/host/state/sessions.sqlite3")
            ),
        )


def test_running_host_endpoint_reads_the_bootstrap(tmp_path: Path) -> None:
    config = tmp_path / "host.json"
    _ = config.write_text('{"node": "mini", "peer": {"port": 18442}}', encoding="utf-8")
    assert running_host_local_endpoint(config) == (
        DEFAULT_HOST_PORT,
        meiva_token_file(tmp_path),
    )
    _ = config.write_text(json.dumps({"port": 18290}), encoding="utf-8")
    assert running_host_local_endpoint(config) == (18290, meiva_token_file(tmp_path))
    for bad in ('"18290"', "true", "0"):
        _ = config.write_text(f'{{"port": {bad}}}', encoding="utf-8")
        with pytest.raises(ValueError, match="invalid local listener port"):
            _ = running_host_local_endpoint(config)


def test_deploy_config_proxy_is_typed_closed_and_host_origins_validate() -> None:
    from base.host.env.processes import NETWORK_PROXY_KEYS

    proxy = dict.fromkeys(sorted(NETWORK_PROXY_KEYS), "http://proxy.invalid:8080")
    parsed = LocalDeployConfig.model_validate_json(
        json.dumps(
            {
                "python_bin": "/opt/python",
                "uv_bin": "/opt/uv",
                "host_label": "meiva.host.mini",
                "host": {
                    "browser_origins": ["https://mini.example"],
                    "browser_session_db": "/opt/host/state/sessions.sqlite3",
                },
                "env": proxy,
            }
        )
    )
    assert parsed.env == proxy
    for bad_env, match in (
        ({"OPENAI_API_KEY": "x"}, "credential name"),
        ({"SOME_KNOB": "x"}, "network proxy keys"),
    ):
        with pytest.raises(ValueError, match=match):
            _ = LocalDeployConfig.model_validate_json(
                json.dumps(
                    {
                        "python_bin": "/opt/python",
                        "uv_bin": "/opt/uv",
                        "host_label": "meiva.host.mini",
                        "host": {"browser_session_db": "/opt/host/state/sessions.sqlite3"},
                        "env": bad_env,
                    }
                )
            )
    with pytest.raises(ValueError, match="must not repeat"):
        _ = LocalDeployConfig.model_validate_json(
            json.dumps(
                {
                    "python_bin": "/opt/python",
                    "uv_bin": "/opt/uv",
                    "host_label": "meiva.host.mini",
                    "host": {
                        "browser_origins": ["https://mini.example", "https://mini.example"],
                        "browser_session_db": "/opt/host/state/sessions.sqlite3",
                    },
                }
            )
        )
