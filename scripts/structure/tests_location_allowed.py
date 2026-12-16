"""The top-level tests that may stay in `tests/`: what stays by design and what is registered.

Read by `scripts/structure/tests_location.py` (the rule is in its header). Two tables, both keyed by
repo-relative POSIX path:

- `BY_DESIGN`: a directory (trailing slash) or a file with no package to move to. Each carries a
  one-line reason. It repeats `placement.TOP_LEVEL_*` (`scripts/structure/placement.py`), which
  `scripts/structure/tests/test_tests_location.py` keeps in sync, plus `tests/ui/`, whose every
  test checks a ui artifact and so has no package home either.
- `ALLOWED`: one test file with a category and a one-line reason a reviewer can check.
  `contract`: it reads repository artifacts no package owns (workflows, `pyproject.toml`,
  `db/schema.sql`, migrations, `ui/`, `schedules/`, `deploy/`, skill scripts, the test harness
  itself) or scans the whole tree. `integration`: it spans units that may not import each other,
  so no package may hold it. An entry whose file is gone, that no longer needs one (it moved under
  `BY_DESIGN`) or that has another category or an empty reason fails the lint.
  A complete root subject proof needs no entry: those files use the shared facts
  on each check, and unresolved inputs prevent admission. Remaining entries retain
  their existing policy until their actual artifact or integration subjects can
  be proved without a path exception. There is no tests-location baseline.
"""

from __future__ import annotations

from typing import Literal

Category = Literal["contract", "integration"]

# meiva:note
# Why the placement rule exists and what a top-level test owes: a test beside its subject moves with
# it and may reach that package's internals, while a root test whose whole subject is one module
# reads as repository-wide coverage while proving one directory's worth. The gate asks for the
# proof, not a move for its own sake, and a moved test carries its autouse fixtures itself.
WHY = (
    "a test belongs beside the subject it proves: it moves when the subject moves, and it may reach "
    "that package's internals, while a root test whose whole subject is one module reads as "
    "repository-wide coverage and proves one directory's — so a top-level test owes evidence that "
    "no directory smaller than the repository holds its subject, and whoever moves one carries its "
    "autouse fixtures, which a `git mv` leaves behind"
)

# meiva:note
# The document that states where a test belongs; the gate and `--suggest` both print it, so the
# reason is written once for both.
DOC = "tests/README.md (where to put tests)"

BY_DESIGN: dict[str, str] = {
    "tests/e2e/": "end-to-end tests drive the whole stack from outside every package",
    "tests/factories/": "shared test-data factories",
    "tests/fixtures/": "shared fixture plugins loaded by the root conftest.py",
    "tests/integration/test_grafana_native_runtime.py": "real-process proof with its own CI wiring",
    "tests/ui/": "tests of ui artifacts (Android overlay and update check, app CI and release workflows); ui/ is not a Python package",
}

