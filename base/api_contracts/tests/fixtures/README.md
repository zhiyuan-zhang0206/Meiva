# Shared notification fixture

`notifications.json` is owned by `mmhr/browser_http/tests/test_notification.py` and generated
from the contract models and tag builders. The owner test compares this file byte for byte and
applies the Python models to every case; the web validators test reads the same file.

- `snapshots`: valid `NotificationSnapshot` values (empty, unread with alias, unread without
  alias or body, question, both kinds, updated unread output, long question title, astral
  Unicode subject, long JavaScript-safe alias, two agents).
- `invalid_snapshots`: cases the Python contract model rejects. `schema_rejects` tells whether
  the generated validator also rejects the case; the generated snapshot validator enforces the
  unique and code-point-sorted tag invariants as well as the JSON-schema field bounds.
- `viewing`: the shared document-viewing rule used by the notification bridge and the console's
  automatic read-state advance (visible and focused).
- `reconciliation`: bridge scenarios. `initial` holds the window state (`visible`, `focused`,
  and the URL query `search`); each event is either a `snapshot` reference into `snapshots` or a
  `state` change that re-evaluates the last snapshot. `expected_calls` lists the ordered
  `app_notify` arguments (`mode`, `agent`, `tag`, `title`, `body`) the bridge must produce across
  the whole scenario.
- `pending_clicks`: exact-tag tap scenarios for the native click payload. `pending` carries the
  tapped `tag` and its `agent` UUID; `timing` is `after_snapshot` or `before_snapshot` (cold
  launch), and `expected_path` is the console path the bridge must navigate to.
- `android_click`: the pending payload keys and mailbox command, generated into
  `ui/app/android/java/MeivaNotificationContract.kt`.

## Browser wire examples

[web_wire_cases.json](web_wire_cases.json) contains a valid owner serialization and a
malformed field variant for each covered browser contract. The examples cover Chat roster,
timeline, SSE events, questions and receipts, command catalogs, activity, Status, Schedules,
workspace reads, and attachment upload, read and discard.

From the repository root, regenerate the file with
`.venv/bin/python -m mmhr.tests.domain.test_web_wire_fixtures`. The Python owner test
compares the generated JSON byte for byte and validates both cases with the owner model.
The [web transport test](../../../../ui/web/src/lib/transport/host/tests/web-wire.test.ts)
applies the running client's readers to the same cases.

## Harness switch rows

[harness_handoff_pages.json](harness_handoff_pages.json) holds the timeline page that a Host serves
after a harness switch, with and without a letter to the successor. Regenerate it with
`.venv/bin/python -m mmhr.agent_host.invocation.host_runtime.tests.managed.test_handoff_rows`.
The Python test runs the switch and compares the result byte for byte; the
[web test](../../../../ui/web/src/app/live-conversation/timeline/harness-handoff.test.tsx) draws the
same rows.

## Question answers

[question_answer_cases.json](question_answer_cases.json) pairs the text the Host writes for a
submission of answers with the questions and answers it was written from. Regenerate it with
`.venv/bin/python -m base.api_contracts.tests.test_question_answer_cases`. The Python test compares
the result byte for byte; the
[web test](../../../../ui/web/src/components/timeline/model/question-answer.test.ts) reads the same
texts back into the same answers.
