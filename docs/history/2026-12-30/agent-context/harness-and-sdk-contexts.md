# Harness and SDK contexts

The Harness graph and the disposable Code Mode process previously constructed the same context
class. The type made graph resources available to SDK code and made the graph own a client set
that its nodes never used. The exec boundary already carried the acting identity and launch
facts, so retaining the shared class bought no additional wire contract.

The graph now receives a turn context owned by the Harness. The exec protocol owns the identity
description and the child uses it, together with its process roots, to construct the SDK context.
Both contexts use one `AgentIdentity` value. Schedule execution uses the same SDK binding and
restoration path as Code Mode execution.

The prompt's SDK adapter reads the installed surface for the overview, capability index,
expansions, warning reasons and compact help. The renderer receives those inputs explicitly.
Keeping renderer decisions over values prevents prompt generation from becoming an implicit
SDK bootstrap path.
