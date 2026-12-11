# Rewriting a nonzero Antigravity epoch floor

Production agent 7507 resumed an Antigravity session in epoch 5 with its
record floor, legacy-settled cut and handoff at byte 5,022,731. An in-place
rewrite in the preceding epoch grew the prefix by nine bytes. The first
owned row (step 2142) still matched its committed digest, but began at
5,022,740. Re-anchor required the original floor's byte boundary and hash
before it admitted any rows for witness matching, so it saw no witnesses.

An active, open Antigravity record with no inherited interval can use the
first complete boundary at or after the old floor. This requires two
consecutive rows at that boundary to match their committed bytes at the
original offsets, wholly within the saved cut. Searching later for a match
could skip a fresh row before a replay. Moving the floor backwards could
claim bytes below the recorded epoch extent. The repair changes the floor,
its digest and affected live coordinates in the source seal. The historical
epoch extent remains the lower bound for the current binding. Closed and
inherited intervals retain their registered proofs.

The alert fired at 13:33:23 Beijing time, five minutes after the first
failure on the restarted host. The 13:31 verification preceded that
deadline. `record_recovery_stalled` is telemetry, and the deployed Grafana
rule evaluated it to firing for the binding. The ambiguity audit is reserved
for an observed ambiguous digest. This attempt failed before reading an
owned candidate because the old epoch floor did not verify.

After rollout, the normal recovery scan can repair this binding without a
manual cursor reset. Verify the repair audit, the new floor and cursor, and
that the timeline contains the replies from the unsealed suffix once. Check
the original binding and epoch rather than counting all agent replies. Any
subsequent locator or evidence rejection retains the previous cut and is
visible through the same stalled signal.

[Review follow-up: require the complete sealed range and reject replayed floor witnesses](antigravity-epoch-floor-replay-proof.md).
