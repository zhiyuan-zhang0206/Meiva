from pathlib import Path

import pytest

from gateway.http.node import NodeArguments, build_parser


def test_node_gateway_cli_accepts_host_flags(tmp_path: Path) -> None:
    parser = build_parser()
    home = tmp_path / "home"
    gateway_tok = tmp_path / "gw.tok"
    host_tok = tmp_path / "host.tok"

    args = parser.parse_args(
        [
            "--home",
            str(home),
            "--host-url",
            "http://127.0.0.1:18281",
            "--token-file",
            str(gateway_tok),
            "--host-token-file",
            str(host_tok),
        ],
        namespace=NodeArguments(),
    )

    assert args.home == home
    assert args.host_url == "http://127.0.0.1:18281"
    assert args.token_file == gateway_tok
    assert args.host_token_file == host_tok

    # domain-owner-ok: verifies removed legacy --owner-* CLI flags are rejected
    for legacy_flag in ("--owner-url", "--owner-token-file"):
        with pytest.raises(SystemExit):
            _ = parser.parse_args(
                [
                    "--home",
                    str(home),
                    "--host-url",
                    "http://127.0.0.1:18281",
                    "--token-file",
                    str(gateway_tok),
                    "--host-token-file",
                    str(host_tok),
                    legacy_flag,
                    "x",
                ],
                namespace=NodeArguments(),
            )
