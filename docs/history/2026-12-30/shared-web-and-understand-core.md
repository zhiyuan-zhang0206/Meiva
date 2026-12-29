# Shared Web and Understand implementation

The model CLI depended on CodeAct SDK modules for pure plans and provider
requests, and catalog discovery imported the credentials reader for resident
sessions. Moving those dependencies to their owners lets a standalone model
command load the provider stack independently of SDK process installation.

Search stays synchronous in the caller, where it already has credentials and
a clock. Fetch and Understand keep the existing ARP request because the
Harness owns model selection, usage accounting, and the effects of a model
operation. Reusing the shared HTTP and ordered batching code avoids maintaining
a second set of pacing, retry, and failure rules at that boundary.

The Host's usage-recording socket client and the SDK's Harness subprocess
client are part of the following Host and tooling wave. Host-launched model
operations still book usage through the supplied socket.
