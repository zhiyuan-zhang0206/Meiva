# meiva:note
# Child process for `test_env_bootstrap_launcher_env.py`: imports the bootstrap in a fresh
# interpreter, then prints the environment a process started after it inherits, as `env -0` writes it.

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tests.fixtures import env_bootstrap

_ = env_bootstrap
_ = subprocess.run(["env", "-0"], check=True)
