# The web checks host JSON with ajv standalone validators generated from OpenAPI

## Context

The web read the live Chat timeline with hand-written TypeScript guards in
`ui/web/src/lib/transport/host/live-wire.ts`. They defined the row a second time, beside the
host code that produces it, so the two can drift apart. A row shape that the producer emits and
the guard rejects can blank an agent's whole conversation.

Pydantic contract models already generate `ui/web/openapi.json` and `types-generated.ts`.
Those types are erased at runtime, so the reader still needs a runtime check. The production
content security policy uses a nonce and `strict-dynamic` without `'unsafe-eval'`
(`ui/web/src/lib/auth/content-security-policy.ts`), which blocks a validator compiled in the
browser with `new Function`.

## Decision

The web checks host JSON with validators compiled at codegen time from the same OpenAPI document
that produces the types. The five questions:

1. **Boundary.** `scripts/codegen/web-validators.mjs` compiles the named schemas in
   `openapi.json` (today the live timeline page, row, CLI turn and prior message) to
   `ui/web/src/lib/transport/host/wire-validators-generated.cjs`, next to its only reader, plus
   its declarations, which take the wire types from `contracts/types.ts`.
   - Shape is the generator's job. A field the schema does not name is allowed, so a newer host
     can add one; annotation keywords are dropped.
   - Each list of rows is checked one row at a time. One bad row is skipped and reported; the
     rest of the page is kept.
   - The reader in `live-wire.ts` keeps only what JSON Schema cannot express: row order, cursor
     bounds, and `inbox_id_decimal` matching `inbox_id`.
2. **Prior art.** Validating JSON against JSON Schema is a solved problem, and ajv is the usual
   JavaScript answer (rung 3). Its standalone mode emits plain validation functions at build
   time, so the browser runs no compiler and no `eval`. ajv was already in the web lockfile
   through `ajv-formats`.
3. **Simplest option.** One generator step next to the type projection. It uses
   `Ajv2020` (OpenAPI 3.1 uses that JSON Schema draft), `strict` mode, and three formats used in
   the schema (`uuid4`, `uuid7`, `date-time`) given as regular expressions. The output is CommonJS
   because ajv's ESM standalone output still emits `require` for its runtime helpers.
   - `ajv` is a runtime dependency of `ui/web`, pinned exactly to 8.20.0, the latest stable on
     2026-12-18. The generated module needs only `ajv/dist/runtime/ucs2length` from it.
   - `check-types-fresh.sh` regenerates the module into a temporary directory and compares it.
     The `types-codegen-fresh` hook runs that check in the backend structure CI job.
4. **Failure prevented, and what we now own.** This prevents a producer and its web reader
   disagreeing about a row with nothing to catch it before production. A field added, retyped or
   made optional in the Pydantic model changes the validator in the same PR. We now own:
   - the list of schemas to compile and the format regexes. A new `format` fails codegen
     (ajv strict) until it is added.
   - the generated module's size: about 145 KB raw and 17 KB gzipped for four validators.
   - ajv's error text, of which the reader reports the first error.
5. **Limit signal and exit.**
   - If the generated module grows past what the Chat bundle can carry, split validators per
     route or drop `ucs2length` (`unicode: false`).
   - If ajv standalone stops being maintained, the generator is the only place to replace.

## Alternatives rejected

- **Hand-written guards, kept beside generated types.** These are still a second definition.
  TypeScript can check that a guard narrows to the generated type. It cannot check that the guard
  accepts every row the producer emits, which is how a valid row blanks a page.
- **A TypeScript-first schema library (zod, valibot).** This would be a schema parallel to
  Pydantic: either a second source of truth, or a converter from OpenAPI to keep in step.
- **ajv compiling in the browser.** This needs `new Function`, which the production policy
  blocks. It would also ship the compiler.
- **A validator that interprets the schema at runtime without `eval`.** It would ship the
  schema and an interpreter, check each row more slowly, and add a less used dependency, where
  ajv is already in the tree.
- **Validators generated from TypeScript types (typia and similar).** The source of truth is the
  Pydantic model and its OpenAPI projection, not the TypeScript types.

## Update (2026-12-25): compact compiled emitter replaces Ajv standalone output

As the `VALIDATORS` table grew to 50 schemas, Ajv's standalone emitter produced a 736 KB raw
(70 KB gzip) module — ~559 KB minified (71 KB gzip) in the initial `/` chunk — because it
emits full error objects (`schemaPath`, `keyword`, `params`, `message`), inline schema copies,
and Draft 2020-12 `.evaluated` tracking for every field. Switching to Draft-07 with
`inlineRefs: false` and `messages: false` still emitted 604 KB raw (54 KB gzip).

`scripts/codegen/web-validators.mjs` now keeps `Ajv2020` strict validation at codegen time
(failing loudly on invalid refs or unknown formats) and emits compact compiled JS functions
that share each `$def` once, fail loudly on unsupported keywords, and keep calling
`ajv/dist/runtime/ucs2length` and `ajv-formats` (`date`, `date-time`). The generated module
keeps the same CommonJS path, exports, CSP-safe no-`eval` runtime, and `Validator<T>`
`errors: [{ instancePath, message }] | null` contract, while shrinking from 736 KB raw (70 KB
gzip) to 53 KB raw (8 KB gzip) — cutting the `/` validator chunk by 417 KB raw (32 KB gzip).

## Consequences

- A new web reader of host JSON adds its schema to `VALIDATORS` in `web-validators.mjs`, adds
  its model to `_RESPONSE_MODELS` in `scripts/codegen/openapi_schema.py`, and deletes its
  hand-written guard.
- The operator roster (`LiveOperatorAgent`) and labels still use hand-written guards. External
  agents' roster rows have no producer model yet: their status and capability values fall outside
  `LiveOperatorAgent`, and the web roster row carries fields the model lacks. A producer model
  comes first.
- The host logs any row it emits that breaks the live timeline contract. It still emits the row,
  so one bad row never empties a page.
