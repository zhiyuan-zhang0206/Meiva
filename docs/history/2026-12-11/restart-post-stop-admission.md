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

A second review reproduced a subset restart that stopped an omitted gateway
and still published serving. Restart now requires a selected or retained
disposition for each live unit. Intentional roster reduction uses separate
stop and start commands. Stop requests bind to the admitted root's native
identity, and preflight runs the gateway's on-disk configuration validation
because the child reads that file again when it boots.

A third review observed that a role edit could turn the validation subprocess
into a runner bootstrap. The subprocess now skips bootstrap transport and
compares the locally resolved roles to admission before eager validation.
This keeps the check read-only even when the disk role has changed.
