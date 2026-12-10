# Check restart admission against the root that will survive the stop

Review of [PR #9637](https://github.com/zhiyuan-zhang0206/Meiva/pull/9637)
reproduced an outage when `.env` changed after admission. A strict roster comparison
also refused viable restarts with retained units and viable cold starts.

The stop plan now determines whether the old root will survive. When it does, the
restart admits the requested units with the same rules as its start leg and carries
their manifest through launch. One lifecycle lock prevents concurrent CLI operations
from replacing the root between legs. The manifest also covers file edits that the
lifecycle lock cannot serialize. When no units survive, cold-start preparation still
owns building the replacement generation.
