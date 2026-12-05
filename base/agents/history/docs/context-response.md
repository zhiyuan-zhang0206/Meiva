# Agent context response

`context_response.py` owns the gateway's shared context budget projection.
It reads the agent's harness, overlay and birth configuration together.
The overlay takes precedence over the birth configuration. The catalog resolves
withdrawn IDs and maps external harness selectors to their registered models.

The response retains the request's token categories and recursive prompt
sections. Budget resolution combines the model's context window with the
tuning pins read from the same row. The display reports zero thresholds when
the agent's model or its context window is unknown.
