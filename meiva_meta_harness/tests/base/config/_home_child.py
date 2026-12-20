"""Fresh-interpreter probe for `base.paths.home`'s ambient bindings."""

import sys

from base import paths
from base.paths import home

scenario = sys.argv[1]
if scenario == "resolve_meiva_home":
    sys.stdout.write(f"{home.resolve_meiva_home()}\n")
elif scenario == "meiva_home":
    sys.stdout.write(f"{paths.meiva_home()}\n")
else:
    raise SystemExit(f"unknown scenario {scenario!r}")
