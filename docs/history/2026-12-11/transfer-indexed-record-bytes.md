# Indexed record bytes in agent transfer

An indexed epoch continues to route timeline and quote through its committed
record locators. Copying only provider resume state left earlier locators tied
to the old runner. Rewriting earlier transcripts would invalidate their raw
offsets and recorded row proofs.

The transfer stages verified original bytes before publishing the destination
locators. History and workspace data have independent size limits because a
small workspace may own several large transcripts. An export describes
aligned parts with digests. The target validates any retained prefix, resumes
from the first missing or damaged part and proves the committed cut on the
completed copy. The move preserves the indexed offsets, including already
committed reanchors and input revocations.
