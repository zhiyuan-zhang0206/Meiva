from __future__ import annotations

from .adopt import AdoptionPlan, AdoptionSpec, apply_adoption, plan_adoption
from .contracts import AdoptionAction, AdoptionReport, DeployResult, HostLayout, PruneResult
from .fleet import (
    FleetConfig,
    FleetHostTarget,
    FleetRolloutResult,
    deploy_fleet,
    load_fleet_config,
)
from .node_deploy import NodeDeployer, build_default_deployer
from .plist import (
    find_legacy_staging_paths,
    host_plist_label,
    render_host_plist,
    render_web_plist,
    validate_clean_plist,
    web_plist_label,
)
from .web_deploy import WebDeployer, build_default_web_deployer

__all__ = [
    "AdoptionAction",
    "AdoptionPlan",
    "AdoptionReport",
    "AdoptionSpec",
    "DeployResult",
    "FleetConfig",
    "FleetHostTarget",
    "FleetRolloutResult",
    "HostLayout",
    "NodeDeployer",
    "PruneResult",
    "WebDeployer",
    "apply_adoption",
    "build_default_deployer",
    "build_default_web_deployer",
    "deploy_fleet",
    "find_legacy_staging_paths",
    "host_plist_label",
    "load_fleet_config",
    "plan_adoption",
    "render_host_plist",
    "render_web_plist",
    "validate_clean_plist",
    "web_plist_label",
]
