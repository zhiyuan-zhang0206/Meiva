"""Fresh-interpreter probe for `base.paths`'s ambient bindings: one answered path a line."""

import os
import sys
from pathlib import Path

from base import paths

scenario = sys.argv[1]
if scenario == "meiva_home":
    answers = [paths.meiva_home()]
elif scenario == "follow":
    before = paths.meiva_home()
    os.environ["MEIVA_HOME"] = sys.argv[2]
    answers = [before, paths.meiva_home()]
elif scenario == "logs_dir":
    answers = [paths.logs_dir(home=Path(sys.argv[2]))]
else:
    raise SystemExit(f"unknown scenario {scenario!r}")
sys.stdout.writelines(f"{answer}\n" for answer in answers)
