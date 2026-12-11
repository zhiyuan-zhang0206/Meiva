# External record seals on relayed runner links

On December 11, 2026, live flush timeouts clustered on the two office runners
after inbox reads stopped moving large payloads under the owner lock.
The company-air PostgreSQL round-trip median was about 20 ms across eight
warm reads. Read-only recovery preparation found a timing batch with 74
candidates on agent 7119. At the time the seal made a synchronous request for
each timing fact. A Claude single-input seal on an isolated PostgreSQL
instance used 29 statements in the transaction body before commit. Candidate
count increased trips for several other evidence categories as well.

The runner retains the same live deadline. The seal puts owner and epoch
validation in the initial request, batches row-count-dependent evidence
writes, and advances the receipt and watermark in one statement. The record
file and delivery effects remain replayable across cancellation. A concurrent
file modification still defers the scan until a stable file observation can
be made. The baseline also captured independent 17–20 second client-read
stalls between small statements under the owner lock. This evidence did not
identify the client await which caused those stalls.
