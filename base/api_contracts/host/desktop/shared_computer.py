"""Desktop instructions shared by managed harnesses and local MCP clients."""


def shared_computer_rule(tools: str) -> str:
    """Name the tools as the session sees them."""
    return (
        f"For desktop apps, use Meiva's `{tools}` tools locally or with `host=` for another host. "
        "Never use the built-in Computer Use tools of any client or harness. "
        "Meiva's computer-mcp keeps macOS TCC permissions with MeivaPermissionsHelper, "
        "coordinates control leases and shows the #ED8755 overlay. "
        "Never use Computer Use for web pages. Use Chrome tools instead. "
        "Skip GUI automation when a CLI or API suffices. "
        "Prefer ax_tree and ax_act to pixel clicks. Call release_control when done."
    )
