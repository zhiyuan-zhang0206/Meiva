"""The top-level tests that may stay in `tests/`: what stays by design and what is registered.

Read by `scripts/structure/tests_location.py` (the rule is in its header). Two tables, both keyed by
repo-relative POSIX path:

- `BY_DESIGN`: a directory (trailing slash) or a file with no package to move to. Each carries a
  one-line reason. It repeats `placement.TOP_LEVEL_*` (`scripts/structure/placement.py`), which
  `scripts/structure/tests/test_tests_location.py` keeps in sync, plus `tests/ui/`, whose every
  test checks a ui artifact and so has no package home either.
- `ALLOWED`: one test file with a category and a one-line reason a reviewer can check.
  `contract`: it reads repository artifacts no package owns (workflows, `pyproject.toml`,
  `ui/`, `schedules/`, `deploy/`, skill scripts, the test harness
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
    "tests/ui/": "tests of ui artifacts (Android overlay and update check, app CI and release workflows); ui/ is not a Python package",
}

ALLOWED: dict[str, tuple[Category, str]] = {
    "tests/components/meiva/sdk/tests/namespaces/agents/test_schedule_process_refusals.py": (
        "integration",
        "exercises schedule-process SDK calls with the MH model owner and the Host socket fixture",
    ),
    "tests/components/meiva/sdk/tests/namespaces/sdk_surface/test_wraps.py": (
        "integration",
        "exercises SDK wrapping and activation telemetry against the MH model installation",
    ),
    "tests/components/meiva/builtins/memory/tests/scaffolding/test_repositories.py": (
        "integration",
        "exercises MMH memory setup and Git ownership with the built-in memory pool scripts",
    ),
    "tests/components/meiva/builtins/self_evolution/tests/test_meiva_self_evolution_plugin.py": (
        "integration",
        "binds SDK context and built-in records to the MH compaction hook",
    ),
    "tests/components/meiva/sdk/support/sessions/pty/tests/test_client_connect_wait.py": (
        "integration",
        "exercises the SDK socket client with the MMH socket fixture",
    ),
    "tests/components/meiva/sdk/support/sessions/pty/tests/test_socket_dir.py": (
        "integration",
        "exercises SDK socket permissions with the MMH short Unix socket fixture",
    ),
    "tests/components/meiva/sdk/support/sessions/tests/test_backend.py": (
        "integration",
        "runs SDK shell commands through the MMH persistent PTY service",
    ),
    "tests/components/meiva/sdk/support/sessions/tests/test_log_prefix.py": (
        "integration",
        "compares the SDK session header with the MMH persistent PTY log writer",
    ),
    "tests/components/meiva/sdk/support/sessions/tests/test_poll_until.py": (
        "contract",
        "proves the shared polling helper under the repository test tree",
    ),
    "tests/components/meiva/sdk/support/sessions/tests/test_pty_backend.py": (
        "integration",
        "exercises the SDK session backend against the MMH PTY service",
    ),
    "tests/components/meiva/sdk/tests/bootstrap/test_external_caller_meiva.py": (
        "integration",
        "starts an external SDK caller and checks the installed surface against its process identity",
    ),
    "tests/components/meiva/sdk/tests/bootstrap/test_lazy_lm_import.py": (
        "contract",
        "inspects a fresh SDK process for imports of the independent harness model stack",
    ),
    "tests/components/meiva/sdk/tests/bootstrap/test_mcps_help.py": (
        "integration",
        "checks SDK help against the configured MCP catalog as an external caller",
    ),
    "tests/components/meiva/sdk/tests/bootstrap/test_sdk_credentials.py": (
        "integration",
        "checks SDK installation and first use against Host bootstrap credentials",
    ),
    "tests/components/meiva/sdk/tests/bootstrap/test_sdk_disable.py": (
        "contract",
        "starts fresh interpreter processes to check the installed SDK namespace against launch settings",
    ),
    "tests/components/meiva/sdk/tests/namespaces/sdk_surface/test_help_profile.py": (
        "integration",
        "checks SDK help against the MH model catalog and external harness context",
    ),
    "tests/components/meiva/sdk/tests/namespaces/sdk_surface/test_help_renderer.py": (
        "integration",
        "renders the SDK surface with the MH model owner and real reloadable source files",
    ),
    "tests/components/meiva/sdk/tests/namespaces/sdk_surface/test_namespace_surface_pin.py": (
        "integration",
        "checks the public SDK after the MH and built-in surfaces are installed",
    ),
    "tests/components/meiva/sdk/tests/namespaces/self/test_machine_spec_fresh_process.py": (
        "contract",
        "inspects a clean interpreter for forbidden model, plugin and database imports during SDK bootstrap",
    ),
    "tests/components/meiva/sdk/tests/namespaces/self/test_self_lifecycle_plans.py": (
        "integration",
        "uses the MH model catalog to exercise local and external SDK process identities",
    ),
    "tests/components/meiva/sdk/tests/namespaces/shell/test_shell.py": (
        "integration",
        "runs the SDK shell API with MH model installation and real subprocesses",
    ),
    "tests/components/meiva/sdk/tests/namespaces/shell/test_shell_background.py": (
        "integration",
        "validates background shell arguments on the SDK surface installed by the MH owner",
    ),
    "tests/components/meiva/sdk/tests/namespaces/shell/test_validation_shell.py": (
        "integration",
        "checks public shell validation on the SDK surface installed by the MH owner",
    ),
    "tests/components/meiva/sdk/tests/namespaces/understand/test_understand.py": (
        "integration",
        "runs SDK media requests against the MH model adapter",
    ),
    "tests/components/meiva/sdk/tests/namespaces/understand/test_understand_autosave.py": (
        "integration",
        "proves SDK autosave over answers from the MH model adapter",
    ),
    "tests/components/meiva/sdk/tests/namespaces/understand/test_understand_batch.py": (
        "integration",
        "drives SDK batch concurrency and result ordering through the MH model adapter",
    ),
    "tests/components/meiva/sdk/tests/namespaces/web/test_web.py": (
        "integration",
        "drives the SDK fetch call through MMH HTTP fixtures and the MH model adapter",
    ),
    "tests/components/meiva/sdk/tests/test_generate_sdk_changelog.py": (
        "contract",
        "exercises the SDK surface changelog script on temporary Git history",
    ),
    "tests/components/meiva/sdk/tests/test_metering_meiva.py": (
        "integration",
        "proves SDK install-time accounting through the runtime telemetry configuration",
    ),
    "tests/integration/browser_http/test_node_user_schedules_process.py": (
        "integration",
        "drives the Host process, its SQLite schedule store and the live browser roster endpoint",
    ),
    "tests/integration/mmh_mh/test_connect_backend.py": (
        "integration",
        "connects the MH memory indexer to the MMH search service",
    ),
    "tests/integration/mmh_mh/test_daemon_shutdown_bound.py": (
        "integration",
        "runs fresh MH and MMH sidecar processes to prove bounded teardown",
    ),
    "tests/integration/mmh_mh/test_logging_entry.py": (
        "contract",
        "executes source and installed entrypoints from both applications in fresh processes",
    ),
    "tests/integration/mmh_mh/test_minimal_dispatch.py": (
        "integration",
        "loads a built-in skill and uses the installed SDK to drive its Host dispatch protocol",
    ),
    "tests/integration/mmh_mh/test_numpy_backend_memory_search.py": (
        "integration",
        "exercises the MH NumPy backend over HTTP against the MMH search service",
    ),
    "tests/integration/mmh_mh/test_reconcile_embed_error_truncates_and_returns_false.py": (
        "integration",
        "checks MH indexer failure against the MMH search service and store fixtures",
    ),
    "tests/integration/mmh_mh/test_service_entries_httpx_import.py": (
        "contract",
        "checks dependency availability in fresh MH and MMH service entrypoint processes",
    ),
    "tests/integration/test_meiva_harness_driver.py": (
        "integration",
        "exercises the MMH driver and real MH process over their shared contract",
    ),
    "tests/integration/test_secondary_schemas.py": (
        "contract",
        "checks the SQLite file owners of both applications against the shared schema policy",
    ),
    "tests/components/agent/test_compact_contract.py": (
        "contract",
        "the compaction triggers point at the meiva.self.compact contract in meiva_builtins/commands/compact.md",
    ),
    "tests/components/base/test_crash_row_writers.py": (
        "contract",
        "scans every production module for writers of the crash-row predicate fields",
    ),
    "tests/components/base/test_scan_contract.py": (
        "contract",
        "scans every first-party skill of the repository for critical findings",
    ),
    "tests/components/base/test_schedule_timezone.py": (
        "contract",
        "scans the schedules/ templates for the cluster wall clock",
    ),
    "tests/components/base/test_uvicorn_stdlib_intercept.py": (
        "integration",
        "stdlib logging of a real uvicorn server reaches the base handler through the gateway and the memory-search service: spans base, gateway, meiva_meta_harness.derived.memory_search, no one of which may import all the others",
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
    "tests/ci/test_leak_guard_cost.py": (
        "contract",
        "tests the cost of the root leak guard plugin, tests/fixtures/leak_guard.py",
    ),
    "tests/ci/test_path_scopes.py": (
        "contract",
        "tests the PATH_SCOPES plugin, tests/fixtures/path_scopes.py",
    ),
    "tests/ci/test_tests_dir_scope.py": (
        "contract",
        "checks the .pre-commit-config.yaml hook file patterns and the default scans of the lints against the whole tree's test directories",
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
        "real-process proof of user chat questions and quote flows across agent_host, host_runtime, and browser_http",
    ),
    "tests/integration/browser_http/test_node_chat_view_process.py": (
        "integration",
        "real-process proof of chat_view state across agent_host, user relay, and browser_http",
    ),
    "tests/integration/browser_http/test_node_file_transfer.py": (
        "integration",
        "real-process proof of user file transfer across agent_host, user relay, and browser_http",
    ),
    "tests/integration/browser_http/test_node_gateway_process.py": (
        "integration",
        "real-process proof of node browser_http, agent_host, and cli user commands across services and cli",
    ),
    "tests/integration/browser_http/test_node_history_process.py": (
        "integration",
        "real-process proof of user history reads across agent_host and browser_http",
    ),
    "tests/integration/browser_http/test_node_message_files_process.py": (
        "integration",
        "real-process proof of message attachments across agent_host, user relay, and browser_http",
    ),
    "tests/integration/browser_http/test_node_user_relay_process.py": (
        "integration",
        "real-process proof of the user relay across agent_host, the peer contract, host.db and browser_http",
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
        "real-process proof of scoped SSE work steps across agent_host, user relay, and browser_http",
    ),
    "tests/scripts/structure/test_placement_contract.py": (
        "contract",
        "scans the tests of every tool under scripts/ for the home of their sample trees",
    ),
    "tests/scripts/test_ci_static_only_subset.py": (
        "contract",
        "runs the selected-subset step of .github/workflows/ci.yml for a static-only selection",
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
    "tests/scripts/test_ci_native_classify.py": (
        "contract",
        "runs the native classify step of .github/workflows/ci.yml over scratch repositories",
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
    "tests/components/services/test_helper_child_custody_contract.py": (
        "contract",
        "compiles the permissions helper's Swift source with tests/components/services/helper_child_custody.swift and checks the native reaper cannot race owned signal delivery",
    ),
    "tests/harness/test_asyncio_stall_probe.py": (
        "contract",
        "tests the CI stall probe, tests/asyncio_stall_probe.py",
    ),
    "tests/harness/test_ci_issue_workflow.py": (
        "contract",
        "runs the CI result and issue lifecycle shell against a local GitHub fake",
    ),
    "tests/harness/test_ci_rerun_workflow.py": (
        "contract",
        "runs the shell of .github/workflows/ci-rerun.yml against a mock GitHub API",
    ),
    "tests/harness/test_home_isolation.py": (
        "contract",
        "checks the process state established by the repository conftest and verifies that a nested conftest defers to it",
    ),
    "tests/harness/test_env_guard_canary.py": (
        "contract",
        "tests that the env guard of the test harness fires on a simulated e2e leak",
    ),
    "tests/contracts/test_desktop_mcp_launcher_environment.py": (
        "contract",
        "audits launcher source in both meiva/ and meiva_meta_harness/ for explicit process environments",
    ),
    "tests/contracts/test_meizel_data.py": (
        "contract",
        "pins this repository's checker data (meizel.toml roles against pyproject.toml, the meizel.policy.toml allowance counts, approved patch sites and TypeScript test doubles); the checker is an installed dependency",
    ),
    "tests/contracts/test_lint_contextvars_allowlist.py": (
        "contract",
        "probes the ruff contextvars ban configured in pyproject.toml",
    ),
    "tests/contracts/test_lint_fixture_secret_prefix.py": (
        "contract",
        "scans every test tree in the repository for a credential fixture a secret scanner would report",
    ),
    "tests/contracts/test_lint_marker_contract.py": (
        "contract",
        "scans every system-note writer in meiva_harness/agent/ and meiva_builtins/ for a NoteTag value",
    ),
    "tests/contracts/test_workflow_trigger_contract.py": (
        "contract",
        "compares every workflow's trigger set with the table this repository declares",
    ),
}


# meiva:note
# Return the reason a top-level path stays in tests/ by design, or None.
def stays_by_design(rel: str) -> str | None:
    for path, reason in BY_DESIGN.items():
        if rel == path or (path.endswith("/") and rel.startswith(path)):
            return reason
    return None
