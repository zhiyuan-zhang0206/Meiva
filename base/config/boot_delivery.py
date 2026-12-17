# meiva:note
# The startup delivery results a boot-lite owner reads.
#
# A refusal is a fact about one (process, home) pair, and only the owner that ran the delivery can
# say why it was refused: the credential-free URL a refused delivery leaves behind (`MEIVA_DB_URL`
# with no password) reads the same whether the ledger refused this process's runtime, the launcher
# delivered no login, or the home holds no active generation. Re-deriving the result from that URL
# through `read_database_delivery` therefore replaced "this process runs <cwd>, not the home's
# source checkout <source>" with "no database login was delivered by this process's startup entry",
# which hid the cause of a whole failed external-harness attach (#6418).
# meiva:link base/cluster/authority/docs/wiring.md

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from base.host.env.bootstrap import EnvBootResult
from base.host.env.dotenv_boot import read_database_delivery


# meiva:note
# The owner a process booted with -- `base.config`'s import tail prepares exactly one: the home it
# delivered for and the result it delivered. A later owner reading that same live environment
# captures those instead of re-deriving a result from what the boot left behind.
class ProcessBoot(Protocol):
    @property
    def home(self) -> Path | None: ...

    @property
    def env_boot(self) -> EnvBootResult | None: ...


# meiva:note
# The delivery result an owner captures: this process's own for this home, else what the
# environment's ledger says about the URL it holds. `process` is the owner the process booted
# with, or None for an owner that reads a handed environment -- another process's launch says
# nothing about this one.
def captured_env_boot(
    environment: Mapping[str, str],
    *,
    home: Path,
    process: ProcessBoot | None,
) -> EnvBootResult:
    if process is not None:
        delivered_home, delivered = process.home, process.env_boot
        if (
            delivered is not None
            and delivered_home is not None
            and delivered_home.resolve() == home.resolve()
        ):
            return delivered
    return read_database_delivery(environment, home=home)
