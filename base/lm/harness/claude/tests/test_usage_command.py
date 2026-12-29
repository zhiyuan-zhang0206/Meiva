from pathlib import Path

from base.lm.harness.claude import claude_usage_command


def test_claude_usage_keeps_slash_commands_and_account_credentials_available() -> None:
    executable = Path("/bin/claude")
    assert claude_usage_command(executable) == (
        str(executable),
        "-p",
        "/usage",
        "--output-format",
        "json",
        "--no-session-persistence",
        "--max-turns",
        "1",
        "--tools",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--setting-sources",
        "",
    )
