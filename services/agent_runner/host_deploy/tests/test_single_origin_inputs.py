from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

from services.agent_runner.agent_host.invocation.host_runtime.__main__ import (
    _build_arg_parser,  # pyright: ignore[reportPrivateUsage]
)
from services.agent_runner.host_deploy.plist import (
    cloudflared_plist_label,
    render_cloudflared_config,
    render_cloudflared_plist,
)
from services.agent_runner.host_deploy.shared_pools import (
    _web_env,  # pyright: ignore[reportPrivateUsage]
)


def test_cloudflared_config_routes_every_hostname_to_the_single_origin() -> None:
    text = render_cloudflared_config(
        tunnel="t-1",
        credentials_file=Path("/h/t-1.json"),
        hostnames=("a.example.test", "b.example.test"),
        origin_port=18280,
    )
    assert text == (
        "tunnel: t-1\ncredentials-file: /h/t-1.json\ningress:\n"
        "  - hostname: a.example.test\n    service: http://127.0.0.1:18280\n"
        "  - hostname: b.example.test\n    service: http://127.0.0.1:18280\n"
        "  - service: http_status:404\n"
    )


@pytest.mark.parametrize(
    ("tunnel", "hostnames", "port"),
    [
        ("t 1", ("a.test",), 18280),
        ("t", ("a.test\n  - service: x",), 18280),
        ("t", (), 18280),
        ("t", ("a.test",), 0),
    ],
)
def test_cloudflared_config_rejects_unsafe_input(
    tunnel: str, hostnames: tuple[str, ...], port: int
) -> None:
    with pytest.raises(ValueError):
        _ = render_cloudflared_config(
            tunnel=tunnel, credentials_file=Path("/c.json"), hostnames=hostnames, origin_port=port
        )


def test_cloudflared_plist_is_a_keepalive_job_under_the_node_label(tmp_path: Path) -> None:
    raw = render_cloudflared_plist(
        host_home=tmp_path,
        user_home=tmp_path,
        cloudflared_bin=Path("/opt/cloudflared"),
        config_path=tmp_path / "cloudflared" / "config.yml",
        node_name="mini",
    )
    payload: dict[str, object] = plistlib.loads(raw)  # pyright: ignore[reportAny]
    assert (
        payload["Label"]
        == cloudflared_plist_label("mini")
        == "io.meiva.host.mini.sidecar.cloudflared"
    )
    assert payload["KeepAlive"] is True
    assert payload["ProgramArguments"] == [
        "/opt/cloudflared",
        "tunnel",
        "--config",
        str(tmp_path / "cloudflared" / "config.yml"),
        "--no-autoupdate",
        "run",
    ]


def test_single_origin_web_build_is_same_origin_and_default_build_is_unchanged() -> None:
    base = {"pnpm_bin": "pnpm", "node_bin": None, "extra_path": None, "user_home": None}
    plain = _web_env(**base, gateway_port=8280)  # pyright: ignore[reportArgumentType]
    single = _web_env(**base, gateway_port=18280, single_origin=True)  # pyright: ignore[reportArgumentType]
    assert "NEXT_PUBLIC_GATEWAY_PORT" not in plain
    assert single["NEXT_PUBLIC_GATEWAY_PORT"] == ""
    assert single["MEIVA_NODE_GATEWAY_URL"] == "http://127.0.0.1:18280"


def test_agent_host_takes_the_web_upstream_port_from_its_command_line() -> None:
    parser = _build_arg_parser()
    given = parser.parse_args(["--home", "/h", "--config", "/c", "--web-upstream-port", "18290"])
    assert given.web_upstream_port == 18290
    assert parser.parse_args(["--home", "/h", "--config", "/c"]).web_upstream_port is None


def test_cloudflared_config_keeps_access_enforcement_and_protocol() -> None:
    text = render_cloudflared_config(
        tunnel="t-1",
        credentials_file=Path("/h/t-1.json"),
        hostnames=("a.example.test",),
        origin_port=18280,
        access_team="team",
        access_aud=("aud1", "aud2"),
        protocol="http2",
    )
    assert text.splitlines()[:9] == [
        "tunnel: t-1",
        "credentials-file: /h/t-1.json",
        "protocol: http2",
        "originRequest:",
        "  access:",
        "    required: true",
        "    teamName: team",
        "    audTag:",
        "      - aud1",
    ]
    assert text.index("originRequest:") < text.index("ingress:")


@pytest.mark.parametrize(
    "access", [{"access_team": "team"}, {"access_aud": ("aud",)}, {"protocol": "tcp"}]
)
def test_cloudflared_access_must_be_complete_and_protocol_known(access: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        _ = render_cloudflared_config(
            tunnel="t",
            credentials_file=Path("/c.json"),
            hostnames=("a.test",),
            origin_port=18280,
            **access,  # pyright: ignore[reportArgumentType]
        )
