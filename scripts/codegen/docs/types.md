# Generated API types

Run `bash scripts/codegen/codegen-types.sh` to export the backend schema to
`ui/web/openapi.json`, generate
`ui/web/src/lib/contracts/types-generated.ts`
and compile the host wire validators in
`ui/web/src/lib/transport/host/wire-validators-generated.cjs` (with its `.d.cts`
declarations). `check-types-fresh.sh` runs the same generators into a
temporary directory and compares every artifact. No generated artifact is
edited by hand.

The Pydantic model stays at its domain owner: browser-only wire shapes live in
`base/api_contracts/host/transport/web/`, while live roster, timeline, status, schedule,
workspace, attachment, question and receipt models are imported from their
existing owner modules into `scripts/codegen/openapi_schema.py`. `scripts/codegen/web_schemas`
does not exist; do not recreate a second schema directory. The owner table is
[Wire contracts and their owners](../../../docs/conventions/architecture/wire-contracts.md).

## Type projection

The installed `openapi-typescript` API owns schema-to-type conversion; its
TypeScript AST owns the output. The generator removes synthesized comments and
retains only compiler-recognized deprecation as `/** @deprecated */`.
No text replacement or second schema converter is involved. Regeneration and
freshness checks share `typescript-types.mjs`, including its failure on invalid
references. Tests compare the parsed type structure with the upstream output.

Generated TypeScript hover descriptions disappear; read their schema owner in
`openapi.json`. Deprecation remains available to TypeScript and the existing
`@typescript-eslint/no-deprecated` rule. Types, literal values, nullability,
requiredness and references remain unchanged. This does not authorize deleting
backend docstrings or Pydantic field descriptions that feed OpenAPI.

## Runtime validators

`web-validators.mjs` validates the schemas named in its `VALIDATORS` table with
`Ajv2020` in strict mode at codegen time and emits compact compiled validation
functions ([why](../../../docs/decisions/engineering/design/contracts/2026-12-18-generated-web-validators-ajv-standalone.md)).
The browser runs plain functions: no compiler and no `eval`. Fields the schema
does not name are allowed, so a newer host can add one. A list named as rows is
not checked as part of its parent; the reader checks each row with that row's
own validator, then skips and reports a row that fails instead of failing the
page. Date and date-time use the full Ajv format validators, including calendar
bounds, and string lengths use `ajv/dist/runtime/ucs2length`. A schema `format`
or keyword the generator does not support fails generation.

The generated validators cover the live roster (`AgentRoster` plus
`LiveRosterAgent` rows), timeline pages and rows, conversation stream events
(`DraftFrame | SnapshotInvalidated`), open questions and their
receipts, chat-view receipts, commands, activity statistics, status/usage/
balances, schedules, workspace files/documents, attachments, notifications,
and the `Quote` contract. `live-stream.ts` keeps only SSE framing; the transport
decoders call these validators and keep only semantic reducers such as unique
keys, lineage, row skipping and endpoint scope rules.

`validateNotificationSnapshot` checks
`NotificationSnapshot` including its embedded notifications and the Python owner's unique,
code-point-sorted tag invariant. The generated JSON schema checks the field bounds, uuid7 format,
enum values and required fields; the snapshot wrapper adds the uniqueness and ordering checks that
JSON schema cannot express.
