# meiva:note
# External harness catalog specifications, binary resolution, and convergence engine.
# meiva:link base/lm/harness/docs/cli-convergence.md

from __future__ import annotations

from mmhr.host.env.harness.catalog import AUTO_UPDATE_CLIS as AUTO_UPDATE_CLIS
from mmhr.host.env.harness.catalog import CATALOG as CATALOG
from mmhr.host.env.harness.catalog import (
    CLAUDE_REQUIRED_FLAGS as CLAUDE_REQUIRED_FLAGS,
)
from mmhr.host.env.harness.catalog import CLI_NAMES as CLI_NAMES
from mmhr.host.env.harness.catalog import ConvergenceReport as ConvergenceReport
from mmhr.host.env.harness.catalog import HarnessSpec as HarnessSpec
from mmhr.host.env.harness.catalog import HarnessUpdateOutcome as HarnessUpdateOutcome
from mmhr.host.env.harness.catalog import Installer as Installer
from mmhr.host.env.harness.catalog import InstallKind as InstallKind
from mmhr.host.env.harness.catalog import OutcomeStatus as OutcomeStatus
from mmhr.host.env.harness.catalog import Rotation as Rotation
from mmhr.host.env.harness.catalog import Store as Store
from mmhr.host.env.harness.catalog import UpdateSource as UpdateSource
from mmhr.host.env.harness.catalog import install_command as install_command
from mmhr.host.env.harness.catalog import is_upgrade_or_equal as is_upgrade_or_equal
from mmhr.host.env.harness.catalog import parse_cli_version as parse_cli_version
from mmhr.host.env.harness.catalog import spec as spec
from mmhr.host.env.harness.catalog import (
    staged_install_command as staged_install_command,
)
from mmhr.host.env.harness.catalog import version_key as version_key
from mmhr.host.env.harness.convergence import CommandResult as CommandResult
from mmhr.host.env.harness.convergence import (
    InUseInspector as InUseInspector,
)
from mmhr.host.env.harness.convergence import ShellRunner as ShellRunner
from mmhr.host.env.harness.convergence import (
    converge_local_harness_clis as converge_local_harness_clis,
)

__all__ = [
    "AUTO_UPDATE_CLIS",
    "CATALOG",
    "CLAUDE_REQUIRED_FLAGS",
    "CLI_NAMES",
    "CommandResult",
    "ConvergenceReport",
    "HarnessSpec",
    "HarnessUpdateOutcome",
    "InUseInspector",
    "InstallKind",
    "Installer",
    "OutcomeStatus",
    "Rotation",
    "ShellRunner",
    "Store",
    "UpdateSource",
    "converge_local_harness_clis",
    "install_command",
    "is_upgrade_or_equal",
    "parse_cli_version",
    "spec",
    "staged_install_command",
    "version_key",
]
