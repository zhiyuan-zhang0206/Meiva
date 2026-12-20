# meiva:note
# External harness catalog specifications, binary resolution, and convergence engine.
# meiva:link meiva_meta_harness/harness/docs/cli-convergence.md

from __future__ import annotations

from meiva_meta_harness.host.env.harness.catalog import CATALOG as CATALOG
from meiva_meta_harness.host.env.harness.catalog import CLI_NAMES as CLI_NAMES
from meiva_meta_harness.host.env.harness.catalog import ConvergenceReport as ConvergenceReport
from meiva_meta_harness.host.env.harness.catalog import HarnessSpec as HarnessSpec
from meiva_meta_harness.host.env.harness.catalog import HarnessUpdateOutcome as HarnessUpdateOutcome
from meiva_meta_harness.host.env.harness.catalog import Installer as Installer
from meiva_meta_harness.host.env.harness.catalog import InstallKind as InstallKind
from meiva_meta_harness.host.env.harness.catalog import OutcomeStatus as OutcomeStatus
from meiva_meta_harness.host.env.harness.catalog import Rotation as Rotation
from meiva_meta_harness.host.env.harness.catalog import Store as Store
from meiva_meta_harness.host.env.harness.catalog import UpdateSource as UpdateSource
from meiva_meta_harness.host.env.harness.catalog import install_command as install_command
from meiva_meta_harness.host.env.harness.catalog import needs_cli_update as needs_cli_update
from meiva_meta_harness.host.env.harness.catalog import parse_cli_version as parse_cli_version
from meiva_meta_harness.host.env.harness.catalog import spec as spec
from meiva_meta_harness.host.env.harness.catalog import (
    staged_install_command as staged_install_command,
)
from meiva_meta_harness.host.env.harness.convergence import CommandResult as CommandResult
from meiva_meta_harness.host.env.harness.convergence import ShellRunner as ShellRunner
from meiva_meta_harness.host.env.harness.convergence import (
    converge_local_harness_clis as converge_local_harness_clis,
)

__all__ = [
    "CATALOG",
    "CLI_NAMES",
    "CommandResult",
    "ConvergenceReport",
    "HarnessSpec",
    "HarnessUpdateOutcome",
    "InstallKind",
    "Installer",
    "OutcomeStatus",
    "Rotation",
    "ShellRunner",
    "Store",
    "UpdateSource",
    "converge_local_harness_clis",
    "install_command",
    "needs_cli_update",
    "parse_cli_version",
    "spec",
    "staged_install_command",
]
