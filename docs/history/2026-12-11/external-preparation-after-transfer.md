# External preparation after placement changes

Three migrated external agents reported `preparation_import_required`. Their
provider records had moved. The preparation journal archive carries existing
records, so it could not create a missing activation receipt for an epoch
created before external preparation had its own store.

All three were idle with a non-null write lease. The runner retains a lease
across idle turns so that a resident process can reuse it. The offline
importer needs a frozen owner. Release also consumes pending inbox items and
cancels schedules, which makes it unsuitable for freezing an import.

Placement cutover is an existing fence which revokes the source lease. The
destination can sample the verified legacy checkpoint after promotion and
install a receipt before launch makes the moved agent runnable. A successful
import and a replay share the receipt. History bindings and provider
transcripts keep their existing transfer owners.

The legacy Antigravity checkpoint carried code deduplication counters, one key
from the retired SDK reminder and two empty memory write-check queues. The
queues would carry unfinished work if nonempty. The importer therefore accepts
only the six inspected field names with their known types, requires both queues
to be empty when present, and records their original values beside the
checkpoint ID in the activation receipt.
