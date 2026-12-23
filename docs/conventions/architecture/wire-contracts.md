# Wire contracts and their owners

One source of truth owns each wire shape. A backend model is the owner; generated
TypeScript types, AJV validators and frontend constants are projections of it.
The browser transport validates with those generated artifacts and keeps only
semantic reducers (uniqueness, ordering, row skipping, endpoint-specific scope).

| Boundary | Owner | Generated projection | Freshness / real-parser proof |
|---|---|---|---|
| Browser HTTP paths and methods | `meiva_meta_harness/browser_http/contracts/routes.py` | `ui/web/src/lib/contracts/constants-generated.ts` | `constants-codegen-fresh`; `test_issuer_url_config_and_router_wiring` inspects all mounted routes and methods on the production listener app, including MCP, OAuth and the optional web proxy |
| Browser requests, sessions, errors and command catalog | `base/api_contracts/web/submissions.py`, `meiva_meta_harness/browser_http/contracts/session.py`, `meiva_meta_harness/browser_http/contracts/commands.py` | OpenAPI components, TypeScript types and closed AJV validators | Browser route and peer relay tests exercise request validation, session lifecycle, end-to-end 403 and the command catalog |
| Open questions and answer receipts | `base/api_contracts/conversation/open_question.py`, `base/api_contracts/harness/question.py`, `meiva_meta_harness/browser_http/contracts/receipts.py` | OpenAPI components, `types-generated.ts`, `wire-validators-generated.cjs` | `types-codegen-fresh`; `base/api_contracts/tests` and `meiva_meta_harness/cli/commands/agents/tests/test_node_questions.py` exercise the real models |
| Notification snapshots | `meiva_meta_harness/browser_http/notification_wire.py`, `meiva_meta_harness/agent_host/invocation/host_runtime/notifications/snapshot.py` | same OpenAPI/TypeScript/validator projection | `types-codegen-fresh`; `meiva_meta_harness/browser_http/tests/test_notification.py`, `notification-wire.test.ts`, `host_runtime/tests/peer/test_notifications.py` |
| Live Chat roster, timeline, cursor and watch events | `base/api_contracts/conversation/live_chat.py`, `base/api_contracts/conversation/timeline_v4.py`, `base/api_contracts/conversation/live_cursor.py`, `meiva_meta_harness/domain/upload_delivery/host_attachments.py`, `base/agents/to_user/models.py` | same OpenAPI/TypeScript/validator projection | `types-codegen-fresh`; `live.test.ts`, `timeline-pages.test.ts`, `meiva_meta_harness/browser_http/tests` |
| Status, usage and schedules | `base/api_contracts/host/status.py`, `base/api_contracts/web/statistics.py`, `meiva_meta_harness/browser_http/contracts/schedules.py` | same projection; windows in `constants-generated.ts` | `types-codegen-fresh`, `constants-codegen-fresh`; `api.test.ts` and browser/host tests |
| Workspace files, documents and attachments | `base/agents/to_user/models.py`, `meiva_meta_harness/domain/to_user/host_workspace.py`, `meiva_meta_harness/domain/upload_delivery/host_attachments.py` | same projection | `types-codegen-fresh`; `live.test.ts`, `meiva_meta_harness/tests/domain/test_to_user.py` |
| Frontend environment constants and operation keys | `meiva_harness/messages/kwargs.py`, `base/api_contracts/agent_contract.py`, `base/api_contracts/idempotency.py`, `base/api_contracts/conversation/live_cursor.py` | `constants-generated.ts` | `constants-codegen-fresh` |
| Peer host-local routes | `meiva_meta_harness/host/net/peer_exchange.py` (shared HTTP envelope, error, `not_home`, quiesce), `host_schedules/contracts.py` (schedules), `fleet/user/user_wire.py` (user, directory, roster and notifications), `fleet/host_status.py`, `fleet/activity.py`, `agent_message_wire.py` | none (shared Pydantic models) | owner contract tests over the real HTTP routes, peer exchange helper and routes; `meiva_meta_harness/host/net/peer_exchange.py` owns the shared HTTP envelope |
| Other boundaries (external MCP, Agent SDK, Meiva Harness, exec child, Rust desktop) | their owner modules listed in the wire design (`base/api_contracts`, `base/agents`, `services`) | codegen only where the design names it | owner contract tests; no duplicate hand parsers |

Schedule SDK readers and writers share the closed `Schedule` row from
`base/api_contracts/host/schedule_capability.py`. The MCP tool bindings and external
bridge use the shared capability query and result models. Exec requests validate
their non-secret context and identity through the models in
`meiva/support/context/identity.py`.

The browser inbox body is specialized with the agent-owned quote and attachment
contracts in `meiva_meta_harness/domain/upload_delivery/browser_submission.py`.
Both command endpoints serve a `CommandsResponse` containing a `commands` array.
Browser API failures use `BrowserError`, with a message or code and optional retryability.
A 409 question-answer response with a changed question set carries `QuestionsChanged`.
A peer verification refusal reaches the browser as 403 with
`request_verification_failed`. An unavailable host produces 503.

Rules for adding a browser wire field or route:

1. Change the model or `routes.py` owner; import its constants in the FastAPI
   decorator instead of writing a literal path.
2. Run `bash scripts/codegen/codegen-types.sh` and
   `.venv/bin/python scripts/codegen/dump_frontend_constants.py`.
3. Register the schema in `scripts/codegen/web-validators.mjs` when the web
   transport parses it, and export its `<Schema>Wire` type from
   `ui/web/src/lib/contracts/types.ts`.
4. Consume the generated type/validator/constant in the transport; do not add a
   second field check or path list. Keep only semantic reducers.
5. Prove behavior through the real route, parser or owner model in tests.

The [shared browser examples](../../../base/api_contracts/tests/fixtures/README.md#browser-wire-examples)
are generated from the Python owners and exercised by the real web readers.
