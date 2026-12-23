"""Fresh-interpreter probe for `base.paths.home`'s ambient bindings."""

import sys

from base import paths

scenario = sys.argv[1]
if scenario == "meiva_home":
    sys.stdout.write(f"{paths.meiva_home()}\n")
else:
    raise SystemExit(f"unknown scenario {scenario!r}")
