from pathlib import Path

from services.agent_runner.host_deploy.shared_pools import web_env


def test_single_origin_web_build_is_same_origin_and_default_build_is_unchanged() -> None:
    plain = web_env(
        pnpm_bin="pnpm",
        node_bin=None,
        extra_path=None,
        user_home=Path("/Users/fixture"),
        gateway_port=8280,
    )
    single = web_env(
        pnpm_bin="pnpm",
        node_bin=None,
        extra_path=None,
        user_home=Path("/Users/fixture"),
        gateway_port=18280,
        single_origin=True,
    )
    assert "NEXT_PUBLIC_GATEWAY_PORT" not in plain
    assert single["NEXT_PUBLIC_GATEWAY_PORT"] == ""
    assert single["MEIVA_NODE_GATEWAY_URL"] == "http://127.0.0.1:18280"
