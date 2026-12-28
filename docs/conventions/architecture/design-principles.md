# Design Principles v2

These 16 principles bind Meiva's architecture. Read them before designing or
reviewing a design. Revise this document when a principle changes.

1. **Design for personal scale.** Keep Meiva simple enough for one person and a few
   Macs. Remove needless duplication and dead code. Preserve useful, working
   capabilities. Omit canaries and enterprise machinery.
2. **Keep rare operations atomic.** A migration, a deploy step, or an operation
   with a narrow crash window succeeds or fails as a unit. Handle rare failures
   manually. Do not add journals, receipts, fences, epochs, generations, leases,
   quarantine, recovery readers, or retry loops solely for rare crashes. Frequent
   paths such as messages and turns may use the minimum idempotency their actual
   frequency warrants.
3. **Build the refactor's target state.** With the cluster stopped, build the
   target without compatibility readers, dual paths, shims, or legacy fallbacks.
   Record changes needed for existing host data in the final migration notes.
   Run one manual migration at the end and stop to investigate any failure.
4. **Give every fact one source of truth.** Assign one owner to each key list,
   path rule, schema, wire shape, and default. Generate or delete other copies.
   Generate cross-language representations or parity-test them against shared
   fixtures.
5. **Fail fast at boundaries.** Validate raw input where it enters. Raise on unknown
   enum values or missing required data. Never silently default required data.
6. **Let external CLIs own their state.** Claude Code, Codex, and Antigravity use the
   user's normal CLI login, as in a GUI terminal. Meiva translates the CLI's own
   answers. It does not inject tokens, override config directories, or read
   private CLI files to second-guess those answers.
7. **Maintain harness parity.** Meiva Harness, Claude Code, Codex, and Antigravity
   each offer `compact` and a context meter at the agent level. Close CLI gaps in
   adapters. SDK tools that duplicate CLI-native tools stay Meiva-only. Agent
   `fork` is permanently removed.
8. **Stub reserved platforms.** Provide `NotImplementedError` stubs for future
   platforms named in decisions, including systemd and Docker/OCI. Leave their
   implementations for the corresponding platform work.
9. **Separate network tooling from the application.** Keep Tailscale, cloudflared,
   Clash, and similar tools outside the repository. Record only addresses, ports,
   and origins here.
10. **Use shared vocabulary and separate MMHR from MH.** Call the human owner and
    their browser and CLI surfaces the user. Meiva Multi-Harness Runtime (MMHR) provides
    orchestration, event projection, scheduling, and the Host API above all
    harnesses. A host is one deployed MMHR runtime at `~/.meiva/host/`. Meiva Harness
    (MH) is the built-in agent CLI and a peer of Claude Code, Codex, and Antigravity.
    Separate MMHR (`meiva_meta_harness/`) from MH (`meiva_harness/`) in the repository and
    deploy MH independently at `~/.meiva/harness/`. Use English in source,
    documentation, and errors.
11. **Inject test dependencies.** Tests inject what they need to control and never
    patch production code. Contract tests exercise the consumer's real parser,
    route, or schema directly.
12. **Drive harness lifecycle over one Agent Runtime Protocol.** MMHR manages
    `start`, `resume`, `interrupt`, and `close`, submits input commands, and
    projects the shared [ARP events](../../../base/api_contracts/harness/arp/events.py).
    Meiva Harness speaks ARP over JSONL. The Claude Code, Codex, and Antigravity
    adapters translate their native CLI traffic at the boundary. Each harness
    owns its turns and can initiate them autonomously.
13. **Keep one record of each fact.** Every agent's turns, whether its Host runs the
    harness or an attached session reports them, are written by one function into
    `host_projected_turns` in its `agent.db`; the turn in progress is the one row of
    `host_open_turn`. Read last activity and turn counts from that record and keep no
    copy of them. Timeline items, usage, inbox receipts and Bridge status are their own
    records, not views of the turn record.
14. **Pull cross-host state on demand.** Fan out reads to peers, keep no offline
    cache, and report `unavailable_hosts` for unreachable peers. Send writes by
    direct point-to-point RPC to the target agent's home host. Keep no
    `host_sync_outbox`, sync cursors, or mirrored `peer_*_cache` SQLite tables.
    The one exception is the
    [fleet aliases](../../decisions/runtime/hosts/2026-12-22-fleet-aliases.md):
    every host must answer them alike, so each host holds the whole table and a
    new entry needs every host.
    External MCP webhook subscriptions only wake external clients asynchronously.
15. **Use snapshots for authoritative UI state.** Fetch replaceable JSON snapshots
    and apply them whole. Restrict browser SSE to the open conversation's ephemeral
    live drafts and a lightweight version invalidation signal. On disconnect or
    reconnect, discard stream state, fetch a fresh snapshot, and reattach SSE
    without cursor replay.

16. **Keep each Host autonomous.** A Host runs MMHR with zero enrolled peers. It owns
    its local databases, agent lifecycle, ARP and projections, schedules,
    notifications and activity, balance probes, chat and uploads, sidecars, and
    its local release engine. The [Host Local API](../../../meiva_meta_harness/fleet/README.md)
    exposes local operations and snapshots. Enforce the one-way dependency
    from Fleet to Host in `meizel.toml`. Fleet owns six responsibilities.

    1. **Enrollment and mutual authentication.** Manage peer endpoints, the
       cluster bearer and admission to the receiving Host Local API.
    2. **Live read fan-out.** Pull snapshots concurrently within a shared 4 s
       deadline and report sorted `unavailable_hosts`. Relay the open
       conversation's disposable SSE. Read current peers and keep zero offline
       mirrors.
    3. **Point-to-point writes.** Route to the target Host, which commits in
       SQLite. A target `operation_key` gives effectively-once application.
       Issue keyless writes at most once and report unconfirmed outcomes when
       the response is lost. A verified refusal before application permits fresh
       routing. A keyed message is sent once by a direct call; its caller decides
       whether to send it again with the same key.
    4. **Fleet aliases.** Every Host holds the whole table. A new alias is
       reserved on every Host or not issued, and an entry never changes. Only
       the claim itself waits for peers. Pull liveness live.
    5. **Fleet operations.** Coordinate stage, activate and status over each
       Host's resident `meiva-root`, which runs that Host's local release
       engine.
    6. **Shared-account balance probing.** Use lock-free at-least-once attempts
       with best-effort single-prober deduplication from recent matching peer
       observations. The local balance collector remains a Host responsibility.
