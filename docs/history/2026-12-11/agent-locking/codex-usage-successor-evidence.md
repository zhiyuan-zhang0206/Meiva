# Proving a later Codex turn before settlement

The office runner's range-query change removed repeated large request binds
without settling its three open Codex receipts. This let us review the
irreversible missing-evidence decision on its own.

Two successive reviews found insufficient proofs. An appended child or a
byte-for-byte replay of an old root appeared after the original turn. The
recovery scanner can also reanchor an old root to a new byte position while
preserving the original seal order. Finally, the top-level root and turn IDs
can agree while the nested turn ID names a different turn.

Recovery needs an authenticated ordering of both openings, through canonical
identity, byte offset and digest. Comparing first-sealed order survives
reanchoring. Both levels of attribution must identify the right root when a
nested attribution is present. A receipt beginning at a mid-turn row lacks
the original-opening proof in its replay window and stays eligible for
normal recovery. This rule does not add a second witness query.
