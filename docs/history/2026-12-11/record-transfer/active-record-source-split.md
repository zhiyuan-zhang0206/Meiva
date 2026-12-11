# Active record source split

The provider session can survive a placement change while its JSONL byte
coordinates change. Rewriting the active file back to the old coordinates would
put the provider's resume state at risk. A sealed binding keeps the exact
original record and the active binding starts at the corresponding committed
row in the current provider file. They share the runtime stream and epoch.

An operator preview ties the original bytes to the committed prefix and row
locators, then proves the ordered overlap and remaps pending timeline rows. A
shortened archive range requires a committed row witness and explicit approval
for each unavailable input or diagnostic row. The approver, reason and previous
index coordinates are part of the cutover audit. Reply body loss rejects the
cutover. An unchanged prefix can retain its existing binding.
