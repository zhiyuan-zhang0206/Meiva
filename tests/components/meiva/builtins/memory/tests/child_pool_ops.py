"""Child process for the `pool_ops` home tests: a from-scratch interpreter importing `pool_ops`.

Usage: `child_pool_ops.py <pool_dir|machine_name|import_side_effects>`; prints the result.
"""

import sys
from pathlib import Path

before = set(sys.modules)
from meiva_builtins.features.memory import pool_ops  # noqa: E402

after = set(sys.modules)


def resolve_meiva_home() -> Path:
    from base.paths.home import resolve_meiva_home as resolve

    return resolve()


fn = sys.argv[1]
if fn == "pool_dir":
    print(str(pool_ops.pool_dir(resolve_meiva_home())))
elif fn == "machine_name":
    import os

    from base.paths.home import user_home

    print(pool_ops.machine_name(environ=os.environ, user_home=user_home()))
elif fn == "follows_variable":
    import os

    from meiva import memory as sdk
    from meiva.sdk_surface import process_context
    from meiva.support.context import MeivaContext

    for home in sys.argv[2:]:
        os.environ["MEIVA_HOME"] = home
        process_context.unbind_context()
        process_context.bind_context(MeivaContext(meiva_home=Path(home)))
        print(pool_ops.pool_dir(resolve_meiva_home()), sdk.SHARED_PATH)
elif fn == "import_side_effects":
    # Nothing beyond pool_ops itself and its own (stdlib) imports should load as a side effect --
    # in particular, no sibling submodule that does plugin/hook declaration (plugin.py, sdk.py,
    # meiva_meta_harness.py, setup.py, ...).
    print(
        ",".join(
            sorted(m for m in after - before if m.startswith("meiva_builtins.features.memory"))
        )
    )
else:
    raise ValueError(f"unknown fn {fn!r}")
