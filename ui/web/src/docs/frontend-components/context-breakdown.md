# Context breakdown presentation

The Inspector's Context section mounts the breakdown lazily in a floating popover and refetches on every open (the composer carries no context meter; user ruling 2026-11-01). Its live meter retains its own values; the expanded body gets totals and thresholds from the response. Failures stay visible inline with Retry. HTTP status remains authoritative even when the gateway supplies a JSON detail instead of an HTTP-prefixed message.

The real input total anchors category percentages. The display merges context_note and automation into System notes because both are system-injected content; it keeps the API kinds distinct. It sums their tokens, keeps the estimated flag if either input has it, then sorts display rows by token share; rows are color-coded by category and the output row is labeled "Text output". Equal shares retain the constructed display order; the merged System notes row was appended after the other categories. Unknown categories retain their raw names so new backend kinds stay visible. The entire recursive sections block starts collapsed, as do nested sections. Empty categories with no input total receive explicit no-data copy.

The current-context body fetches independently of live meter props. HTTP failures and network failures have distinct inline explanations and retry. Totals and thresholds come from the fetched response.

Parent: [Frontend Components](frontend-components.md).
