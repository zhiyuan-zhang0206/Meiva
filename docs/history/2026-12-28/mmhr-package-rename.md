# MMHR package rename

The Python package and its distribution now share the runtime's formal name,
`mmhr`. Keeping the source tree, wheel, and consumers on one name makes the
boundary between the runtime and Meiva Harness explicit.

A host supervisor can stage and start a release with a different package name
from its own. Keep the release package detection introduced before the rename
while hosts roll forward and while rollback to the previous package remains
supported. Both names continue to work in release staging and unit retargeting.

Meizel 0.16.1 lets the locality debt comparison account for whole-directory
moves. This matters for short files whose import updates change enough of their
content to put them below Git's rename detection threshold. The normal debt
comparison remains required for the migration.
