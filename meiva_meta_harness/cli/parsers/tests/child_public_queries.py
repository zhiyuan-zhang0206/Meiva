import sys

from meiva_meta_harness.cli.parsers import command_options, parse_args

if __name__ == "__main__":
    assert command_options()
    assert callable(parse_args(["logs", "rotate"]).func)
    assert "base.config" not in sys.modules
    assert "meiva_meta_harness.cli.commands.observability.logs" not in sys.modules
