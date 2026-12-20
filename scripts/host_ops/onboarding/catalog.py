# meiva:note
# Re-export harness catalog and installer specifications from their owner in meiva_meta_harness.host.env.
# meiva:link base/lm/harness/docs/harness.md

from __future__ import annotations

from meiva_meta_harness.host.env.harness.catalog import (
    AUTO_UPDATE_CLIS,
    CATALOG,
    CLI_NAMES,
    HarnessSpec,
    Installer,
    InstallKind,
    Rotation,
    Store,
    install_command,
    is_upgrade_or_equal,
    parse_cli_version,
    spec,
    staged_install_command,
    version_key,
)

__all__ = [
    "AUTO_UPDATE_CLIS",
    "CATALOG",
    "CLI_NAMES",
    "HarnessSpec",
    "InstallKind",
    "Installer",
    "Rotation",
    "Store",
    "install_command",
    "is_upgrade_or_equal",
    "parse_cli_version",
    "spec",
    "staged_install_command",
    "version_key",
]
