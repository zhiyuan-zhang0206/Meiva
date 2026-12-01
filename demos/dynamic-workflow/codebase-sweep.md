# Codebase Sweep with Adversarial Review

**What this shows**: 7-wave orchestrator-workers scanning real code.
28 agents total. Silent workers, with each wave gated by its expected result files.

## Prompt

```
Load dynamic workflow skill: meiva.help(meiva.skills.meiva_dynamic_workflow)

Scan the repository for obsolete code and verify each proposed cleanup against its callers.

Directly execute with script:
- Wave 1: 4 scout agents scan agent/ meiva/ base/ plugins/
- Wave 2: 8 verify agents cross-verify (2 per issue type)
- Wave 3: 1 writer composes initial report
- Wave 4: 3 adversarial agents try to overturn findings
- Wave 5: Feed feedback back to Wave 2 original verify agents for revision
- Wave 6: Final report
- Wave 7: 2 review + 1 publish by writing a Markdown (.md) report in the workspace and sharing a normal Markdown link

Each worker writes its result to a temporary JSON file, then atomically renames it
to the expected result path and ends its turn. The orchestrator advances when
all expected result files for the wave exist and parse.
```

## Expected flow

7 waves, ~28 agents:
```
W1 Scout (4) ──→ W2 Verify (8) ──→ W3 Reduce (1)
    ↓                                    ↓
W4 Adversarial (3) ──→ W5 Feedback (8) ──→ W6 Reduce (1)
    ↓
W7 Publish (3) ──→ write workspace report.md → normal Markdown link
```

## Checkpoint signal

Use a `gather_files` checkpoint with one expected JSON result path per worker.
The watcher wakes the orchestrator once per wave when all expected results are
ready. Worker output files also provide the data for the next wave.

## Scale

28 agents, 7 waves, 1 feedback loop
