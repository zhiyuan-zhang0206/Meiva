# Code generation tools

`build_app_update_manifest.py` (Tauri archives → `latest.json`),
`build_android_release.py` (Android build number → Tauri `--config` overlay and
the `android-latest.json` update manifest), `dump_capability_reference.py`
(capability operation table → [capability reference](../../../meiva_builtins/skills/platform/meiva-guide/external-agents/references/capability-reference.md)),
`android_notification_contract.py` (shared notifications fixture → Android click plugin payload/storage constants),
`dump_frontend_constants.py`, `dump_openapi.py`, `gen_event_registry.py`, `gen_pyright_test_environments.py` (test hosts from pytest `testpaths`; the `executionEnvironments` entries of `pyproject.toml` that keep a tests directory out of its covering entry's Any rules while its root is listed in the data file `pyright_tests_owing_any.txt`, which stays in byte order without repeats (a new prefix goes in its sorted position; the generator refuses a line out of order or listed twice) and which `.gitattributes` union-merges locally so parallel additions do not conflict; written between its GENERATED markers) — one generator per artifact, each with a matching `check-*-fresh.sh` or pre-commit drift gate.

`build_android_release.py` also owns the shared Android update-manifest fixture
`tests/fixtures/android_update_manifest.json`, which pins the Rust updater's
reader (`ui/app/src-tauri/src/update/mod.rs`) to the produced shape and rejection
rules.

Build signed macOS updater manifests in the locked Python environment
(`uv run --frozen python scripts/codegen/build_app_update_manifest.py manifest`).
The generator verifies the archive and trusted comment with the updater public
key in `ui/app/src-tauri/tauri.conf.json` before emitting either Darwin entry.

The API type projection and its shared generation/freshness entry point are owned by
[Generated API types](types.md). OpenAPI retains descriptions; generated
TypeScript carries declarations only.

Parent: [Scripts](../../docs/scripts.md).
