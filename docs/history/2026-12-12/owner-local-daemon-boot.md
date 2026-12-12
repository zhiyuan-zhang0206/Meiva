# Owner-local daemon boot

The agent host constructs the node writer after acquiring its per-home process
lock. The boot configuration supplies the trusted membership anchor and the
transport binding. The host takes node identity from its existing machine
reader, derives database paths below the locked home and creates one node gate
for all owner-local handlers. The existing host keeps its normal resource
shutdown and health routes.

The scheduler submits a fixed start command to this host. The node gate covers
the occurrence claim commit and the subsequent short child registration and
launch. A freeze that wins the gate prevents launch. A launch that wins it is
registered for drain. The database transaction closes before subprocess
creation, and execution and outcome collection happen outside the gate.
