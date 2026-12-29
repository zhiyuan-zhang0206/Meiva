# meiva:note
# Child process for the external-shell test: prints the help of one SDK member, then what calling
# the two Meiva-Harness-only members of `meiva.self` answers.
# Usage: `external_shell_probe.py <repo root> <member under meiva>`; the root goes on `sys.path`,
# so the SDK is imported exactly as a bare script imports it.
# meiva:link meiva/self/README.md

import sys
from collections.abc import Callable
from operator import attrgetter


def _object_of[**P](function: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs) -> object:
    return function(*args, **kwargs)


def main() -> None:
    sys.path.insert(0, sys.argv[1])
    import meiva

    target = sys.argv[2]
    if target == "paths":
        from meiva.sdk_surface.context.process import process_context

        assert process_context.ambient_context() is None
        _ = sys.stdout.write(f"WORKSPACE {meiva.files.workspace()}\n")
        _ = sys.stdout.write(f"PERSONAL {meiva.memory.PERSONAL_PATH}\n")
        _ = sys.stdout.write(f"READ {meiva.files.read('sample.txt')}\n")
        out, err, code = meiva.shell.run("pwd -P", timeout=5)
        assert code == 0, err
        _ = sys.stdout.write(f"SHELL {out.strip()}\n")
        target = "skills"
    meiva.help(_object_of(attrgetter(target), meiva))
    for call in (lambda: meiva.self.attach("x.png"), lambda: meiva.self.compact("summary")):
        try:
            call()
        except RuntimeError as error:
            _ = sys.stdout.write(f"REFUSED {error}\n")


if __name__ == "__main__":
    main()
