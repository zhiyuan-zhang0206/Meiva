# Antigravity sender

The sender connects a pre-provisioned ordinary Meiva home to one local
Antigravity Cascade. The home owns the inbox, publication and Chat. The sender
pulls ordinary input over scoped MCP, submits to the selected app endpoint and
ACKs only after acceptance is proved. A failed send triggers rediscovery and a
check for the original admission key. If the key is absent, the sender retries
once with that same key. Another send failure ends the wake. After two
failures before submission, the home keeps the pending inbox item and the
next sender derives the same key. A possibly submitted slot stays in place.
After a successful send or when resuming a submitting slot, the sender waits
up to 55 seconds for evidence and tolerates read failures. Before submission,
the sender records the trajectory step count in the slot. The app only accepts
a start offset, so the entire suffix from that position must fit within the
32 MiB response budget, even after a restart. An incomplete read leaves
admission unknown.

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

Add `--install-launchd 18 --host-home "$HOST_HOME"` to these arguments to
write `io.meiva.bridge.antigravity.18.plist` in the local LaunchAgents
directory. The unit uses the deployed Host entrypoint, automatic discovery,
and the paired arguments above. The command writes the plist without loading it.

For a manual rollback to a release before this pairing cutover, unload the bridge
with `launchctl bootout "gui/$(id -u)/io.meiva.bridge.antigravity.18"` and restore
its saved old plist with `cp "$SAVED_BRIDGE_PLIST" "$HOME/Library/LaunchAgents/io.meiva.bridge.antigravity.18.plist"`
before rolling back the Host. If the job is still unloaded after the rollback,
load it with `launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/io.meiva.bridge.antigravity.18.plist"`.

If a submitting slot stalls, the sender logs its path. When it is safe to
resubmit the pending input, stop the bridge, remove `send-slot.json` from its
configured `--state-dir`, and restart the bridge. The pending item keeps the
same admission key.

Use `--transcript-path` to select a full record outside the default app data
directory. The pairing file authenticates only the selected ordinary home and
binding. While the app is closed, the sender stays up and discovers again
every 30 seconds. It logs once per waiting period. The send slot belongs to
the binding and Cascade and retains the original admission key.

The sender reads RunStatus from the discovered endpoint and reports it to the
home through paired MCP. Regular polls use a compact trajectory summary.
When the Cascade reports idle with unfinished work, a steps-only request checks
whether a step is still active. A failed status sample reports unavailable
and rediscovers on the next sample while inbox work continues. The home wakes
Chat watchers on status changes and expires old reports when reporting stops.
