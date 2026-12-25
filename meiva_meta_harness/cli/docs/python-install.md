# Locked Python Installation

`meiva_meta_harness/cli/python_install.py` is a stdlib-only module runnable before project packages
exist. Invoke it with Python 3.12 and an explicit checkout; worktree setup runs
it under the interpreter `scripts/provision/project_python.py` finds, passed as
`--python`, when `.venv` does not yet exist or is on a Python that does not fit
(creating `.venv` and installing in one pass) and under `.venv/bin/python` when
re-bootstrapping. It neither creates cluster identity nor starts or provisions
services. The script explicitly locates
its checkout, including when `PYTHONSAFEPATH` disables implicit cwd imports.
That import-path bootstrap runs only at the standalone `__main__` entry;
loading the installer as a library leaves the caller's import path intact.

`meiva_meta_harness/cli/_python_index.py` reads one host index from uv settings or the pip settings
uv does not consume; the user's home and the platform are values the process entry
(`python_install.main()`) gives it, not reads of its own. The installer can pass the existing unit `mirror.env`; real
environment values win. Explicit environment values keep precedence
across both uv single-index aliases when a native command loads the unit files
before calling the installer. Additional indexes remain separate and are rejected
by the installer. These files are never rewritten by discovery. Users configure package-manager transport independently of cluster start.
Additional/explicit-only indexes fail rather than silently losing their source policy.

The lock-source lint runs before installation. Its stdlib implementation lives in
`base/toolchain/python_lock.py`; `scripts/lint/locks/python_lock.py` is a thin CLI
entry point. Both transports first run
offline, freshness-checked uv export to temporary hashed requirements, before
any uv command can create or recreate the target environment. When
`--no-offline-export` is passed (used by `scripts/setup-worktree.sh`, while
deploys and updates keep the strict `--offline-export` default), a failed
offline export retries once as `uv export --locked` without `--offline` so a
newly bumped locked wheel (such as a direct URL missing from the local cache)
can populate metadata without relaxing `--locked` or hash checks. A warm cache
still finishes on the first offline call with no network traffic, and an
explicit `UV_OFFLINE` value remains respected. This also protects
an existing environment whose managed interpreter now differs from the patch
version recorded in `pyvenv.cfg`: native sync may recreate it before checking
lock freshness. PyPI then uses native locked, inexact sync; a mirror installs the
exported artifacts with `uv pip install --no-deps --require-hashes`, then installs
one by one, with no dependency resolution, the two kinds of requirement that have
no artifact hash: git pins, named by their commit, and local directories (the
workspace members, and the root when it is itself a package). A remote requirement
or a local archive without a hash stays in the hash-checked file and is refused.
uv evaluates groups and markers; hashes prevent alternate mirror
artifacts, and the real checkout remains the editable target. Updates exclude
new dev installs but retain existing dev packages. Failure aborts the remaining
steps; neither branch mutates `uv.lock` or commits a derived requirements file.
This preflight preserves the environment on a stale lock; it is not an atomic
rollback of later network, build, or installation failures.

Every installing step (native sync, every mirror `uv pip install` step) passes an
explicit bytecode flag (`--compile-bytecode` by default, `--no-compile-bytecode`
when `--no-compile-bytecode` is given): `--no-config` hides `[tool.uv]
compile-bytecode` and `UV_COMPILE_BYTECODE` may be set in the caller's shell, so
the chosen mode is explicit. By default, the `.pyc` files of installed packages
exist before the first service imports them. uv compiles only what it installs
into site-packages: the checkout's editable source gets its `.pyc` from the first
import, and a package already installed uncompiled is not recompiled.
A production `uv sync` passes `--compile-bytecode`; ephemeral
development worktrees (`scripts/setup-worktree.sh`) pass `--no-compile-bytecode`
so site-packages remain CoW-cloned from the uv cache with zero `.pyc` writes.

Every uv step runs with `--no-config`, which also makes uv ignore
`.python-version` and accept any interpreter meeting `requires-python`. The steps
that can create the environment (native sync, mirror `uv venv`) therefore pass
the checkout's `.python-version` pin, or the caller's explicit `--python`, as
`--python`. The offline export stays unpinned: it is universal, and a missing
pinned interpreter must remain fetchable by the creating step. Native sync
recreates an existing environment whose interpreter misses the pin. The mirror
transport asks an existing target's interpreter for its own version (never a
directory name or `pyvenv.cfg`): a match is reused; a mismatch with
`.python-version` prints the old and new versions, removes the checkout's own
`.venv` and creates it on the pin. It refuses to remove a symlinked `.venv` or
one that resolves outside the checkout. An explicit `--python` is the caller's
choice, so its existing target is reused without that check.

Configuration precedence, limits, and first-rollout cautions:
[Machine Python indexes](../../../docs/conventions/dev-setup.md#machine-python-indexes).
