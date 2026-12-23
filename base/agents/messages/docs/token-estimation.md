# Text token estimation

The estimator apportions a provider total among messages, parts and prompt
sections. It charges 0.95 per CJK character and 0.36 per other non-whitespace
character. Per-message overhead is 2 for AI and 15 for other messages. Text-only
weights omit overhead so parts can be compared. Unicode whitespace is free;
`str.split` performs that scan in native code. Multimodal blocks contribute
text/thinking content, never image base64. AI parts distinguish reasoning,
output and execute-code tool calls.

Historical calibration: the original coefficients were least-squares fitted on
exact messages from a single agent and provider, where the held-out error was
well below that of chars/4. This is calibration provenance, not a current
accuracy claim; refit on new data instead of hand-tuning coefficients.
