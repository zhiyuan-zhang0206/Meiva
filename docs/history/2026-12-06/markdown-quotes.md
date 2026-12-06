# Markdown quote snapshots

The reader sees the rendered conversation when making a quote. Serialize that
selection because its endpoints may fall inside formatting, generated math,
or a subset of a table, where the original Markdown delimiters are outside the
visible selection. Complete the enclosing syntax and keep the same sanitized
renderer in the queue and timeline.

Treat existing snapshots as Markdown too. Their stored strings carry no
format marker, and users may now see literal Markdown punctuation interpreted
as formatting. The agent's JSON context envelope preserves the stored string
and keeps the quoted material distinct from the new user message.

Preview review extended the compact rendering to the composer so readers see
the same formatting while editing a draft and while the message is queued.
