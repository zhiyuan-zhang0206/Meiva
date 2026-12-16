import sys

from cli.parsers import command_options, parse_args

if __name__ == "__main__":
    assert command_options()
    assert callable(parse_args(["pty", "status"]).func)
    assert "base.config" not in sys.modules
    assert "cli.commands.pty" not in sys.modules
