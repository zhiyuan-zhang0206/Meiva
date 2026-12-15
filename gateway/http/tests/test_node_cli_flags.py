from pathlib import Path

import pytest

from gateway.http.node import NodeArguments, build_parser


@pytest.mark.parametrize(
    ("url_flag", "token_flag"),
    [
        ("--owner-url", "--owner-token-file"),
        ("--host-url", "--host-token-file"),
        ("--host-url", "--owner-token-file"),
        ("--owner-url", "--host-token-file"),
    ],
)
def test_node_gateway_cli_accepts_host_and_owner_flags(
    tmp_path: Path, url_flag: str, token_flag: str
) -> None:
    parser = build_parser()
    home = tmp_path / "home"
    gateway_tok = tmp_path / "gw.tok"
    host_tok = tmp_path / "host.tok"

    args = parser.parse_args(
        [
            "--home",
            str(home),
            url_flag,
            "http://127.0.0.1:18281",
            "--token-file",
            str(gateway_tok),
            token_flag,
            str(host_tok),
        ],
        namespace=NodeArguments(),
    )

    assert args.home == home
    assert args.owner_url == "http://127.0.0.1:18281"
    assert args.token_file == gateway_tok
    assert args.owner_token_file == host_tok