ALLOWED: dict[str, tuple[Category, str]] = {
    "tests/components/agent/test_compact_contract.py": (
        "contract",
        "the compaction triggers point at the meiva.self.compact contract in meiva_builtins/commands/compact.md",
    ),
    "tests/components/meiva/test_migration_baseline.py": (
        "contract",
        "asserts the baseline schema and trigger contracts of db/schema.sql and migrations/",
    ),
    "tests/components/base/test_agents_meta_spawner.py": (
        "contract",
        "asserts the agents_meta spawner-lineage constraints the schema enforces",
    ),
    "tests/components/base/test_config_lite_table.py": (
        "contract",
        "drift locks of the generated config index, base/host/env/config_lite_table.json, against its generator and the live registry",
    ),
    "tests/components/base/test_crash_row_writers.py": (
        "contract",
        "scans every production module for writers of the crash-row predicate fields",
    ),
    "tests/components/base/test_proc_contract.py": (
        "contract",
        "scans the git-driving modules of the whole tree for subprocess.run timeouts",
    ),
    "tests/components/base/test_scan_contract.py": (
        "contract",
        "scans every first-party skill of the repository for critical findings",
    ),
    "tests/components/base/test_schedule_timezone.py": (
        "contract",
        "scans the schedules/ templates for the cluster wall clock",
    ),
    "tests/components/base/test_shutdown.py": (
        "integration",
        "signal registration proven against real supervised daemons of agent host, agent ops and meiva-root: spans base, services.agent_runner.agent_host, services.agent_runner.agent_ops, services.supervision.meiva_root, no one of which may import all the others",
    ),
    "tests/components/base/test_uvicorn_stdlib_intercept.py": (
        "integration",
        "stdlib logging of a real uvicorn server reaches the base handler through the gateway and the memory-search service: spans base, gateway, services.derived.memory_search, no one of which may import all the others",
    ),
    "tests/ci/test_backend_test_gate.py": (
        "contract",
        "reads the require-test-gate action and .github/workflows/ci.yml",
    ),
    "tests/ci/test_collection_guard.py": (
        "contract",
        "tests the collection guard plugin, tests/fixtures/collection_guard.py",
    ),
    "tests/ci/test_collection_roots.py": (
        "contract",
        "checks pyproject testpaths and ci.yml against every tests/ directory in the tree",
    ),
    "tests/ci/test_host_platform_marker.py": (
        "contract",
        "tests the requires_host plugin, tests/fixtures/host_platform.py",
    ),
    "tests/ci/test_leak_guard.py": (
        "contract",
        "tests the root leak guard plugin, tests/fixtures/leak_guard.py",
    ),
    "tests/ci/test_leak_guard_cost.py": (
        "contract",
        "tests the cost of the root leak guard plugin, tests/fixtures/leak_guard.py",
    ),
    "tests/ci/test_owned_gateway_port.py": (
        "contract",
        "runs the real-uvicorn inherited-socket proof with the e2e harness (tests/e2e/process_support.py), wired by .github/workflows/e2e-owned-port.yml",
    ),
    "tests/ci/test_path_scopes.py": (
        "contract",
        "tests the PATH_SCOPES plugin, tests/fixtures/path_scopes.py",
    ),
    "tests/ci/test_tests_dir_scope.py": (
        "contract",
        "checks the .pre-commit-config.yaml hook file patterns and the default scans of the lints against the whole tree's test directories",
    ),
    "tests/ci/test_pgbouncer_pin.py": (
        "contract",
        "keeps .github/actions/install-pg-redis and scripts/provision/database.sh on one PgBouncer pin",
    ),
    "tests/ci/prepush/test_prepush_branch_diff.py": (
        "contract",
        "runs scripts/hooks/prepush-branch-lint.sh and its scratch-checkout runner in throwaway repositories",
    ),
    "tests/ci/prepush/test_prepush_hook_runs.py": (
        "contract",
        "runs the scripts/prepush-*.sh and precommit-eslint.sh wrappers against .pre-commit-config.yaml in throwaway repositories",
    ),
    "tests/ci/test_prepush_hooks.py": (
        "contract",
        "runs .pre-commit-config.yaml and the scripts/prepush-*.sh hooks as processes",
    ),
    "tests/ci/prepush/test_prepush_selection.py": (
        "contract",
        "runs the scripts/prepush-*.sh and precommit-eslint.sh hooks against .pre-commit-config.yaml in throwaway repositories",
    ),
    "tests/ci/test_pyright_test_environments.py": (
        "contract",
        "checks the pyright test environments in pyproject.toml against every tests/ directory",
    ),
    "tests/ci/test_redis_pin.py": (
        "contract",
        "keeps the install paths that read scripts/provision/database.sh on one Redis series",
    ),
    "tests/ci/test_schedule_identity.py": (
        "contract",
        "scans the tracked Python sources under schedules/ for an identity a script asserted for itself",
    ),
    "tests/ci/test_shard_counts.py": (
        "contract",
        "checks .github/workflows/ci.yml against scripts/ci/shard_counts.py",
    ),
    "tests/ci/test_structure_codegen.py": (
        "contract",
        "keeps ci.yml, .pre-commit-config.yaml and ui/web/openapi.json in step with the codegen coverage",
    ),
    "tests/ci/test_version_pins.py": (
        "contract",
        "keeps pyproject.toml, the app crate, the frontend package, their lockfiles, the OpenAPI document and the release docs on one product version",
    ),
    "tests/ci/test_workflow_paths.py": (
        "contract",
        "scans every .github/workflows file for unfiltered pull_request/push triggers",
    ),
    "tests/components/cli/test_converge_lgtm_contract.py": (
        "contract",
        "the rendered LGTM configs equal the repository's deploy/lgtm provisioning files (loki.yaml, datasources.yml) and the native Loki template ships the noise-reducing log level",
    ),
    "tests/components/cli/test_main_dispatch_contract.py": (
        "contract",
        "scans the repository root for entry points that declare the database gate exemption",
    ),
    "tests/integration/browser_http/test_consolidated_agent_host_process.py": (
        "integration",
        "real-process proof of consolidated agent_host --browser-port serving browser_http SSE and sessions across agent_host and browser_http",
    ),
    "tests/integration/browser_http/test_node_chat_questions_quote_process.py": (
        "integration",
        "real-process proof of operator chat questions and quote flows across agent_host, host_runtime, and browser_http",
    ),
    "tests/integration/browser_http/test_node_chat_view_process.py": (
        "integration",
        "real-process proof of chat_view state across agent_host, operator relay, and browser_http",
    ),
    "tests/integration/browser_http/test_node_file_transfer.py": (
        "integration",
        "real-process proof of operator file transfer across agent_host, operator relay, and browser_http",
    ),
    "tests/integration/browser_http/test_node_gateway_process.py": (
        "integration",
        "real-process proof of node browser_http, agent_host, and cli operator commands across services and cli",
    ),
    "tests/integration/browser_http/test_node_history_process.py": (
        "integration",
        "real-process proof of operator history reads across agent_host and browser_http",
    ),
    "tests/integration/browser_http/test_node_message_files_process.py": (
        "integration",
        "real-process proof of message attachments across agent_host, operator relay, and browser_http",
    ),
    "tests/integration/browser_http/test_node_operator_relay_process.py": (
        "integration",
        "real-process proof of cross-host operator relay across agent_host and browser_http",
    ),
    "tests/integration/browser_http/test_node_operator_schedules_process.py": (
        "integration",
        "real-process proof of operator schedules across agent_host, host_schedules, and browser_http",
    ),
    "tests/integration/browser_http/test_node_schedules.py": (
        "integration",
        "real-process proof of node schedules API across agent_host, host_db, and browser_http",
    ),
    "tests/integration/browser_http/test_node_status.py": (
        "integration",
        "real-process proof of node status and usage API across agent_host, host_db, and browser_http",
    ),
    "tests/integration/browser_http/test_node_work_steps_process.py": (
        "integration",
        "real-process proof of scoped SSE work steps across agent_host, operator relay, and browser_http",
    ),
    "tests/integration/test_impersonation_audit_root_inventory.py": (
        "contract",
        "scans every production module for audit-construction roots against a classified inventory",
    ),
    "tests/components/plugins/test_grafana_dashboard_render.py": (
        "contract",
        "compares the rendered dashboard with deploy/lgtm/config/grafana/provisioning/dashboards/meiva-ops-main.json",
    ),
    "tests/components/plugins/test_plugin_metrics_logql.py": (
        "contract",
        "checks the shipped plugin metrics against the deploy/lgtm dashboard queries",
    ),
    "tests/scripts/structure/test_placement_contract.py": (
        "contract",
        "scans the tests of every tool under scripts/ for the home of their sample trees",
    ),
    "tests/scripts/alert_rules/test_billing_rule_fires_on_the_first_occurrence.py": (
        "contract",
        "validates the billing rule of deploy/lgtm/config/grafana/provisioning/alerting/rules.yml",
    ),
    "tests/scripts/alert_rules/test_infra_machine_label_rollout.py": (
        "contract",
        "validates the machine-label rollout of the infra rules in deploy/lgtm/config/grafana/provisioning/alerting/rules.yml",
    ),
    "tests/scripts/alert_rules/test_platform_watch_rules.py": (
        "contract",
        "validates the platform watch rules of deploy/lgtm/config/grafana/provisioning/alerting/rules.yml",
    ),
    "tests/scripts/test_alert_rules.py": (
        "contract",
        "validates deploy/lgtm/config/grafana/provisioning/alerting/rules.yml",
    ),
    "tests/scripts/test_alert_notification_policy.py": (
        "contract",
        "validates the notification policy of deploy/lgtm/config/grafana/provisioning/alerting/contact.yml",
    ),
    "tests/scripts/test_alert_rules_signals.py": (
        "contract",
        "validates the signal rules of deploy/lgtm/config/grafana/provisioning/alerting/rules.yml against the declared events",
    ),
    "tests/scripts/test_audit_branch_protection_contract.py": (
        "contract",
        "the branch-protection audit's required status checks match job names in .github/workflows/ci.yml",
    ),
    "tests/scripts/test_ci_artifact_policy.py": (
        "contract",
        "reads the artifact-publishing steps of .github/workflows/ci.yml",
    ),
    "tests/scripts/test_ci_secret_scanning.py": (
        "contract",
        "reads the CI secret-scanning policy: ci.yml, .gitleaks.toml, .gitguardian.yml, .pre-commit-config.yaml",
    ),
    "tests/scripts/test_ci_test_selection.py": (
        "contract",
        "reads the test-selection wiring of .github/workflows/ci.yml",
    ),
    "tests/scripts/test_refresh_test_durations_contract.py": (
        "contract",
        "the shard counts and coverage arguments track both workflow matrices of .github/workflows/ci.yml",
    ),
    "tests/scripts/test_test_selector_contract.py": (
        "contract",
        "every lint-family test file on disk is pinned in the selector, and no pin is stale",
    ),
    "tests/scripts/test_toolchain_uv_pin.py": (
        "contract",
        "keeps the workflows and scripts/provision/toolchain.sh on one uv version",
    ),
    "tests/scripts/test_update_model_pricing_contract.py": (
        "contract",
        "the reconcile tests run against the reviewed catalog base/lm/pricing/pricing_catalog_archive.json, and the update-model-pricing workflow runs only trusted main code with write permissions",
    ),
    "tests/scripts/test_worktree_sh_clean.py": (
        "contract",
        "runs scripts/worktree.sh clean as a process against throwaway repositories",
    ),
    "tests/components/services/test_meiva_root_custody_contract.py": (
        "contract",
        "compiles the permissions helper's Swift source with tests/components/services/helper_child_custody.swift and checks the native reaper cannot race owned signal delivery",
    ),
    "tests/skills/test_inspect_a_trace_fetch.py": (
        "contract",
        "tests the scripts of the .agents/skills/inspect-a-trace skill",
    ),
    "tests/harness/test_asyncio_stall_probe.py": (
        "contract",
        "tests the CI stall probe, tests/asyncio_stall_probe.py",
    ),
    "tests/harness/test_attribution_gate_workflow.py": (
        "contract",
        "runs the shell of .github/workflows/attribution-gate.yml against a mock GitHub API, including the committed .github/PULL_REQUEST_TEMPLATE.md as a pull request body",
    ),
    "tests/harness/test_ci_issue_workflow.py": (
        "contract",
        "runs the CI result and issue lifecycle shell against a local GitHub fake",
    ),
    "tests/harness/test_ci_rerun_workflow.py": (
        "contract",
        "runs the shell of .github/workflows/ci-rerun.yml against a mock GitHub API",
    ),
    "tests/contracts/test_db_check_enum_sync.py": (
        "contract",
        "keeps Python enums in step with the CHECK constraints in db/schema.sql",
    ),
    "tests/harness/test_home_isolation.py": (
        "contract",
        "checks the process state established by the repository conftest and verifies that a nested conftest defers to it",
    ),
    "tests/harness/test_e2e_residue_sweep.py": (
        "contract",
        "tests the e2e residue reaper, tests/e2e/process_support.py",
    ),
    "tests/harness/test_e2e_truncate_retry.py": (
        "contract",
        "tests the deadlock-retried TRUNCATE helper, tests/e2e/_truncate.py",
    ),
    "tests/harness/test_env_guard_canary.py": (
        "contract",
        "tests that the env guard of the test harness fires on a simulated e2e leak",
    ),
    "tests/harness/test_event_fixtures.py": (
        "contract",
        "the shared wire-format fixtures, tests/fixtures/events, parse through the event adapter and cover every system role",
    ),
    "tests/harness/test_helperproc.py": (
        "contract",
        "helper process wire contract and execution isolation driven over temporary sockets and child processes",
    ),
    "tests/contracts/test_meizel_data.py": (
        "contract",
        "pins this repository's checker data (meizel.toml roles against pyproject.toml, the meizel.policy.toml allowance counts, approved patch sites and TypeScript test doubles); the checker is an installed dependency",
    ),
    "tests/contracts/test_lint_contextvars_allowlist.py": (
        "contract",
        "probes the ruff contextvars ban configured in pyproject.toml",
    ),
    "tests/contracts/test_lint_event_kinds.py": (
        "contract",
        "scans every production module against the event registry",
    ),
    "tests/contracts/test_lint_fixture_scope_contract.py": (
        "contract",
        "the fixture-scope lint reads the real tests/e2e/conftest.py: flags it in its pre-fix shape and when its package init is deleted, and matches its fixture body's env keys",
    ),
    "tests/contracts/test_lint_fixture_secret_prefix.py": (
        "contract",
        "scans every test tree in the repository for a credential fixture a secret scanner would report",
    ),
    "tests/contracts/test_lint_marker_contract.py": (
        "contract",
        "scans every system-note writer in agent/, meiva_builtins/ and demos/ for a NoteTag value",
    ),
    "tests/contracts/test_lint_truncate_isolation.py": (
        "contract",
        "keeps the per-test TRUNCATE list in step with db/schema.sql and migrations/",
    ),
    "tests/contracts/test_workflow_trigger_contract.py": (
        "contract",
        "compares every workflow's trigger set with the table this repository declares",
    ),
    "tests/harness/test_os_job_leak_guard.py": (
        "contract",
        "tests the session OS-job leak guard, tests/_os_jobs.py",
    ),
}


# meiva:note
# Return the reason a top-level path stays in tests/ by design, or None.
def stays_by_design(rel: str) -> str | None:
    for path, reason in BY_DESIGN.items():
        if rel == path or (path.endswith("/") and rel.startswith(path)):
            return reason
    return None
