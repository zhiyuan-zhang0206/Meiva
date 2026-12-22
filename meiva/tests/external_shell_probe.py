# meiva:note
# Child process for the external-shell test: prints the help of `meiva.self`, then what calling
# its two Meiva-Harness-only members answers.
# Usage: `external_shell_probe.py <repo root>`; the root goes on `sys.path`, so the SDK is
# imported exactly as a bare script imports it.
# meiva:link meiva/self/README.md

import sys


def main() -> None:
    sys.path.insert(0, sys.argv[1])
    import meiva

    meiva.help(meiva.self)
    for call in (lambda: meiva.self.attach("x.png"), lambda: meiva.self.compact("summary")):
        try:
            call()
        except Exception as error:
            sys.stdout.write(f"REFUSED {error}\n")


if __name__ == "__main__":
    main()
