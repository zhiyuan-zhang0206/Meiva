# Antigravity sender

The sender connects a pre-provisioned ordinary Meiva home to one local
Antigravity Cascade. The home owns the inbox, publication and Chat. The sender
pulls ordinary input over scoped MCP, submits to the selected app endpoint and
ACKs only after acceptance is proved. After a successful app response, the
sender polls for the same admission key once per second for up to 55 seconds.
If the key is still absent, the sender exits with the in-flight slot intact.

Publication linking requires a full transcript with the admission key.
Antigravity CLI clients are unsupported for publication linking.

Run it under the operator's local supervisor with KeepAlive and the full
transcript for the selected Cascade. The sender discovers the current local app
endpoint and credentials for that Cascade on startup.

```sh
python -m services.external_bridge \
  --mcp-url https://home.example/mcp --token-file /private/path/bearer \
  --agent-uuid "$AGENT_UUID" --session-id "$CASCADE_ID" \
  --state-dir /private/path/sender-state \
  --binding-id "$BINDING_ID" --pairing-file /private/path/pairing
```

Use `--transcript-path` to select a full record outside the default app data
directory. The pairing file authenticates only the selected ordinary home and
binding. An app connection or authentication failure exits the sender so its
supervisor restarts it against the relaunched app. The send slot belongs to
the binding and Cascade and retains the original admission key.

The sender reads RunStatus from the discovered endpoint and reports it to the
home through paired MCP. Regular polls use a compact trajectory summary.
When the Cascade reports idle with unfinished work, a steps-only request checks
whether a step is still active. The home wakes Chat watchers on status changes
and expires old reports when the sender stops reporting.
