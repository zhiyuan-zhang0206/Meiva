from __future__ import annotations

import json
from pathlib import Path

import pytest

from meiva_meta_harness.host_deploy.config import HostUnitConfig, LocalDeployConfig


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


def test_the_web_server_and_the_browser_listener_need_their_own_ports() -> None:
    with pytest.raises(ValueError, match="web_port must be distinct from browser_port"):
        _ = LocalDeployConfig(
            python_bin=Path("/opt/python"),
            uv_bin=Path("/opt/uv"),
            host_label="meiva.host.mini",
            browser_port=8290,
            host=HostUnitConfig(browser_session_db=Path("/opt/host/state/sessions.sqlite3")),
        )
