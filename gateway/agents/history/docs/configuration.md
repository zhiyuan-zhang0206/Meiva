# History configuration owners

The V2 timeline reads its sequence range and body-resolution limits from the
gateway configuration. Indexed source keys identify native checkpoints and
external record ranges. The gateway resolves their bodies through the
checkpoint reader or the owning machine's record RPC. A known seat without
an active stream returns an empty V2 page with no active context.

Understanding reads use the gateway's timestamp policy, model configuration
and compact boundaries. `read_inputs.py` resolves the gateway-profile
understanding options. A changed gateway setting reaches its readers at
the next gateway restart.

Reply suggestions and quote validation have their own source reads. The quote
reader validates the runtime source key or an existing stable source identity.
See [Quote admission](../../../message_admission/README.md).
