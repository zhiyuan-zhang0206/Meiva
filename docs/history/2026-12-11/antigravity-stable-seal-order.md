# Preserve Antigravity turn ownership through record repair

A successful prefix repair can relocate the only surviving copy of an
earlier turn's row past the current receipt's opening. Comparing current
byte offsets then treats the old opening or terminal as part of the current
turn. The record store now assigns witnesses a sequence at their first seal.
A repaired alias inherits that sequence from the proven old location.
Usage uses the order of the identity's first seal relative to the opening's
first seal. The source still verifies the current offset and content digest
before it reads metering.

The migration establishes order for existing witness rows from their last
committed coordinates at upgrade. Earlier relocations that predate this
metadata cannot be reconstructed from those coordinates. Frozen receipts
and ledger rows retain their original evidence.

Migration-history reset may replay the migration over an already folded
schema. The replay recognizes the identity column and retains both the
stored order and the sequence's current position. Fresh upgrade still
initializes both in one transaction.
