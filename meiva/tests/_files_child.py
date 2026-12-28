"""`meiva.files` in a process with no agent identity, under the `$HOME` its parent chose."""

import sys

import meiva

scenario = sys.argv[1]
if scenario == "relative":
    sys.stdout.write(f"{meiva.files.workspace_base()}\n{meiva.files.read('foo.txt')}")
    meiva.files.write("out.txt", "hi")
elif scenario == "tilde":
    sys.stdout.write(meiva.files.read("~/tilde.txt"))
else:
    raise SystemExit(f"unknown scenario {scenario!r}")
