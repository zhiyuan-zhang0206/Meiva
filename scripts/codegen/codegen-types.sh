#!/bin/bash
# Codegen `ui/web/src/lib/contracts/types-generated.ts` synced from Pydantic schemas —
# single source of truth. Changing a Pydantic contract model
# requires running this command to regenerate; otherwise the frontend uses
# the old schema.
#
# Steps:
#   1. .venv/bin/python scripts/codegen/dump_openapi.py -> ui/web/openapi.json
#      (the standalone exporter writes Pydantic components as OpenAPI 3.1)
#   2. node scripts/codegen/typescript-types.mjs ui/web/openapi.json <output.ts>
#      (OpenAPI spec -> TypeScript types, components["schemas"]["X"] shape)
#   3. node scripts/codegen/web-validators.mjs ui/web/openapi.json <output.cjs>
#      (OpenAPI spec -> ajv standalone runtime validators + their .d.cts)
#
# Pre-commit hook runs this script + `git diff --exit-code` as the safety
# net — when a commit changes the schema without running codegen, the
# hook turns red, fail-loud.

set -e

cd "$(dirname "$0")/../.."  # repo root

.venv/bin/python scripts/codegen/dump_openapi.py
node scripts/codegen/typescript-types.mjs ui/web/openapi.json ui/web/src/lib/contracts/types-generated.ts
node scripts/codegen/web-validators.mjs ui/web/openapi.json ui/web/src/lib/transport/host/wire-validators-generated.cjs
