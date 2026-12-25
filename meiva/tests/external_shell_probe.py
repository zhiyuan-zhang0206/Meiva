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

    meiva.help(_object_of(attrgetter(sys.argv[2]), meiva))
    for call in (lambda: meiva.self.attach("x.png"), lambda: meiva.self.compact("summary")):
        try:
            call()
        except RuntimeError as error:
            _ = sys.stdout.write(f"REFUSED {error}\n")


if __name__ == "__main__":
    main()
