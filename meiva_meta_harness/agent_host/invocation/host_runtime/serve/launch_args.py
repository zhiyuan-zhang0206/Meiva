import argparse
from pathlib import Path


class HostArguments(argparse.Namespace):
    home: Path
    config: Path
    browser_host: str
    browser_port: int | None
    web_upstream_port: int | None
    browser_origin: list[str]
    browser_session_db: Path | None
    browser_token_file: Path | None
    browser_tls_cert_file: Path | None
    browser_tls_key_file: Path | None
    external_mcp_issuer_url: str | None
    external_mcp_allow_fake_ip_webhooks: bool
    embedding_endpoint: str | None
    embedding_model: str | None
    embedding_revision: str | None


def build_arg_parser(*, exit_on_error: bool = True) -> argparse.ArgumentParser:
    """The host command line; the deploy cutover derives and checks host plists with it."""
    parser = argparse.ArgumentParser(
        description="Run a MetaHarness Agent Host.", exit_on_error=exit_on_error
    )
    _ = parser.add_argument("--home", type=Path, required=True, help="Absolute node home")
    _ = parser.add_argument(
        "--config", type=Path, required=True, help="Node JSON config in the node home"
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
    _ = parser.add_argument("--external-mcp-issuer-url", default=None)
    _ = parser.add_argument(
        "--external-mcp-allow-fake-ip-webhooks",
        action="store_true",
        help="Allow DNS-resolved 198.18.0.0/15 TUN fake-IP targets for external MCP webhooks",
    )
    _ = parser.add_argument("--embedding-endpoint", default=None)
    _ = parser.add_argument("--embedding-model", default=None)
    _ = parser.add_argument("--embedding-revision", default=None)
    return parser
